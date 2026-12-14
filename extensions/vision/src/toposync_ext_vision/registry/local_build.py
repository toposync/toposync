from __future__ import annotations

import hashlib
import json
import threading
from contextlib import contextmanager
import os
import shutil
import subprocess
import sys
import sysconfig
import time
from pathlib import Path
from typing import Any, Callable
from urllib.parse import urlparse

from packaging.tags import sys_tags

from .manifests import ModelManifest


ProgressCallback = Callable[[dict[str, Any]], None]
CancelCheck = Callable[[], bool]


class BuildCancelledError(RuntimeError):
    pass

_DEFAULT_IMAGE_REF = "toposync-vision-rtmdet-builder:20260328"
_DEFAULT_MIN_DISK_FREE_BYTES = 8 * 1024**3
_DEFAULT_MMDEPLOY_REF = "v1.3.1"
_DEFAULT_MMDET_REF = "v3.3.0"
_DEFAULT_TORCH_VERSION = "2.5.1"
_DEFAULT_TORCHVISION_VERSION = "0.20.1"
_DEFAULT_MMENGINE_VERSION = "0.10.7"
_DEFAULT_MMDET_PIP_VERSION = "3.3.0"
_DEFAULT_MMCV_VERSION = "2.1.0"
_DEFAULT_ONNXRUNTIME_VERSION = "installed-in-builder"
_DEFAULT_RFDETR_VERSION = "1.6.0"
_DEFAULT_RFDETR_PIP_SPEC = f"rfdetr[onnx]=={_DEFAULT_RFDETR_VERSION}"

_BUILDER_DOCKERFILE = f"""\
FROM ghcr.io/astral-sh/uv:python3.12-bookworm-slim

ARG MMDEPLOY_REF={_DEFAULT_MMDEPLOY_REF}
ARG MMDET_REF={_DEFAULT_MMDET_REF}

ENV PYTHONUNBUFFERED=1

RUN apt-get update && apt-get install -y --no-install-recommends \\
    build-essential \\
    python3-dev \\
    ninja-build \\
    git \\
    pkg-config \\
    libopenblas-dev \\
    libgl1 \\
    libglib2.0-0 \\
    ca-certificates \\
 && rm -rf /var/lib/apt/lists/*

RUN uv pip install --system pip "setuptools<81" wheel \\
 && uv pip install --system \\
    torch=={_DEFAULT_TORCH_VERSION} \\
    torchvision=={_DEFAULT_TORCHVISION_VERSION} \\
    mmengine=={_DEFAULT_MMENGINE_VERSION} \\
    mmdet=={_DEFAULT_MMDET_PIP_VERSION} \\
    onnx \\
    onnxruntime \\
    onnxsim \\
    aenum \\
    grpcio \\
    multiprocess \\
    prettytable \\
    protobuf==3.20.2 \\
 && pip install --no-build-isolation --force-reinstall --no-binary mmcv mmcv=={_DEFAULT_MMCV_VERSION}

RUN git clone --depth 1 --branch ${{MMDEPLOY_REF}} https://github.com/open-mmlab/mmdeploy /opt/mmdeploy \\
 && git clone --depth 1 --branch ${{MMDET_REF}} https://github.com/open-mmlab/mmdetection /opt/mmdetection

COPY rtmdet_export.py /opt/toposync/rtmdet_export.py

WORKDIR /workspace
ENTRYPOINT ["python", "/opt/toposync/rtmdet_export.py"]
"""

_RTMDET_EXPORT_SCRIPT = """\
from __future__ import annotations

import argparse
import os
import shutil
import subprocess
import sys
import urllib.request
from pathlib import Path


def _download(url: str, target: Path) -> None:
    target.parent.mkdir(parents=True, exist_ok=True)
    with urllib.request.urlopen(url) as response, target.open("wb") as handle:
        shutil.copyfileobj(response, handle)


def main() -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument("--model-id", required=True)
    parser.add_argument("--checkpoint-url", required=True)
    parser.add_argument("--config-file", required=True)
    parser.add_argument("--output-path", required=True)
    args = parser.parse_args()

    workspace = Path("/workspace")
    checkpoints_dir = workspace / "checkpoints"
    work_dir = workspace / "work" / args.model_id
    output_path = Path(args.output_path)
    output_path.parent.mkdir(parents=True, exist_ok=True)
    checkpoints_dir.mkdir(parents=True, exist_ok=True)
    work_dir.mkdir(parents=True, exist_ok=True)

    checkpoint_name = Path(args.checkpoint_url).name or f"{args.model_id}.pth"
    checkpoint_path = checkpoints_dir / checkpoint_name
    _download(args.checkpoint_url, checkpoint_path)

    config_path = Path("/opt/mmdetection/configs/rtmdet") / args.config_file
    if not config_path.is_file():
        raise FileNotFoundError(f"Missing RTMDet config inside builder image: {config_path}")

    env = dict(os.environ)
    env["PYTHONPATH"] = "/opt/mmdeploy:/opt/mmdetection"
    cmd = [
        sys.executable,
        "/opt/mmdeploy/tools/deploy.py",
        "/opt/mmdeploy/configs/mmdet/detection/detection_onnxruntime_static.py",
        str(config_path),
        str(checkpoint_path),
        "/opt/mmdeploy/demo/resources/det.jpg",
        "--work-dir",
        str(work_dir),
        "--device",
        "cpu",
        "--log-level",
        "INFO",
    ]
    subprocess.run(cmd, check=True, env=env)

    exported = work_dir / "end2end.onnx"
    if not exported.is_file():
        raise FileNotFoundError(f"Builder did not produce ONNX output: {exported}")

    shutil.copy2(exported, output_path)
    try:
        checkpoint_path.unlink()
    except Exception:
        pass
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
"""

