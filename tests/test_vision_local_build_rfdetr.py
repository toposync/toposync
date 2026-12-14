from __future__ import annotations

import sys
from pathlib import Path

import pytest

from toposync_ext_vision.registry import build_default_model_registry
import toposync_ext_vision.registry.local_build as local_build_mod
from toposync_ext_vision.registry.local_build import _rfdetr_export_shape_args


def test_rfdetr_export_shape_args_omit_override_for_official_resolution() -> None:
    registry = build_default_model_registry()
    manifest = registry.resolve_detector_manifest("rfdetr_det_medium")

    assert _rfdetr_export_shape_args(manifest) == []


def test_rfdetr_export_shape_args_include_override_for_custom_square_resolution() -> None:
    registry = build_default_model_registry()
    manifest = registry.resolve_detector_manifest("rfdetr_det_medium")
    overridden = manifest.model_copy(
        update={
            "input": manifest.input.model_copy(
                update={
                    "width": 560,
                    "height": 560,
                }
            )
        }
    )

    assert _rfdetr_export_shape_args(overridden) == ["--height", "560", "--width", "560"]


def test_rfdetr_export_shape_args_reject_non_square_resolution() -> None:
    registry = build_default_model_registry()
    manifest = registry.resolve_detector_manifest("rfdetr_det_medium")
    overridden = manifest.model_copy(
        update={
            "input": manifest.input.model_copy(
                update={
                    "width": 640,
                    "height": 576,
                }
            )
        }
    )

    with pytest.raises(RuntimeError, match="square input sizes"):
        _rfdetr_export_shape_args(overridden)


