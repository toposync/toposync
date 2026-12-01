from __future__ import annotations

import asyncio
import json
import sys
import threading
import time
from pathlib import Path
from types import SimpleNamespace

import pytest

from toposync_ext_vision.registry import local_build, model_store
from toposync_ext_vision.registry.installer import VisionModelInstallManager
from toposync_ext_vision.registry.manifests import ModelRegistry, ModelRegistryError, load_manifest_file
from test_vision_model_install_api import _write_constant_detection_model, _write_manifest, _sha256


def fixture_manifest(tmp_path):
    artifact = _write_constant_detection_model(tmp_path / "detector.onnx")
    return load_manifest_file(_write_manifest(tmp_path / "detector.json", artifact_path=artifact, sha256=_sha256(artifact)))


def test_validation_receipt_reuses_session_check_and_invalidates_artifact_and_runtime(tmp_path, monkeypatch):
    manifest = fixture_manifest(tmp_path)
    original = model_store._validate_manifest_runtime
    calls = []
    def validate(value):
        calls.append(value.model_id)
        return original(value)
    monkeypatch.setattr(model_store, "_validate_manifest_runtime", validate)
    monkeypatch.setattr(model_store, "_runtime_identity", lambda: ("runtime-a",))
    first = model_store.model_validation_receipt(manifest)
    assert first["state"] == "verified"
    assert first["checksum_source"] == "upstream_compared"
    assert model_store.model_validation_receipt(manifest) == first
    assert len(calls) == 1
    monkeypatch.setattr(model_store, "_runtime_identity", lambda: ("runtime-b",))
    assert model_store.model_validation_receipt(manifest)["state"] == "verified"
    assert len(calls) == 2
    manifest.resolve_artifact_path().write_bytes(b"corrupt")
    assert model_store.model_validation_receipt(manifest)["state"] == "invalid"
    manifest.resolve_artifact_path().unlink()
    assert model_store.model_validation_receipt(manifest)["state"] == "missing"


@pytest.mark.parametrize("expected_checksum", ["", " \t\n"])
def test_validation_does_not_treat_locally_computed_hash_as_upstream_verification(tmp_path, expected_checksum):
    manifest = fixture_manifest(tmp_path).model_copy(update={"sha256": expected_checksum})
    receipt = model_store.model_validation_receipt(manifest)
    assert receipt["state"] == "verified"
    assert receipt["checksum_source"] == "locally_computed"
    assert len(receipt["sha256"]) == 64
    incompatible = manifest.model_copy(update={"postprocess": manifest.postprocess.model_copy(update={"type": "unsupported"})})
    assert model_store.model_validation_receipt(incompatible)["state"] == "invalid"


@pytest.mark.parametrize("checksum_format", ["lowercase", "uppercase", "whitespace"])
def test_validation_normalizes_primary_expected_checksum(tmp_path, checksum_format):
    manifest = fixture_manifest(tmp_path)
    expected = manifest.sha256
    if checksum_format == "uppercase":
        expected = expected.upper()
    elif checksum_format == "whitespace":
        expected = f" \t{expected.upper()}\n"
    manifest = manifest.model_copy(update={"sha256": expected})
    receipt = model_store.model_validation_receipt(manifest)
    assert receipt["state"] == "verified"
    assert receipt["checksum_source"] == "upstream_compared"
    assert receipt["sha256"] == _sha256(manifest.resolve_artifact_path())
    manifest.resolve_artifact_path().write_bytes(b"corrupted")
    assert model_store.model_validation_receipt(manifest)["state"] == "invalid"


@pytest.mark.parametrize("expected_checksum", ["AB" * 32, " " + "ab" * 32 + " "])
def test_auxiliary_checksum_contract_remains_strict(expected_checksum):
    from pydantic import ValidationError
    from toposync_ext_vision.registry.manifests import ModelAuxiliaryArtifact

    with pytest.raises(ValidationError, match="sha256"):
        ModelAuxiliaryArtifact(path="detector/labels.json", source_url="https://example.test/labels.json", sha256=expected_checksum)


