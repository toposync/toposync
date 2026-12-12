from __future__ import annotations

import subprocess
import sys

from importlib import metadata
from typing import Any


_RUNTIME_VARIANTS_DOCS_URL = "https://docs.toposync.com/installation/runtime-variants"


def _run_command_lines(argv: list[str], *, timeout_s: float = 0.75) -> list[str]:
    try:
        proc = subprocess.run(
            argv,
            capture_output=True,
            text=True,
            timeout=float(timeout_s),
            check=False,
        )
    except Exception:
        return []
    lines = (proc.stdout or proc.stderr or "").splitlines()
    return [str(line or "").strip() for line in lines if str(line or "").strip()]


def _normalize_gpu_vendor(name: str) -> str:
    clean = str(name or "").strip().lower()
    if not clean:
        return "unknown"
    if "nvidia" in clean:
        return "nvidia"
    if any(token in clean for token in ("amd", "radeon")):
        return "amd"
    if any(token in clean for token in ("intel", "arc", "iris")):
        return "intel"
    if "adreno" in clean:
        return "qualcomm"
    return "unknown"


def _detect_nvidia_gpu_names() -> list[str]:
    return _run_command_lines(["nvidia-smi", "--query-gpu=name", "--format=csv,noheader"])


def _detect_windows_gpu_names() -> list[str]:
    lines = _run_command_lines(
        [
            "powershell",
            "-NoProfile",
            "-Command",
            "Get-CimInstance Win32_VideoController | Select-Object -ExpandProperty Name",
        ]
    )
    if lines:
        return lines
    fallback = _run_command_lines(["wmic", "path", "win32_VideoController", "get", "Name"])
    return [line for line in fallback if str(line or "").strip().lower() != "name"]


def _dedupe_gpu_adapters(items: list[dict[str, str]]) -> list[dict[str, str]]:
    out: list[dict[str, str]] = []
    seen: set[tuple[str, str]] = set()
    for item in items:
        name = str(item.get("name") or "").strip()
        source = str(item.get("source") or "").strip()
        if not name:
            continue
        key = (name.casefold(), source.casefold())
        if key in seen:
            continue
        seen.add(key)
        out.append(item)
    return out


def probe_gpu_adapters(*, system_info: dict[str, Any] | None = None) -> list[dict[str, str]]:
    info = system_info or {}
    platform_info = info.get("platform") if isinstance(info.get("platform"), dict) else {}
    system_name = str(platform_info.get("system") or "").strip().lower()

    adapters: list[dict[str, str]] = []
    for name in _detect_nvidia_gpu_names():
        adapters.append(
            {
                "name": name,
                "vendor": "nvidia",
                "source": "nvidia-smi",
            }
        )
    if system_name == "windows":
        for name in _detect_windows_gpu_names():
            adapters.append(
                {
                    "name": name,
                    "vendor": _normalize_gpu_vendor(name),
                    "source": "win32_video_controller",
                }
            )
    return _dedupe_gpu_adapters(adapters)


def installed_onnxruntime_packages() -> list[str]:
    packages: list[str] = []
    for package_name in ("onnxruntime-directml", "onnxruntime-gpu", "onnxruntime"):
        try:
            metadata.version(package_name)
        except metadata.PackageNotFoundError:
            continue
        except Exception:
            continue
        packages.append(package_name)
    return packages


def _current_runtime_variant(
    *,
    package_names: list[str],
    execution_providers: list[str] | None,
) -> str:
    provider_ids = {
        str(item or "").strip() for item in list(execution_providers or []) if str(item or "").strip()
    }
    if "DmlExecutionProvider" in provider_ids:
        return "directml"
    if (
        "CUDAExecutionProvider" in provider_ids
        or "TensorrtExecutionProvider" in provider_ids
    ):
        return "cuda"
    if "CPUExecutionProvider" in provider_ids:
        return "cpu"
    if provider_ids:
        return "custom"
    return "none"