_RFDETR_EXPORT_SCRIPT = """\
from __future__ import annotations

import argparse
import json
import shutil
import urllib.request
from pathlib import Path

from rfdetr import RFDETRMedium, RFDETRNano, RFDETRSmall


_MODEL_CLASSES = {
    "RFDETRNano": RFDETRNano,
    "RFDETRSmall": RFDETRSmall,
    "RFDETRMedium": RFDETRMedium,
}


def main() -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument("--model-class", required=True)
    parser.add_argument("--weights-path", required=True)
    parser.add_argument("--checkpoint-url", required=True)
    parser.add_argument("--output-dir", required=True)
    parser.add_argument("--output-path", required=True)
    parser.add_argument("--metadata-path", required=True)
    parser.add_argument("--height", type=int)
    parser.add_argument("--width", type=int)
    args = parser.parse_args()

    model_class = _MODEL_CLASSES.get(args.model_class)
    if model_class is None:
        raise ValueError(f"Unsupported RF-DETR model class: {args.model_class}")

    output_dir = Path(args.output_dir)
    output_dir.mkdir(parents=True, exist_ok=True)
    output_path = Path(args.output_path)
    output_path.parent.mkdir(parents=True, exist_ok=True)
    metadata_path = Path(args.metadata_path)
    metadata_path.parent.mkdir(parents=True, exist_ok=True)
    weights_path = Path(args.weights_path)
    weights_path.parent.mkdir(parents=True, exist_ok=True)

    if not weights_path.is_file():
        with urllib.request.urlopen(args.checkpoint_url) as response, weights_path.open("wb") as handle:
            shutil.copyfileobj(response, handle)

    model = model_class(device="cpu", pretrain_weights=str(weights_path))
    export_kwargs = {
        "output_dir": str(output_dir),
        "verbose": False,
    }
    requested_shape = None
    if args.height is not None or args.width is not None:
        if args.height is None or args.width is None:
            raise ValueError("Height and width must be provided together for RF-DETR export overrides")
        requested_shape = (int(args.height), int(args.width))
        export_kwargs["shape"] = requested_shape
    model.export(**export_kwargs)

    exported = output_dir / "inference_model.onnx"
    if not exported.is_file():
        raise FileNotFoundError(f"RF-DETR export did not produce ONNX output: {exported}")

    shutil.copy2(exported, output_path)
    metadata_path.write_text(
        json.dumps(
            {
                "model_class": args.model_class,
                "pretrain_weights": str(getattr(model.model_config, "pretrain_weights", "")),
                "resolution": int(getattr(model.model_config, "resolution", 0) or 0),
                "shape_override": list(requested_shape) if requested_shape is not None else [],
                "effective_shape": list(requested_shape) if requested_shape is not None else [
                    int(getattr(model.model_config, "resolution", 0) or 0),
                    int(getattr(model.model_config, "resolution", 0) or 0),
                ],
            },
            indent=2,
            sort_keys=True,
        ),
        encoding="utf-8",
    )
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
"""

_RFDETR_MODEL_SPECS: dict[str, dict[str, str]] = {
    "rfdetr_det_nano": {
        "class_name": "RFDETRNano",
        "weights_filename": "rf-detr-nano.pth",
        "default_resolution": "384",
    },
    "rfdetr_det_small": {
        "class_name": "RFDETRSmall",
        "weights_filename": "rf-detr-small.pth",
        "default_resolution": "512",
    },
    "rfdetr_det_medium": {
        "class_name": "RFDETRMedium",
        "weights_filename": "rf-detr-medium.pth",
        "default_resolution": "576",
    },
}


def _platform_id(system_info: dict[str, Any] | None = None) -> str:
    raw = ""
    if isinstance(system_info, dict):
        platform_info = system_info.get("platform")
        if isinstance(platform_info, dict):
            raw = str(platform_info.get("system") or "").strip().lower()
    if not raw:
        raw = sys.platform.strip().lower()
    if raw.startswith("linux"):
        return "linux"
    if raw.startswith("darwin") or raw.startswith("mac"):
        return "darwin"
    if raw.startswith("win"):
        return "windows"
    return raw or "unknown"


def _container_runtime_override() -> str:
    return str(os.getenv("TOPOSYNC_VISION_LOCAL_BUILDER_RUNTIME") or "").strip()


def _host_python_override() -> str:
    return str(os.getenv("TOPOSYNC_VISION_LOCAL_BUILDER_PYTHON") or "").strip()


def _builder_image_ref() -> str:
    return str(os.getenv("TOPOSYNC_VISION_LOCAL_BUILDER_IMAGE") or _DEFAULT_IMAGE_REF).strip() or _DEFAULT_IMAGE_REF


def _rfdetr_pip_spec() -> str:
    return str(os.getenv("TOPOSYNC_VISION_RFDETR_PIP_SPEC") or _DEFAULT_RFDETR_PIP_SPEC).strip() or _DEFAULT_RFDETR_PIP_SPEC


_RFDETR_BUILD_TOOL_GROUPS: tuple[tuple[str, tuple[str, ...]], ...] = (
    ("cmake", ("cmake",)),
    ("c_compiler", ("cc", "gcc", "clang")),
    ("cxx_compiler", ("c++", "g++", "clang++")),
)


# RF-DETR exports on CPU. PyPI's generic Linux torch wheel also installs CUDA.
_RFDETR_CPU_WHEELS = {
    "manylinux_2_28_aarch64": (
        ("torch", "2.14.1", "2af649994b36dffc627175c3f306d9e513a309b58d4619ac7107577613336454"),
        ("torchvision", "0.29.1", "3058f855e65089330ec987b8cac1ccf5e7a26cd475f8cab20597b5577ddc8767"),
    ),
    "manylinux_2_28_x86_64": (
        ("torch", "2.14.1", "5a6363570c753812540a05eb82380e329469cbe668643e88111414c12627711f"),
        ("torchvision", "0.29.1", "ef220d4b21878c58947851beb7337382897159105f012f0c9c07bf7e84174d7e"),
    ),
}