def test_local_already_ready_rejects_corruption_and_retry_requires_recorded_consent(tmp_path):
    manifest = fixture_manifest(tmp_path)
    manager = VisionModelInstallManager(data_dir=tmp_path)
    ready = manager._start_local_build(manifest=manifest, force=False, requested_by={})
    assert ready["phase"] == "already_ready"
    manifest.resolve_artifact_path().write_bytes(b"broken")
    with pytest.raises(ModelRegistryError, match="Checksum"):
        manager._start_local_build(manifest=manifest, force=False, requested_by={})
    with pytest.raises(ModelRegistryError, match="failed or canceled"):
        manager.retry_install(model_id=manifest.model_id, model_registry=ModelRegistry([manifest]))
    manager._jobs[manifest.model_id].update(status="failed", source_kind="local_build")
    with pytest.raises(ModelRegistryError, match="acknowledged"):
        manager.retry_install(model_id=manifest.model_id, model_registry=ModelRegistry([manifest]))


def test_builder_cleanup_rejects_shared_environment_in_use_and_preserves_other_data(tmp_path):
    env = tmp_path / "_builder_envs" / "rfdetr"
    env.mkdir(parents=True)
    (env / "dependency").write_bytes(b"package")
    inventory = env.with_suffix(".requirements.txt")
    inventory.write_text("dependency==1.0\n")
    model = tmp_path / "ready.onnx"
    model.write_bytes(b"model")
    with local_build._use_builder_environment(env, None, None):
        with pytest.raises(RuntimeError, match="in use"):
            local_build.cleanup_builder_environment(env)
    result = local_build.cleanup_builder_environment(env)
    assert result["removed_bytes"] == 7
    assert model.read_bytes() == b"model"
    assert inventory.is_file()
    assert not env.exists()


def test_waiting_for_shared_builder_can_be_canceled(tmp_path):
    env = tmp_path / "builder"
    with local_build._use_builder_environment(env, None, None):
        with pytest.raises(local_build.BuildCancelledError):
            with local_build._use_builder_environment(env, lambda: True, None):
                pytest.fail("Shared builder must not be entered concurrently")


def test_logged_process_reports_output_only_when_observed_and_can_cancel(tmp_path):
    updates = []
    local_build._run_logged_command([sys.executable, "-c", "import time; time.sleep(.3)"], cwd=None,
        log_path=tmp_path / "silent.log", on_progress=updates.append)
    assert updates == []
    local_build._run_logged_command([sys.executable, "-c", "import time; print('working', flush=True); time.sleep(.3)"], cwd=None,
        log_path=tmp_path / "output.log", on_progress=updates.append)
    assert updates and updates[0]["activity_kind"] == "process_output"
    assert updates[0]["progress_mode"] == "indeterminate"
    with pytest.raises(local_build.BuildCancelledError):
        local_build._run_logged_command([sys.executable, "-c", "import time; time.sleep(10)"], cwd=None,
            log_path=tmp_path / "cancel.log", cancel_check=lambda: True)


def test_builder_inventory_is_retained_and_reused_after_cleanup(tmp_path, monkeypatch):
    env = tmp_path / "builder"
    commands = []
    def run(argv, **kwargs):
        commands.append(argv)
        if argv[1:3] == ["-m", "venv"]:
            python = local_build._venv_python_path(env)
            python.parent.mkdir(parents=True)
            python.write_text("synthetic interpreter")
    monkeypatch.setattr(local_build, "_run_logged_command", run)
    monkeypatch.setattr(local_build, "_python_version_text", lambda _: "3.12.0")
    monkeypatch.setattr(local_build.subprocess, "run", lambda *args, **kwargs: SimpleNamespace(stdout="rfdetr==1.6.0\ntorch==2.8.0\npip==25.3\n"))
    local_build._ensure_host_python_env(python_executable=sys.executable, env_dir=env, log_path=tmp_path / "log")
    marker = json.loads(local_build._venv_marker_path(env).read_text())
    assert "torch==2.8.0" in marker["resolved_packages"]
    inventory = Path(marker["resolved_requirements"])
    local_build.cleanup_builder_environment(env)
    local_build._ensure_host_python_env(python_executable=sys.executable, env_dir=env, log_path=tmp_path / "log")
    assert any(command[-2:] == ["-r", str(inventory)] for command in commands)
    before = len(commands)
    local_build._ensure_host_python_env(python_executable=sys.executable, env_dir=env, log_path=tmp_path / "log")
    assert len(commands) == before


