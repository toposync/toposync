from __future__ import annotations

from toposync_ext_vision.processing.runtime_upgrades import collect_runtime_upgrade_guidance
import toposync_ext_vision.processing.runtime_upgrades as runtime_upgrades


def test_runtime_upgrade_guidance_recommends_cuda_for_nvidia_cpu_bundle(monkeypatch) -> None:  # noqa: ANN001
    monkeypatch.setattr(runtime_upgrades, "installed_onnxruntime_packages", lambda: ["onnxruntime"])
    monkeypatch.setattr(
        runtime_upgrades,
        "probe_gpu_adapters",
        lambda **_kwargs: [
            {"name": "NVIDIA GeForce RTX 4060", "vendor": "nvidia", "source": "nvidia-smi"}
        ],
    )

    guidance = collect_runtime_upgrade_guidance(
        system_info={"platform": {"system": "Linux"}},
        execution_providers=["CPUExecutionProvider"],
    )

    assert guidance["current_variant"] == "cpu"
    assert guidance["hardware"]["nvidia_detected"] is True
    suggestions = guidance["suggestions"]
    assert len(suggestions) == 1
    assert suggestions[0]["package_name"] == "toposync-vision-cuda"
    assert suggestions[0]["replacement_required"] is True
    assert "pip uninstall -y toposync toposync-vision-cuda toposync-vision-directml onnxruntime" in suggestions[0]["replace_command"]


def test_runtime_upgrade_guidance_recommends_directml_for_windows_gpu(monkeypatch) -> None:  # noqa: ANN001
    monkeypatch.setattr(runtime_upgrades, "installed_onnxruntime_packages", lambda: ["onnxruntime"])
    monkeypatch.setattr(
        runtime_upgrades,
        "probe_gpu_adapters",
        lambda **_kwargs: [
            {"name": "Intel Iris Xe Graphics", "vendor": "intel", "source": "win32_video_controller"}
        ],
    )

    guidance = collect_runtime_upgrade_guidance(
        system_info={"platform": {"system": "Windows"}},
        execution_providers=["CPUExecutionProvider"],
    )

    assert guidance["current_variant"] == "cpu"
    assert guidance["hardware"]["windows_gpu_detected"] is True
    suggestions = guidance["suggestions"]
    assert len(suggestions) == 1
    assert suggestions[0]["package_name"] == "toposync-vision-directml"
    assert suggestions[0]["provider_id"] == "DmlExecutionProvider"


def test_runtime_upgrade_guidance_skips_cuda_when_already_available(monkeypatch) -> None:  # noqa: ANN001
    monkeypatch.setattr(runtime_upgrades, "installed_onnxruntime_packages", lambda: ["onnxruntime-gpu"])
    monkeypatch.setattr(
        runtime_upgrades,
        "probe_gpu_adapters",
        lambda **_kwargs: [
            {"name": "NVIDIA GeForce RTX 4060", "vendor": "nvidia", "source": "nvidia-smi"}
        ],
    )

    guidance = collect_runtime_upgrade_guidance(
        system_info={"platform": {"system": "Linux"}},
        execution_providers=["CUDAExecutionProvider", "CPUExecutionProvider"],
    )

    assert guidance["current_variant"] == "cuda"
    assert guidance["suggestions"] == []


def test_package_gpu_is_not_cuda_capability(monkeypatch):
    monkeypatch.setattr(runtime_upgrades, "installed_onnxruntime_packages", lambda: ["onnxruntime-gpu"])
    monkeypatch.setattr(runtime_upgrades, "probe_gpu_adapters", lambda **kwargs: [])
    guidance = collect_runtime_upgrade_guidance(system_info={}, execution_providers=["CPUExecutionProvider"])
    assert guidance["current_variant"] == "cpu"
    assert guidance["suggestions"][0]["id"] == "cuda"
    assert guidance["suggestions"][0]["replacement_required"]


def test_overlapping_distributions_prevent_certification(monkeypatch):
    monkeypatch.setattr(runtime_upgrades, "installed_onnxruntime_packages", lambda: ["onnxruntime", "onnxruntime-gpu"])
    monkeypatch.setattr(runtime_upgrades, "probe_gpu_adapters", lambda **kwargs: [])
    guidance = collect_runtime_upgrade_guidance(system_info={}, execution_providers=["CUDAExecutionProvider", "CPUExecutionProvider"])
    assert guidance["package_conflict"] is True
    assert guidance["functional_test"] == {"state": "not_reached", "reason": "overlapping_distributions"}
    assert guidance["suggestions"][0]["reason"] == "overlapping_distributions"


def test_metadata_without_imported_provider_is_unavailable(monkeypatch):
    monkeypatch.setattr(runtime_upgrades, "installed_onnxruntime_packages", lambda: ["onnxruntime-gpu"])
    monkeypatch.setattr(runtime_upgrades, "probe_gpu_adapters", lambda **kwargs: [])
    guidance = collect_runtime_upgrade_guidance(system_info={}, execution_providers=[])
    assert guidance["current_variant"] == "none"
    assert guidance["functional_test"]["reason"] == "provider_unavailable"


def test_upgrade_commands_use_candidate_constraints_and_local_wheels(monkeypatch):
    monkeypatch.setattr(runtime_upgrades, "installed_onnxruntime_packages", lambda: ["onnxruntime"])
    monkeypatch.setattr(runtime_upgrades, "probe_gpu_adapters", lambda **kwargs: [{"name": "NVIDIA", "vendor": "nvidia"}])
    result = runtime_upgrades.collect_runtime_upgrade_guidance(system_info={}, execution_providers=["CPUExecutionProvider"])
    command = result["suggestions"][0]["install_command"]
    assert "--require-hashes -r requirements/runtime-cuda.txt" in command
    assert "-c requirements/runtime-cuda.constraints.txt --no-index --find-links ./wheelhouse" in command
    assert "--no-deps" not in command
    assert "Older published bundles" in result["suggestions"][0]["note"]