def _fresh_rfdetr_requirements(python_executable: str) -> list[str]:
    requirements = [_rfdetr_pip_spec()]
    if (requirements[0] != _DEFAULT_RFDETR_PIP_SPEC or sys.platform != "linux"
            or os.path.realpath(python_executable) != os.path.realpath(sys.executable)):
        return requirements
    for tag in sys_tags():
        if tag.interpreter == tag.abi == "cp312" and tag.platform in _RFDETR_CPU_WHEELS:
            for name, version, checksum in _RFDETR_CPU_WHEELS[tag.platform]:
                filename = f"{name}-{version}%2Bcpu-{tag}.whl"
                requirements.append(f"{name} @ https://download.pytorch.org/whl/cpu/{filename}#sha256={checksum}")
            break
    return requirements


def _windows_rfdetr_wheels(python_executable: str) -> bool:
    # The qualified CPython 3.12 x64 recipe has wheels for the full export stack.
    return (
        sysconfig.get_platform() == "win-amd64"
        and sys.implementation.name == "cpython"
        and sys.version_info[:2] == (3, 12)
        and os.path.realpath(python_executable) == os.path.realpath(sys.executable)
        and _rfdetr_pip_spec() == _DEFAULT_RFDETR_PIP_SPEC
    )


def _missing_rfdetr_build_tools() -> list[str]:
    missing: list[str] = []
    for label, candidates in _RFDETR_BUILD_TOOL_GROUPS:
        if any(shutil.which(candidate) for candidate in candidates):
            continue
        missing.append(label)
    return missing


def _minimum_disk_free_bytes() -> int:
    raw = str(os.getenv("TOPOSYNC_VISION_LOCAL_BUILDER_MIN_DISK_FREE_BYTES") or "").strip()
    if raw.isdigit():
        return max(0, int(raw))
    return _DEFAULT_MIN_DISK_FREE_BYTES


def _preferred_container_runtime() -> tuple[str, str]:
    override = _container_runtime_override()
    candidates = [override] if override else ["docker", "podman"]
    for candidate in candidates:
        clean = str(candidate or "").strip()
        if not clean:
            continue
        if os.sep in clean:
            path = Path(clean)
            if path.is_file():
                return str(path), path.name
            continue
        resolved = shutil.which(clean)
        if resolved:
            return resolved, clean
    return "", ""


def _preferred_host_python() -> tuple[str, str]:
    override = _host_python_override()
    candidates: list[str] = [override] if override else [str(sys.executable or "").strip()]
    for candidate in candidates:
        clean = str(candidate or "").strip()
        if not clean:
            continue
        if os.sep in clean:
            path = Path(clean)
            if path.is_file():
                return str(path.resolve()), path.name
            continue
        resolved = shutil.which(clean)
        if resolved:
            return resolved, Path(resolved).name
    return "", ""


def _disk_usage_root(data_dir: str | Path | None, manifest: ModelManifest) -> Path:
    if data_dir is not None:
        return Path(data_dir).expanduser().resolve()
    return manifest.resolve_artifact_path().parent


def _builder_family(manifest: ModelManifest) -> str:
    model_id = str(manifest.model_id or "").strip().lower()
    if model_id.startswith("rtmdet_"):
        return "rtmdet"
    if model_id.startswith("rfdetr_"):
        return "rfdetr"
    return str(getattr(getattr(manifest, "acquisition", None), "builder_backend", "") or "").strip().lower() or "generic"


def _artifact_file_name(manifest: ModelManifest) -> str:
    return manifest.resolve_artifact_path().name or f"{manifest.model_id}.onnx"


def _config_basename(manifest: ModelManifest) -> str:
    config_url = str(getattr(getattr(manifest, "acquisition", None), "config_url", "") or "").strip()
    return Path(urlparse(config_url).path).name


def _checkpoint_url(manifest: ModelManifest) -> str:
    return str(getattr(getattr(manifest, "acquisition", None), "checkpoint_url", "") or "").strip()


def _source_url(manifest: ModelManifest) -> str:
    return str(getattr(getattr(manifest, "acquisition", None), "source_url", "") or "").strip()


def _rfdetr_model_spec(manifest: ModelManifest) -> dict[str, str] | None:
    return _RFDETR_MODEL_SPECS.get(str(manifest.model_id or "").strip().lower())


def _rfdetr_export_shape_args(manifest: ModelManifest, *, spec: dict[str, str] | None = None) -> list[str]:
    resolved_spec = spec or _rfdetr_model_spec(manifest)
    if resolved_spec is None:
        return []
    width = int(manifest.input.width)
    height = int(manifest.input.height)
    if width <= 0 or height <= 0:
        raise RuntimeError(f"RF-DETR local build requires positive input size for {manifest.model_id}")
    if width != height:
        raise RuntimeError(
            f"RF-DETR local build currently requires square input sizes; got {width}x{height} for {manifest.model_id}"
        )
    default_resolution = int(str(resolved_spec.get("default_resolution") or "0") or 0)
    if default_resolution > 0 and width == default_resolution and height == default_resolution:
        return []
    return ["--height", str(height), "--width", str(width)]


def _builder_metadata_complete(manifest: ModelManifest) -> bool:
    family = _builder_family(manifest)
    if family == "rtmdet":
        return bool(_checkpoint_url(manifest) and _config_basename(manifest))
    if family == "rfdetr":
        return bool(_checkpoint_url(manifest) and _rfdetr_model_spec(manifest))
    return False