def test_explicit_terms_are_required_for_download_and_cannot_be_invented_by_retry(tmp_path, monkeypatch):
    manifest = fixture_manifest(tmp_path)
    manifest.acquisition.explicit_consent_required = True
    monkeypatch.setenv("TOPOSYNC_VISION_MODEL_PATH_CUSTOM_DETECTOR_INSTALLABLE", str(manifest.resolve_artifact_path()))
    manager = VisionModelInstallManager(data_dir=tmp_path)
    registry = ModelRegistry([manifest])
    with pytest.raises(ModelRegistryError, match="explicit consent"):
        manager.start_install(model_id=manifest.model_id, model_registry=registry)
    manager._jobs[manifest.model_id] = {"status": "failed", "source_kind": "download"}
    with pytest.raises(ModelRegistryError, match="acknowledged"):
        manager.retry_install(model_id=manifest.model_id, model_registry=registry)


def test_failed_local_output_never_replaces_existing_artifact(tmp_path, monkeypatch):
    manifest = fixture_manifest(tmp_path)
    existing = manifest.resolve_artifact_path().read_bytes()
    built = tmp_path / "staging" / "bad.onnx"
    built.parent.mkdir()
    built.write_bytes(b"broken export")
    monkeypatch.setattr("toposync_ext_vision.registry.installer.run_local_builder", lambda *args, **kwargs: {
        "output_path": str(built), "workspace_dir": str(built.parent),
    })
    manager = VisionModelInstallManager(data_dir=tmp_path)
    manager._jobs[manifest.model_id] = {"job_id": "fixture", "model_id": manifest.model_id}
    asyncio.run(manager._run_local_build(manifest=manifest, job_id="fixture", requested_by={}))
    assert manager.get_job(manifest.model_id)["status"] == "failed"
    assert manifest.resolve_artifact_path().read_bytes() == existing


def test_loaded_session_observation_is_distinct_from_validation_receipt(tmp_path):
    import gc
    from toposync_ext_vision.processing.runtime_backends import build_detector_backend
    from toposync_ext_vision.processing.runtime_backends.onnxruntime_backend import loaded_model_observations
    manifest = fixture_manifest(tmp_path)
    assert model_store.model_validation_receipt(manifest)["state"] == "verified"
    gc.collect()
    def observed():
        return [entry for entry in loaded_model_observations() if entry["artifact_path"] == str(manifest.resolve_artifact_path())]
    assert not observed()
    backend = build_detector_backend(manifest)
    assert observed()[0]["scope"] == "loaded_session"
    assert "CPUExecutionProvider" in observed()[0]["session_providers"]
    del backend
    gc.collect()
    assert not observed()


def test_detection_artifact_set_is_verified_with_effective_data_directory(tmp_path, monkeypatch):
    from toposync_ext_vision.registry.manifests import ModelAuxiliaryArtifact
    manifest = fixture_manifest(tmp_path)
    auxiliary_source = tmp_path / "labels-source.json"
    auxiliary_source.write_text('{"labels": ["person"]}')
    manifest.acquisition.auxiliary_artifacts = [ModelAuxiliaryArtifact(
        path="detector/labels.json", source_url=str(auxiliary_source), sha256=_sha256(auxiliary_source))]
    registry = ModelRegistry([manifest])
    monkeypatch.setenv("TOPOSYNC_VISION_MODEL_PATH_CUSTOM_DETECTOR_INSTALLABLE", str(manifest.resolve_artifact_path()))
    manager = VisionModelInstallManager(data_dir=tmp_path)
    assert manager.validation_info(manifest)["state"] == "missing"
    async def install():
        manager.start_install(model_id=manifest.model_id, model_registry=registry)
        await manager._tasks[manifest.model_id]
    asyncio.run(install())
    assert manager.get_job(manifest.model_id)["status"] == "completed"
    receipt = manager.validation_info(manifest)
    assert receipt["state"] == "verified"
    assert receipt["sha256"] == _sha256(manifest.resolve_artifact_path())
    auxiliary = manifest.resolve_auxiliary_artifacts(tmp_path)[0][0]
    auxiliary.write_bytes(b"corruption")
    assert manager.validation_info(manifest)["state"] == "invalid"