def test_rfdetr_local_builder_probe_accepts_available_toolchain(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    registry = build_default_model_registry()
    manifest = registry.resolve_detector_manifest("rfdetr_det_nano")

    def _which(candidate: str) -> str:
        return f"/usr/bin/{candidate}"

    monkeypatch.setattr(local_build_mod.shutil, "which", _which)
    monkeypatch.delenv("TOPOSYNC_VISION_LOCAL_BUILDER_PYTHON", raising=False)
    def unexpected_subprocess(*args, **kwargs):
        pytest.fail("Unexpected Python subprocess")

    monkeypatch.setattr(local_build_mod.subprocess, "run", unexpected_subprocess)

    probe = local_build_mod.probe_local_builder(manifest, data_dir=tmp_path)

    assert probe["supported"] is True
    assert probe["python_version"] == ".".join(map(str, sys.version_info[:3]))
    assert probe["reason"] == "ok"
    assert probe["missing_tools"] == []


@pytest.mark.parametrize(
    ("version", "reason"),
    [("", "python_runtime_missing"), ("3.9.18", "python_version_unsupported")],
)
def test_rfdetr_reports_only_confirmed_old_python_as_unsupported(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, version: str, reason: str
) -> None:
    manifest = build_default_model_registry().resolve_detector_manifest("rfdetr_det_medium")
    monkeypatch.setattr(local_build_mod, "_python_version_text", lambda executable: version)
    assert local_build_mod.probe_local_builder(manifest, data_dir=tmp_path)["reason"] == reason


def test_rfdetr_local_builder_probe_blocks_when_cmake_is_missing(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    registry = build_default_model_registry()
    manifest = registry.resolve_detector_manifest("rfdetr_det_nano")

    def _which(candidate: str) -> str | None:
        if candidate == "cmake":
            return None
        return f"/usr/bin/{candidate}"

    monkeypatch.setattr(local_build_mod.shutil, "which", _which)

    probe = local_build_mod.probe_local_builder(manifest, data_dir=tmp_path)

    assert probe["supported"] is False
    assert probe["reason"] == "rfdetr_build_tool_missing"
    assert probe["missing_tools"] == ["cmake"]


def test_rfdetr_local_builder_probe_blocks_when_compilers_are_missing(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    registry = build_default_model_registry()
    manifest = registry.resolve_detector_manifest("rfdetr_det_nano")
    available_tools = {"cmake"}

    def _which(candidate: str) -> str | None:
        if candidate in available_tools:
            return f"/usr/bin/{candidate}"
        return None

    monkeypatch.setattr(local_build_mod.shutil, "which", _which)

    probe = local_build_mod.probe_local_builder(manifest, data_dir=tmp_path)

    assert probe["supported"] is False
    assert probe["reason"] == "rfdetr_build_tool_missing"
    assert probe["missing_tools"] == ["c_compiler", "cxx_compiler"]


def test_windows_wheel_recipe_is_limited_to_qualified_interpreter(monkeypatch):
    monkeypatch.setattr(local_build_mod.sysconfig, "get_platform", lambda: "win-amd64")
    monkeypatch.setattr(sys, "version_info", (3, 12, 9))
    monkeypatch.delenv("TOPOSYNC_VISION_RFDETR_PIP_SPEC", raising=False)
    assert local_build_mod._windows_rfdetr_wheels(sys.executable)
    assert not local_build_mod._windows_rfdetr_wheels("/different/python")
    monkeypatch.setenv("TOPOSYNC_VISION_RFDETR_PIP_SPEC", "custom-rfdetr")
    assert not local_build_mod._windows_rfdetr_wheels(sys.executable)


def test_fresh_linux_export_uses_cpu_wheels_only_for_matching_tags(monkeypatch):
    from packaging.tags import Tag

    monkeypatch.setattr(sys, "platform", "linux")
    monkeypatch.delenv("TOPOSYNC_VISION_RFDETR_PIP_SPEC", raising=False)
    for arch in ("aarch64", "x86_64"):
        tag = Tag("cp312", "cp312", f"manylinux_2_28_{arch}")
        monkeypatch.setattr(local_build_mod, "sys_tags", lambda: iter([tag]))
        recipe, torch, torchvision = local_build_mod._fresh_rfdetr_requirements(sys.executable)
        assert recipe == local_build_mod._DEFAULT_RFDETR_PIP_SPEC
        assert torch.startswith("torch @ ") and torchvision.startswith("torchvision @ ")
        assert all(f"%2Bcpu-{tag}.whl#sha256=" in wheel for wheel in (torch, torchvision))
    assert len(local_build_mod._fresh_rfdetr_requirements("/different/python")) == 1
    monkeypatch.setattr(local_build_mod, "sys_tags", lambda: iter([Tag("cp311", "cp311", tag.platform)]))
    assert len(local_build_mod._fresh_rfdetr_requirements(sys.executable)) == 1
    monkeypatch.setenv("TOPOSYNC_VISION_RFDETR_PIP_SPEC", "custom-rfdetr")
    assert local_build_mod._fresh_rfdetr_requirements(sys.executable) == ["custom-rfdetr"]


def test_windows_builder_path_is_bounded_and_separates_data_and_recipe(tmp_path, monkeypatch):
    base = tmp_path / ("á" * 93)
    local = Path("User") / "Local"
    env = local_build_mod._windows_environment(base, local)
    assert env == local_build_mod._windows_environment(base / ".", local)
    assert len(str(env.relative_to(local))) <= 32
    assert env != local_build_mod._windows_environment(base / "other", local)
    monkeypatch.setenv("TOPOSYNC_VISION_RFDETR_PIP_SPEC", "custom[onnx]==2.0")
    other = local_build_mod._windows_environment(base, local)
    assert env != other and other.parent == env.parent


def test_windows_builder_refuses_unowned_directory(tmp_path):
    if sys.platform != "win32":
        pytest.skip("Windows interprocess lock")
    env = local_build_mod._windows_environment(tmp_path / "data", tmp_path)
    env.mkdir(parents=True)
    sentinel = env / "foreign"
    sentinel.write_text("preserve")
    with pytest.raises(RuntimeError, match="Unrecognized"):
        local_build_mod.cleanup_builder_environment(env)
    assert sentinel.is_file()


def test_preparation_entry_does_not_serialize_job_diagnostics(tmp_path, monkeypatch):
    from toposync_ext_vision.registry import get_default_model_install_manager
    from toposync_ext_vision.registry.recommendations import detection_preparation_entry

    manager = get_default_model_install_manager(data_dir=str(tmp_path))
    job = {"status": "installing", "phase": "installing_dependencies", "progress_pct": 30,
           "build_log_path": "private", "requested_by": {"name": "private"}}
    monkeypatch.setattr(manager, "get_job", lambda model_id: job)
    def read():
        return detection_preparation_entry("rfdetr_det_medium", data_dir=str(tmp_path))
    active = read()
    assert active["availability"] == "preparing"
    assert active["install_job"]["progress_pct"] == 30
    assert "private" not in str(active)
    job.update(status="failed", error="builder_path_too_long: private")
    failed = read()
    assert failed["install_job"]["error"] == "builder_path_too_long"
    assert "private" not in str(failed)
    assert "artifact_path" not in failed
    assert detection_preparation_entry("not-a-model", data_dir=str(tmp_path)) is None


def test_builder_probes_only_relevant_runtimes(tmp_path, monkeypatch):
    manifest = build_default_model_registry().resolve_detector_manifest("rfdetr_det_medium")
    def forbidden():
        pytest.fail("unrelated runtime lookup")
    monkeypatch.setattr(local_build_mod, "_preferred_container_runtime", forbidden)
    status = local_build_mod.probe_local_builder(manifest, data_dir=tmp_path)
    assert status["container_runtime_path"] == ""
    assert status["host_python_path"]
    monkeypatch.setattr(local_build_mod, "_preferred_host_python", forbidden)
    container = manifest.model_copy(update={
        "acquisition": manifest.acquisition.model_copy(update={"builder_backend": "container_local"})
    })
    status = local_build_mod.probe_local_builder(
        container, data_dir=tmp_path, system_info={"platform": {"system": "Windows"}}
    )
    assert not status["supported"]
    assert status["reason"] == "platform_unsupported"