def _builder_versions(manifest: ModelManifest) -> dict[str, str]:
    family = _builder_family(manifest)
    if family == "rtmdet":
        return {
            "image_ref_default": _DEFAULT_IMAGE_REF,
            "mmdeploy_ref": _DEFAULT_MMDEPLOY_REF,
            "mmdet_ref": _DEFAULT_MMDET_REF,
            "torch": _DEFAULT_TORCH_VERSION,
            "torchvision": _DEFAULT_TORCHVISION_VERSION,
            "mmengine": _DEFAULT_MMENGINE_VERSION,
            "mmdet": _DEFAULT_MMDET_PIP_VERSION,
            "mmcv": _DEFAULT_MMCV_VERSION,
            "onnxruntime": _DEFAULT_ONNXRUNTIME_VERSION,
        }
    if family == "rfdetr":
        return {
            "rfdetr": _DEFAULT_RFDETR_VERSION,
            "pip_spec": _rfdetr_pip_spec(),
            "python_min": "3.10",
        }
    return {}


def accepted_upstream_sources(manifest: ModelManifest) -> list[str]:
    acquisition = getattr(manifest, "acquisition", None)
    candidates = [
        str(getattr(acquisition, "guide_url", "") or "").strip(),
        str(getattr(acquisition, "export_guide_url", "") or "").strip(),
        str(getattr(acquisition, "source_url", "") or "").strip(),
        str(getattr(acquisition, "checkpoint_url", "") or "").strip(),
        str(getattr(acquisition, "config_url", "") or "").strip(),
        str(getattr(acquisition, "metafile_url", "") or "").strip(),
        str(getattr(acquisition, "paper_url", "") or "").strip(),
    ]
    seen: set[str] = set()
    out: list[str] = []
    for value in candidates:
        if not value or value in seen:
            continue
        seen.add(value)
        out.append(value)
    return out


def _windows_environment(base_dir: Path, local: Path) -> Path:
    # Keep site-packages independent of the length of the camera data directory.
    identity = json.dumps([
        "rfdetr-v1", os.path.normcase(str(base_dir.resolve())), sys.implementation.cache_tag,
        sysconfig.get_platform(), _rfdetr_pip_spec(),
    ], ensure_ascii=True)
    key = hashlib.sha256(identity.encode()).hexdigest()[:20]
    return local / "Toposync" / "b" / key


def _redirected(path: Path) -> bool:
    return path.is_symlink() or getattr(path, "is_junction", lambda: False)()


@contextmanager
def _windows_guard(env_dir: Path, cancel_check: CancelCheck | None, *, wait: bool):
    if sys.platform != "win32" or env_dir.parent.name != "b":
        yield
        return
    import msvcrt
    for directory in (env_dir.parent.parent, env_dir.parent):
        if _redirected(directory):
            raise RuntimeError("Unsafe builder directory")
        directory.mkdir(exist_ok=True)
    lock = env_dir.with_suffix(".lock")
    inventory = env_dir.with_suffix(".requirements.txt")
    if any(_redirected(item) for item in (lock, inventory, env_dir)):
        raise RuntimeError("Unsafe builder directory")
    with lock.open("a+b") as stream:
        while True:
            stream.seek(0)
            try:
                msvcrt.locking(stream.fileno(), msvcrt.LK_NBLCK, 1)
                break
            except PermissionError:
                if not wait:
                    raise RuntimeError("Builder environment is in use") from None
                if cancel_check and cancel_check():
                    raise BuildCancelledError("Canceled while waiting for builder")
                time.sleep(0.2)
        stream.seek(0)
        marker = stream.read()
        expected = ("toposync-rfdetr:" + env_dir.name).encode()
        if not marker and not env_dir.exists() and not inventory.exists():
            stream.write(expected)
            stream.flush()
        elif marker != expected:
            raise RuntimeError("Unrecognized builder directory")
        yield  # Closing the descriptor also releases the interprocess lock.


def local_build_paths(
    manifest: ModelManifest,
    *,
    data_dir: str | Path | None,
    job_id: str,
) -> dict[str, Path]:
    base_dir = Path(data_dir).expanduser().resolve() if data_dir is not None else manifest.resolve_artifact_path().parent
    family = _builder_family(manifest)
    workspace_dir = base_dir / "vision-local-builds" / manifest.model_id / job_id
    context_dir = base_dir / "vision-local-builds" / "_builder_context" / family
    logs_dir = base_dir / "vision-local-builds" / "logs" / job_id
    rfdetr_pip_token = _rfdetr_pip_spec().replace("[", "_").replace("]", "_").replace("=", "_").replace(",", "_").replace("/", "_")
    env_dir = base_dir / "vision-local-builds" / "_builder_envs" / f"rfdetr-py{sys.version_info.major}{sys.version_info.minor}-{rfdetr_pip_token}"
    if sys.platform == "win32" and family == "rfdetr":
        local = Path(os.environ.get("LOCALAPPDATA") or Path.home() / "AppData" / "Local")
        if not local.is_absolute():
            raise RuntimeError("Invalid Windows application directory")
        env_dir = _windows_environment(base_dir, local)
    return {
        "base_dir": base_dir,
        "workspace_dir": workspace_dir,
        "context_dir": context_dir,
        "env_dir": env_dir,
        "output_path": workspace_dir / "output" / _artifact_file_name(manifest),
        "builder_metadata_path": workspace_dir / "output" / "builder-metadata.json",
        "logs_dir": logs_dir,
        "build_log_path": logs_dir / "builder-image.log",
        "export_log_path": logs_dir / "builder-run.log",
        "provenance_path": base_dir / "vision-local-builds" / "provenance" / f"{job_id}.json",
    }