def collect_runtime_upgrade_guidance(
    *,
    system_info: dict[str, Any] | None,
    execution_providers: list[str] | None,
) -> dict[str, Any]:
    from .runtime_probe import last_execution_provider_probe

    info = system_info or {}
    platform_info = info.get("platform") if isinstance(info.get("platform"), dict) else {}
    system_name = str(platform_info.get("system") or "").strip()
    package_names = installed_onnxruntime_packages()
    adapters = probe_gpu_adapters(system_info=system_info)
    current_variant = _current_runtime_variant(
        package_names=package_names,
        execution_providers=execution_providers,
    )

    nvidia_detected = any(str(item.get("vendor") or "").strip() == "nvidia" for item in adapters)
    windows_gpu_detected = system_name.lower() == "windows" and any(
        "microsoft basic" not in str(item.get("name") or "").strip().lower()
        for item in adapters
    )

    conflict = len(package_names) > 1
    provider = {"cpu": "CPUExecutionProvider", "cuda": "CUDAExecutionProvider",
                "directml": "DmlExecutionProvider"}.get(current_variant)
    module = sys.modules.get("onnxruntime")
    imported_module = {
        "path": getattr(module, "__file__", None),
        "version": getattr(module, "__version__", None),
    }
    functional_test = (
        {"state": "not_reached", "reason": "overlapping_distributions"}
        if conflict else last_execution_provider_probe(provider)
        if provider else {"state": "not_reached", "reason": "provider_unavailable"}
    )
    suggestions: list[dict[str, Any]] = []
    target = "cuda" if nvidia_detected or "onnxruntime-gpu" in package_names else (
        "directml" if windows_gpu_detected or "onnxruntime-directml" in package_names else "cpu"
    )
    if conflict or current_variant != target or functional_test["state"] == "failed":
        bundle = {"cpu": "toposync", "cuda": "toposync-vision-cuda",
                  "directml": "toposync-vision-directml"}[target]
        replacement_required = bool(package_names)
        install = (
            f"python -m pip install --require-hashes -r requirements/runtime-{target}.txt && "
            f"python -m pip install -c requirements/runtime-{target}.constraints.txt "
            f"--no-index --find-links ./wheelhouse {bundle} && python -m pip check"
        )
        # Remover todas as distribuições sobrepostas antes de restaurar o módulo compartilhado.
        replace = (
            "python -m pip uninstall -y toposync toposync-vision-cuda toposync-vision-directml "
            "onnxruntime onnxruntime-gpu onnxruntime-directml && " + install
        ) if replacement_required else install
        suggestions.append({
            "id": target, "label": {"cpu": "CPU", "cuda": "NVIDIA CUDA", "directml": "Windows GPU (DirectML)"}[target],
            "provider_id": {"cpu": "CPUExecutionProvider", "cuda": "CUDAExecutionProvider", "directml": "DmlExecutionProvider"}[target],
            "package_name": bundle, "replacement_required": replacement_required,
            "reason": "overlapping_distributions" if conflict else functional_test.get("reason", "provider_unavailable"),
            "install_command": install, "replace_command": replace,
            "docs_url": _RUNTIME_VARIANTS_DOCS_URL,
            "note": (
                "Candidate recipe: requires the matching source revision, requirements files and built "
                "wheelhouse directory. Older published bundles may still contain conflicting dependencies. "
                "Prefer a new environment; stop the service and preserve its data before any in-place switch. "
            ) + (
                "Use one ONNX Runtime distribution. CUDA requires a compatible exposed NVIDIA GPU, "
                "CUDA 13 and cuDNN 9; package installation alone does not prove acceleration. "
                "For managed/container installations, replace the image using the installation guide."
                if target == "cuda" else "Use one ONNX Runtime distribution; verify the provider after restarting the service."
            ),
        })

    return {
        "current_variant": current_variant,
        "current_packages": package_names,
        "package_conflict": conflict,
        "available_providers": list(execution_providers or []),
        "imported_module": imported_module,
        "functional_test": functional_test,
        "hardware": {
            "gpu_adapters": adapters,
            "nvidia_detected": nvidia_detected,
            "windows_gpu_detected": windows_gpu_detected,
        },
        "suggestions": suggestions,
    }