def update_local_build_provenance(provenance_path: str | Path, patch: dict[str, Any]) -> None:
    path = Path(provenance_path).expanduser().resolve()
    current: dict[str, Any] = {}
    try:
        if path.is_file():
            loaded = json.loads(path.read_text(encoding="utf-8"))
            if isinstance(loaded, dict):
                current = dict(loaded)
    except Exception:
        current = {}
    current.update({key: value for key, value in dict(patch or {}).items() if value is not None})
    _write_provenance(path, current)


def _python_version_text(python_executable: str) -> str:
    if sys.executable and not getattr(sys, "frozen", False):
        if os.path.realpath(python_executable) == os.path.realpath(sys.executable):
            return ".".join(map(str, sys.version_info[:3]))
    try:
        completed = subprocess.run(
            [python_executable, "-c", "import sys; print(f'{sys.version_info.major}.{sys.version_info.minor}.{sys.version_info.micro}')"],
            capture_output=True,
            text=True,
            check=False,
            timeout=5,
        )
    except Exception:
        return ""
    if completed.returncode != 0:
        return ""
    return str(completed.stdout or "").strip()


def _python_version_tuple(python_executable: str) -> tuple[int, int, int] | None:
    return _parse_python_version(_python_version_text(python_executable))


def _parse_python_version(text: str) -> tuple[int, int, int] | None:
    parts = text.split(".")
    if len(parts) < 2:
        return None
    try:
        major = int(parts[0])
        minor = int(parts[1])
        micro = int(parts[2]) if len(parts) > 2 else 0
    except Exception:
        return None
    return (major, minor, micro)


def probe_local_builder(
    manifest: ModelManifest,
    *,
    system_info: dict[str, Any] | None = None,
    data_dir: str | Path | None = None,
) -> dict[str, Any]:
    acquisition = getattr(manifest, "acquisition", None)
    backend = str(getattr(acquisition, "builder_backend", "") or "").strip().lower()
    supported_platforms = list(getattr(acquisition, "supported_platforms", []) or [])
    platform_id = _platform_id(system_info)
    disk_root = _disk_usage_root(data_dir, manifest)
    try:
        disk = shutil.disk_usage(disk_root)
        disk_free_bytes = int(getattr(disk, "free", 0) or 0)
    except Exception:
        disk_free_bytes = 0
    minimum_disk_free_bytes = _minimum_disk_free_bytes()
    # Searching PATH can block for seconds on Windows with redirected drives.
    # Never probe an unrelated runtime for every entry in the model catalog.
    runtime_path, runtime_name = (
        _preferred_container_runtime() if backend == "container_local" and platform_id == "linux" else ("", "")
    )
    host_python_path = _preferred_host_python()[0] if backend == "host_python" else ""
    python_version = _python_version_text(host_python_path) if host_python_path else ""

    result = {
        "supported": False,
        "reason": "builder_unconfigured",
        "backend": backend,
        "family": _builder_family(manifest),
        "platform": platform_id,
        "supported_platforms": list(supported_platforms),
        "container_runtime": "",
        "container_runtime_path": runtime_path,
        "host_python_path": host_python_path,
        "python_version": python_version,
        "image_ref": _builder_image_ref(),
        "disk_root": str(disk_root),
        "disk_free_bytes": disk_free_bytes,
        "minimum_disk_free_bytes": minimum_disk_free_bytes,
        "missing_tools": [],
    }
    paths = local_build_paths(manifest, data_dir=data_dir, job_id="preflight")
    marker_path = _venv_marker_path(paths["env_dir"])
    result.update({"environment_bytes": None, "environment_present": paths["env_dir"].is_dir(), "environment_reusable": False, "cache_policy": "retained_shared_environment"})
    if sys.platform == "win32" and _builder_family(manifest) == "rfdetr":
        env_path = paths["env_dir"]
        # Check both volumes. The exported model still belongs to the data directory.
        try:
            free = shutil.disk_usage(env_path.parents[2]).free
            disk_free_bytes = min(free, disk_free_bytes) if disk_free_bytes else free
            result["disk_free_bytes"] = disk_free_bytes
        except OSError:
            result["reason"] = "builder_directory_unavailable"
            return result
        if len(str(env_path).encode("utf-16-le")) // 2 + 145 >= 260:
            result["reason"] = "builder_path_too_long"
            return result
    if marker_path.is_file():
        try:
            marker = json.loads(marker_path.read_text())
            result["environment_bytes"] = marker.get("environment_bytes")
            result["environment_reusable"] = bool(marker.get("resolved_packages"))
        except (OSError, ValueError):
            pass
    if manifest.task != "detection":
        result["reason"] = "task_unsupported"
        return result
    if supported_platforms and platform_id not in {str(item or "").strip().lower() for item in supported_platforms}:
        result["reason"] = "platform_unsupported"
        return result
    if not _builder_metadata_complete(manifest):
        result["reason"] = "builder_metadata_missing"
        return result
    if disk_free_bytes > 0 and disk_free_bytes < minimum_disk_free_bytes:
        result["reason"] = "insufficient_disk_space"
        return result
    if backend == "container_local":
        result["container_runtime"] = runtime_name
        if platform_id != "linux":
            result["reason"] = "platform_unsupported"
            return result
        if not runtime_path:
            result["reason"] = "container_runtime_missing"
            return result
        result["supported"] = True
        result["reason"] = "ok"
        return result
    if backend == "host_python":
        result["container_runtime"] = f"Python {python_version}" if python_version else "Python"
        version_tuple = _parse_python_version(python_version)
        if version_tuple is None:
            result["reason"] = "python_runtime_missing"
            return result
        if version_tuple < (3, 10, 0):
            result["reason"] = "python_version_unsupported"
            return result
        if _builder_family(manifest) == "rfdetr" and not _windows_rfdetr_wheels(host_python_path):
            missing_tools = _missing_rfdetr_build_tools()
            result["missing_tools"] = missing_tools
            if missing_tools:
                result["reason"] = "rfdetr_build_tool_missing"
                return result
        result["supported"] = True
        result["reason"] = "ok"
        return result
    return result


def _write_builder_context(context_dir: Path, *, family: str) -> None:
    context_dir.mkdir(parents=True, exist_ok=True)
    if family == "rtmdet":
        (context_dir / "Dockerfile").write_text(_BUILDER_DOCKERFILE, encoding="utf-8")
        (context_dir / "rtmdet_export.py").write_text(_RTMDET_EXPORT_SCRIPT, encoding="utf-8")
        return
    if family == "rfdetr":
        (context_dir / "rfdetr_export.py").write_text(_RFDETR_EXPORT_SCRIPT, encoding="utf-8")


def _run_logged_command(
    argv: list[str],
    *,
    cwd: Path | None,
    log_path: Path,
    cancel_check: CancelCheck | None = None,
    on_progress: ProgressCallback | None = None,
) -> None:
    log_path.parent.mkdir(parents=True, exist_ok=True)
    with log_path.open("a", encoding="utf-8") as handle:
        handle.write(f"$ {' '.join(argv)}\n")
        handle.flush()
        process = subprocess.Popen(
            argv,
            cwd=str(cwd) if cwd is not None else None,
            stdout=handle,
            stderr=subprocess.STDOUT,
            text=True,
        )
        observed_size = log_path.stat().st_size
        while True:
            current_size = log_path.stat().st_size
            if current_size > observed_size:
                _emit(on_progress, last_activity_at=time.time(), activity_kind="process_output", output_bytes=current_size, progress_mode="indeterminate")
                observed_size = current_size
            returncode = process.poll()
            if returncode is not None:
                handle.write(f"\n[exit_code] {returncode}\n")
                break
            if cancel_check is not None and cancel_check():
                handle.write("\n[canceled] top-level cancel requested\n")
                handle.flush()
                try:
                    process.terminate()
                    process.wait(timeout=5.0)
                except Exception:
                    try:
                        process.kill()
                    except Exception:
                        pass
                    process.wait(timeout=5.0)
                raise BuildCancelledError(f"Builder command canceled: {' '.join(argv)}")
            time.sleep(0.2)
    if returncode != 0:
        tail = ""
        try:
            tail = "\n".join(log_path.read_text(encoding="utf-8").splitlines()[-20:])
        except Exception:
            tail = ""
        detail = tail.lower()
        if "winerror 206" in detail or "long path" in detail or "filename too long" in detail:
            raise RuntimeError("builder_path_too_long")
        if "no space left" in detail or "winerror 112" in detail:
            raise RuntimeError("insufficient_disk_space")
        if "permission denied" in detail or "winerror 5" in detail:
            raise RuntimeError("builder_permission_denied")
        if any(reason in detail for reason in ("connection refused", "timed out", "network is unreachable",
                                                "temporary failure in name resolution", "getaddrinfo failed")):
            raise RuntimeError("builder_network_error")
        if "no matching distribution" in detail:
            raise RuntimeError("builder_package_unavailable")
        raise RuntimeError(f"Builder command failed with exit code {returncode}")


def _container_image_exists(runtime_path: str, image_ref: str) -> bool:
    completed = subprocess.run(
        [runtime_path, "image", "inspect", image_ref],
        capture_output=True,
        text=True,
        check=False,
    )
    return completed.returncode == 0


def _emit(on_progress: ProgressCallback | None, **payload: Any) -> None:
    payload.setdefault("progress_mode", "indeterminate")
    if on_progress is None:
        return
    on_progress(dict(payload))


def _write_provenance(path: Path, payload: dict[str, Any]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(payload, ensure_ascii=False, indent=2, sort_keys=True), encoding="utf-8")



_BUILDER_LOCKS: dict[str, threading.Lock] = {}
_BUILDER_LOCKS_GUARD = threading.Lock()


def _environment_lock(env_dir: Path) -> threading.Lock:
    with _BUILDER_LOCKS_GUARD:
        return _BUILDER_LOCKS.setdefault(str(env_dir.resolve()), threading.Lock())


def builder_environment_info(env_dir: Path) -> dict[str, Any]:
    size = sum(path.stat().st_size for path in env_dir.rglob("*") if path.is_file() and not path.is_symlink()) if env_dir.is_dir() else 0
    return {"environment_bytes": size, "environment_reusable": _venv_marker_path(env_dir).is_file(),
            "cache_policy": "Builder retained for reuse; temporary exports removed after success; explicit cleanup preserves models and provenance."}


def cleanup_builder_environment(env_dir: Path) -> dict[str, Any]:
    lock = _environment_lock(env_dir)
    if not lock.acquire(blocking=False):
        raise RuntimeError("Builder environment is in use; wait for every preparation job to finish")
    try:
        with _windows_guard(env_dir, None, wait=False):
            if _redirected(env_dir):
                raise RuntimeError("Refusing to clean a symbolic-link builder environment")
            info = builder_environment_info(env_dir)
            if env_dir.exists():
                shutil.rmtree(env_dir)
            return {"removed_bytes": info["environment_bytes"], "models_preserved": True, "provenance_preserved": True}
    finally:
        lock.release()


@contextmanager
def _use_builder_environment(env_dir: Path, cancel_check: CancelCheck | None, on_progress: ProgressCallback | None):
    lock = _environment_lock(env_dir)
    _emit(on_progress, phase="waiting_for_builder", progress_mode="indeterminate")
    while not lock.acquire(timeout=0.2):
        if cancel_check is not None and cancel_check():
            raise BuildCancelledError("Canceled while waiting for shared builder environment")
    try:
        with _windows_guard(env_dir, cancel_check, wait=True):
            yield
    finally:
        lock.release()

def _venv_python_path(env_dir: Path) -> Path:
    scripts_dir = "Scripts" if os.name == "nt" else "bin"
    executable_name = "python.exe" if os.name == "nt" else "python"
    return env_dir / scripts_dir / executable_name


def _venv_marker_path(env_dir: Path) -> Path:
    return env_dir / ".toposync-builder.json"


def _ensure_host_python_env(
    *,
    python_executable: str,
    env_dir: Path,
    log_path: Path,
    cancel_check: CancelCheck | None = None,
    on_progress: ProgressCallback | None = None,
) -> str:
    marker_path = _venv_marker_path(env_dir)
    venv_python = _venv_python_path(env_dir)
    if venv_python.is_file() and marker_path.is_file():
        try:
            marker = json.loads(marker_path.read_text(encoding="utf-8"))
            if (
                isinstance(marker, dict)
                and str(marker.get("pip_spec") or "").strip() == _rfdetr_pip_spec()
                and str(marker.get("python") or "").strip() == _python_version_text(python_executable)
                and bool(marker.get("resolved_packages"))
                and (env_dir.parent / f"{env_dir.name}.requirements.txt").is_file()
            ):
                return str(venv_python)
        except Exception:
            pass

    if _redirected(env_dir):
        raise RuntimeError("Refusing to recreate a symbolic-link builder environment")
    if env_dir.exists():
        shutil.rmtree(env_dir)
    env_dir.parent.mkdir(parents=True, exist_ok=True)
    _run_logged_command(
        [python_executable, "-m", "venv", str(env_dir)],
        cwd=None,
        log_path=log_path,
        cancel_check=cancel_check,
        on_progress=on_progress,
    )
    venv_python = _venv_python_path(env_dir)
    if not venv_python.is_file():
        raise FileNotFoundError(f"Builder virtualenv python not found: {venv_python}")
    _run_logged_command(
        [str(venv_python), "-m", "pip", "install", "pip==25.3", "setuptools==80.9.0", "wheel==0.45.1"],
        cwd=None,
        log_path=log_path,
        cancel_check=cancel_check,
        on_progress=on_progress,
    )
    inventory_path = env_dir.parent / f"{env_dir.name}.requirements.txt"
    requirements = ["-r", str(inventory_path)] if inventory_path.is_file() else _fresh_rfdetr_requirements(python_executable)
    binary_options = ["--only-binary=:all:"] if _windows_rfdetr_wheels(python_executable) else []
    _run_logged_command(
        [str(venv_python), "-m", "pip", "install", *binary_options, *requirements],
        cwd=None,
        log_path=log_path,
        cancel_check=cancel_check,
        on_progress=on_progress,
    )
    resolved = subprocess.run([str(venv_python), "-m", "pip", "freeze", "--all"], capture_output=True, text=True, check=True, timeout=60)
    inventory_path.write_text(resolved.stdout, encoding="utf-8")
    environment_bytes = builder_environment_info(env_dir)["environment_bytes"]
    marker_path.write_text(
        json.dumps(
            {
                "environment_bytes": environment_bytes,
                "resolved_requirements": str(inventory_path),
                "resolved_packages": resolved.stdout.splitlines(),
                "created_at": float(time.time()),
                "pip_spec": _rfdetr_pip_spec(),
                "python": _python_version_text(python_executable),
            },
            indent=2,
            sort_keys=True,
        ),
        encoding="utf-8",
    )
    return str(venv_python)



def run_local_builder(manifest: ModelManifest, *, data_dir: str | Path | None, job_id: str,
                      requested_by: dict[str, Any] | None = None, on_progress: ProgressCallback | None = None,
                      cancel_check: CancelCheck | None = None) -> dict[str, Any]:
    paths = local_build_paths(manifest, data_dir=data_dir, job_id=job_id)
    with _use_builder_environment(paths["env_dir"], cancel_check, on_progress):
        return _run_local_builder_locked(manifest, data_dir=data_dir, job_id=job_id,
            requested_by=requested_by, on_progress=on_progress, cancel_check=cancel_check)

def _run_local_builder_locked(
    manifest: ModelManifest,
    *,
    data_dir: str | Path | None,
    job_id: str,
    requested_by: dict[str, Any] | None = None,
    on_progress: ProgressCallback | None = None,
    cancel_check: CancelCheck | None = None,
) -> dict[str, Any]:
    probe = probe_local_builder(manifest, data_dir=data_dir)
    if not bool(probe.get("supported")):
        raise RuntimeError(f"Local build is not available for {manifest.model_id}: {probe.get('reason')}")

    paths = local_build_paths(manifest, data_dir=data_dir, job_id=job_id)
    workspace_dir = paths["workspace_dir"]
    context_dir = paths["context_dir"]
    output_path = paths["output_path"]
    builder_metadata_path = paths["builder_metadata_path"]
    build_log_path = paths["build_log_path"]
    export_log_path = paths["export_log_path"]
    provenance_path = paths["provenance_path"]
    workspace_dir.mkdir(parents=True, exist_ok=True)

    provenance: dict[str, Any] = {
        "job_id": job_id,
        "model_id": manifest.model_id,
        "display_name": manifest.display_name,
        "started_at": float(time.time()),
        "requested_by": dict(requested_by or {}),
        "accepted_source_labels": accepted_upstream_sources(manifest),
        "upstream_terms_acknowledged": True,
        "builder_backend": probe.get("backend"),
        "builder_family": probe.get("family"),
        "container_runtime": probe.get("container_runtime"),
        "image_ref": probe.get("image_ref"),
        "builder_versions": _builder_versions(manifest),
        "checkpoint_url": _checkpoint_url(manifest),
        "source_url": _source_url(manifest),
        "config_url": str(getattr(getattr(manifest, "acquisition", None), "config_url", "") or ""),
        "artifact_sha256_expected": str(manifest.sha256 or "").strip().lower(),
        "workspace_dir": str(workspace_dir),
        "output_path": str(output_path),
        "status": "running",
    }
    _write_provenance(provenance_path, provenance)

    family = _builder_family(manifest)
    try:
        _emit(on_progress, status="installing", phase="preflight", progress_pct=5.0)

        if family == "rtmdet":
            runtime_path = str(probe.get("container_runtime_path") or "").strip()
            image_ref = str(probe.get("image_ref") or "").strip()
            config_file = _config_basename(manifest)
            checkpoint_url = _checkpoint_url(manifest)
            _write_builder_context(context_dir, family=family)
            force_rebuild = str(os.getenv("TOPOSYNC_VISION_LOCAL_BUILDER_FORCE_REBUILD") or "").strip().lower() in {"1", "true", "yes"}
            if force_rebuild or not _container_image_exists(runtime_path, image_ref):
                _emit(on_progress, status="installing", phase="building_image", progress_pct=15.0)
                _run_logged_command(
                    [runtime_path, "build", "-t", image_ref, str(context_dir)],
                    cwd=context_dir,
                    log_path=build_log_path,
                    cancel_check=cancel_check,
                    on_progress=on_progress,
                )

            _emit(on_progress, status="installing", phase="exporting_onnx", progress_pct=55.0)
            _run_logged_command(
                [
                    runtime_path,
                    "run",
                    "--rm",
                    "-v",
                    f"{workspace_dir}:/workspace",
                    image_ref,
                    "--model-id",
                    manifest.model_id,
                    "--checkpoint-url",
                    checkpoint_url,
                    "--config-file",
                    config_file,
                    "--output-path",
                    f"/workspace/output/{output_path.name}",
                ],
                cwd=workspace_dir,
                log_path=export_log_path,
                cancel_check=cancel_check,
                on_progress=on_progress,
            )
        elif family == "rfdetr":
            spec = _rfdetr_model_spec(manifest)
            if spec is None:
                raise RuntimeError(f"Unsupported RF-DETR manifest for local build: {manifest.model_id}")
            _write_builder_context(context_dir, family=family)
            _emit(on_progress, status="installing", phase="setting_up_python", progress_pct=15.0)
            _emit(on_progress, status="installing", phase="installing_dependencies", progress_pct=30.0)
            venv_python = _ensure_host_python_env(
                python_executable=str(probe.get("host_python_path") or "").strip(),
                env_dir=paths["env_dir"],
                log_path=build_log_path,
                cancel_check=cancel_check,
                on_progress=on_progress,
            )
            marker = json.loads(_venv_marker_path(paths["env_dir"]).read_text(encoding="utf-8"))
            provenance["resolved_environment"] = marker
            _write_provenance(provenance_path, provenance)
            weights_dir = workspace_dir / "weights"
            output_dir = workspace_dir / "output"
            weights_dir.mkdir(parents=True, exist_ok=True)
            output_dir.mkdir(parents=True, exist_ok=True)
            _emit(on_progress, status="installing", phase="exporting_onnx", progress_pct=55.0)
            _run_logged_command(
                [
                    venv_python,
                    str(context_dir / "rfdetr_export.py"),
                    "--model-class",
                    spec["class_name"],
                    "--weights-path",
                    str(weights_dir / spec["weights_filename"]),
                    "--checkpoint-url",
                    _checkpoint_url(manifest),
                    "--output-dir",
                    str(output_dir),
                    "--output-path",
                    str(output_path),
                    "--metadata-path",
                    str(builder_metadata_path),
                    *_rfdetr_export_shape_args(manifest, spec=spec),
                ],
                cwd=workspace_dir,
                log_path=export_log_path,
                cancel_check=cancel_check,
                on_progress=on_progress,
            )
            if builder_metadata_path.is_file():
                try:
                    metadata = json.loads(builder_metadata_path.read_text(encoding="utf-8"))
                    if isinstance(metadata, dict):
                        provenance["builder_metadata"] = metadata
                except Exception:
                    pass
        else:
            raise RuntimeError(f"Unsupported local builder family for {manifest.model_id}: {family}")

        if not output_path.is_file():
            raise FileNotFoundError(f"Local builder did not produce output for {manifest.model_id}: {output_path}")

        provenance.update(
            {
                "status": "completed",
                "finished_at": float(time.time()),
                "build_log_path": str(build_log_path),
                "export_log_path": str(export_log_path),
            }
        )
        _write_provenance(provenance_path, provenance)
        return {
            "workspace_dir": str(workspace_dir),
            "output_path": str(output_path),
            "provenance_path": str(provenance_path),
            "build_log_path": str(build_log_path),
            "export_log_path": str(export_log_path),
            "container_runtime": str(probe.get("container_runtime") or ""),
            "image_ref": str(probe.get("image_ref") or ""),
            "builder_metadata_path": str(builder_metadata_path),
        }
    except Exception as exc:
        provenance.update(
            {
                "status": "failed",
                "finished_at": float(time.time()),
                "error": str(exc),
                "build_log_path": str(build_log_path),
                "export_log_path": str(export_log_path),
            }
        )
        _write_provenance(provenance_path, provenance)
        raise


def cleanup_local_builder_workspace(workspace_dir: str | Path) -> None:
    path = Path(workspace_dir).expanduser().resolve()
    if not path.exists():
        return
    shutil.rmtree(path, ignore_errors=True)
