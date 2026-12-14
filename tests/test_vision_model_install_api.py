from __future__ import annotations

import hashlib
import asyncio
import json
import time
from pathlib import Path

from fastapi.testclient import TestClient
import pytest

from toposync.app import create_app
from toposync_ext_vision.plugin import VisionExtension
from toposync_ext_vision.registry.local_build import BuildCancelledError
import toposync.extensions.manager as ext_manager_mod


def test_existing_artifact_is_verified_without_copy_and_corruption_requires_reinstall(tmp_path, monkeypatch):
    from toposync_ext_vision.registry.installer import VisionModelInstallManager
    from toposync_ext_vision.registry.manifests import ModelRegistry, load_manifest_file

    source = _write_constant_detection_model(tmp_path / "source.onnx")
    target = tmp_path / "target.onnx"
    target.write_bytes(source.read_bytes())
    manifest = load_manifest_file(_write_manifest(tmp_path / "manifest.json", artifact_path=target, sha256=_sha256(source)))
    registry = ModelRegistry([manifest])
    monkeypatch.setenv("TOPOSYNC_VISION_MODEL_PATH_CUSTOM_DETECTOR_INSTALLABLE", str(source))

    async def scenario():
        manager = VisionModelInstallManager(data_dir=tmp_path)
        copy_file = manager._copy_file
        def reject_copy(*args):
            raise AssertionError("Reusing an existing artifact must not copy it")
        monkeypatch.setattr(manager, "_copy_file", reject_copy)
        before = target.stat()
        job = manager.start_install(model_id=manifest.model_id, model_registry=registry)
        assert job["status"] == "queued"
        assert manager.start_install(model_id=manifest.model_id, model_registry=registry)["job_id"] == job["job_id"]
        await manager._tasks[manifest.model_id]
        ready = manager.get_job(manifest.model_id)
        assert ready["status"] == "completed" and ready["phase"] == "already_ready"
        assert ready["bytes_completed"] == source.stat().st_size
        assert (target.stat().st_ino, target.stat().st_mtime_ns) == (before.st_ino, before.st_mtime_ns)
        target.write_bytes(b"corrupt")
        manager.start_install(model_id=manifest.model_id, model_registry=registry)
        await manager._tasks[manifest.model_id]
        failed = manager.get_job(manifest.model_id)
        assert failed["status"] == "failed" and "Checksum mismatch" in failed["error"]
        assert target.read_bytes() == b"corrupt"
        monkeypatch.setattr(manager, "_copy_file", copy_file)
        manager.start_install(model_id=manifest.model_id, model_registry=registry, force=True)
        await manager._tasks[manifest.model_id]
        assert manager.get_job(manifest.model_id)["status"] == "completed"
        assert target.read_bytes() == source.read_bytes()
        assert not list(tmp_path.glob("*.part"))

    asyncio.run(scenario())


def test_existing_artifact_verification_can_be_canceled(tmp_path, monkeypatch):
    import threading
    from toposync_ext_vision.registry.installer import VisionModelInstallManager
    from toposync_ext_vision.registry.manifests import ModelRegistry, load_manifest_file

    target = _write_constant_detection_model(tmp_path / "existing.onnx")
    original = target.read_bytes()
    manifest = load_manifest_file(_write_manifest(tmp_path / "manifest.json", artifact_path=target, sha256=_sha256(target)))
    monkeypatch.setenv("TOPOSYNC_VISION_MODEL_PATH_CUSTOM_DETECTOR_INSTALLABLE", str(target))

    async def scenario():
        manager = VisionModelInstallManager(data_dir=tmp_path)
        entered, release = threading.Event(), threading.Event()
        hash_file = manager._sha256_file
        def held_hash(*args):
            entered.set()
            assert release.wait(2)
            return hash_file(*args)
        monkeypatch.setattr(manager, "_sha256_file", held_hash)
        manager.start_install(model_id=manifest.model_id, model_registry=ModelRegistry([manifest]))
        task = manager._tasks[manifest.model_id]
        try:
            assert await asyncio.to_thread(entered.wait, 2)
            assert manager.get_job(manifest.model_id)["status"] == "verifying"
            manager.cancel_install(model_id=manifest.model_id)
        finally:
            release.set()
        await task
        assert manager.get_job(manifest.model_id)["status"] == "canceled"
        assert target.read_bytes() == original

    asyncio.run(scenario())


class _VisionEntryPoint:
    name = "vision"
    value = "toposync_ext_vision.plugin:VisionExtension"

    def load(self):
        return VisionExtension


def _create_client(tmp_path: Path, monkeypatch: pytest.MonkeyPatch, *, processing: bool = False) -> TestClient:
    monkeypatch.setenv("TOPOSYNC_DATA_DIR", str(tmp_path / "data"))
    monkeypatch.setenv("TOPOSYNC_NO_FRONTEND", "1")
    monkeypatch.setenv("TOPOSYNC_AUTH_MODE", "bypass")
    monkeypatch.setattr(ext_manager_mod, "_iter_entry_points", lambda _group: [_VisionEntryPoint()])
    if processing:
        from toposync.processing_server import create_app as create_processing_app

        monkeypatch.setenv("TOPOSYNC_ROLE", "processing")
        monkeypatch.delenv("TOPOSYNC_PROCESSING_USERNAME", raising=False)
        monkeypatch.delenv("TOPOSYNC_PROCESSING_PASSWORD", raising=False)
        return TestClient(create_processing_app())
    return TestClient(create_app())


def _write_constant_detection_model(path: Path) -> Path:
    import onnx
    from onnx import TensorProto, helper

    input_tensor = helper.make_tensor_value_info("images", TensorProto.FLOAT, [1, 3, 4, 4])
    output_tensor = helper.make_tensor_value_info("boxes", TensorProto.FLOAT, [1, 1, 6])
    constant_boxes = helper.make_tensor(
        "constant_boxes",
        TensorProto.FLOAT,
        [1, 1, 6],
        [0.1, 0.2, 0.4, 0.8, 0.95, 0.0],
    )
    graph = helper.make_graph(
        [helper.make_node("Constant", inputs=[], outputs=["boxes"], value=constant_boxes)],
        "toposync_installable_detector",
        [input_tensor],
        [output_tensor],
    )
    model = helper.make_model(graph, opset_imports=[helper.make_operatorsetid("", 13)])
    model.ir_version = 10
    onnx.save(model, path)
    return path


def _sha256(path: Path) -> str:
    return hashlib.sha256(path.read_bytes()).hexdigest()


def _write_manifest(path: Path, *, artifact_path: Path, sha256: str) -> Path:
    payload = {
        "model_id": "custom.detector.installable",
        "display_name": "Installable Custom Detector",
        "task": "detection",
        "runtime": "onnxruntime",
        "artifact_format": "onnx",
        "artifact_path": str(artifact_path),
        "sha256": sha256,
        "input": {
            "width": 4,
            "height": 4,
            "layout": "nchw",
            "color_order": "rgb",
            "tensor_name": "images",
            "normalization": {"mean": [0.0, 0.0, 0.0], "std": [1.0, 1.0, 1.0]},
        },
        "postprocess": {
            "type": "generic_boxes",
            "output_name": "boxes",
            "box_format": "xyxy01",
        },
        "classes": {"source": "test", "labels": ["person"]},
        "acquisition": {"mode": "auto_download"},
    }
    path.write_text(json.dumps(payload), encoding="utf-8")
    return path


def _write_local_build_manifest(path: Path, *, artifact_path: Path, sha256: str) -> Path:
    payload = {
        "model_id": "custom.detector.localbuild",
        "display_name": "Local Build Custom Detector",
        "task": "detection",
        "runtime": "onnxruntime",
        "artifact_format": "onnx",
        "artifact_path": str(artifact_path),
        "sha256": sha256,
        "input": {
            "width": 4,
            "height": 4,
            "layout": "nchw",
            "color_order": "rgb",
            "tensor_name": "images",
            "normalization": {"mean": [0.0, 0.0, 0.0], "std": [1.0, 1.0, 1.0]},
        },
        "postprocess": {
            "type": "generic_boxes",
            "output_name": "boxes",
            "box_format": "xyxy01",
        },
        "classes": {"source": "test", "labels": ["person"]},
        "acquisition": {
            "mode": "guided_upload",
            "artifact_source": "checkpoint_export_required",
            "checkpoint_url": "https://download.example.com/upstream/model.pth",
            "config_url": "https://github.com/open-mmlab/mmdetection/blob/main/configs/rtmdet/rtmdet_tiny_8xb32-300e_coco.py",
            "builder_backend": "container_local",
            "supported_platforms": ["linux"],
            "explicit_consent_required": True,
        },
    }
    path.write_text(json.dumps(payload), encoding="utf-8")
    return path


@pytest.mark.parametrize("processing", [False, True], ids=["origin", "processing"])
def test_install_processing_server_vision_model_from_configured_source(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    processing: bool,
) -> None:
    source_model = tmp_path / "source" / "custom_detector.onnx"
    source_model.parent.mkdir(parents=True, exist_ok=True)
    _write_constant_detection_model(source_model)
    target_model = tmp_path / "installed" / "custom_detector.onnx"
    manifests_dir = tmp_path / "manifests"
    manifests_dir.mkdir(parents=True, exist_ok=True)
    _write_manifest(
        manifests_dir / "custom_detector_installable.json",
        artifact_path=target_model,
        sha256=_sha256(source_model),
    )

    monkeypatch.setenv("TOPOSYNC_VISION_MANIFESTS_DIR", str(manifests_dir))
    monkeypatch.setenv("TOPOSYNC_VISION_MODEL_PATH_CUSTOM_DETECTOR_INSTALLABLE", str(source_model))

    base = "/api/processing" if processing else "/api/processing-servers/local"
    with _create_client(tmp_path, monkeypatch, processing=processing) as client:
        install_res = client.post(
            f"{base}/vision/models/custom.detector.installable/install",
            json={},
        )
        assert install_res.status_code == 200, install_res.text
        install_body = install_res.json()
        assert install_body["model_id"] == "custom.detector.installable"
        assert install_body["status"] in {"queued", "installing", "downloading", "completed"}

        deadline = time.time() + 5.0
        last_status: dict[str, object] | None = None
        while time.time() < deadline:
            status_res = client.get(f"{base}/status")
            assert status_res.status_code == 200, status_res.text
            status_body = status_res.json()
            if not processing:
                assert status_body["ok"] is True
                status_body = status_body["status"]
            detection_items = status_body["vision"]["task_catalogs"]["detection"]["items"]
            model_item = next(item for item in detection_items if item["model_id"] == "custom.detector.installable")
            last_status = model_item.get("install_job")
            if model_item["artifact_exists"] is True and model_item["availability"] == "available":
                assert model_item["install_supported"] is True
                break
            time.sleep(0.05)
        else:
            raise AssertionError(f"model install did not complete in time; last job={last_status!r}")

        assert target_model.is_file()


def test_upload_processing_server_vision_model_artifact(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    source_model = tmp_path / "source" / "custom_detector_upload.onnx"
    source_model.parent.mkdir(parents=True, exist_ok=True)
    _write_constant_detection_model(source_model)
    target_model = tmp_path / "installed" / "custom_detector_upload.onnx"
    manifests_dir = tmp_path / "manifests"
    manifests_dir.mkdir(parents=True, exist_ok=True)
    payload = {
        "model_id": "custom.detector.upload",
        "display_name": "Upload Custom Detector",
        "task": "detection",
        "runtime": "onnxruntime",
        "artifact_format": "onnx",
        "artifact_path": str(target_model),
        "sha256": _sha256(source_model),
        "input": {
            "width": 4,
            "height": 4,
            "layout": "nchw",
            "color_order": "rgb",
            "tensor_name": "images",
            "normalization": {"mean": [0.0, 0.0, 0.0], "std": [1.0, 1.0, 1.0]},
        },
        "postprocess": {
            "type": "generic_boxes",
            "output_name": "boxes",
            "box_format": "xyxy01",
        },
        "classes": {"source": "test", "labels": ["person"]},
    }
    (manifests_dir / "custom_detector_upload.json").write_text(json.dumps(payload), encoding="utf-8")

    monkeypatch.setenv("TOPOSYNC_VISION_MANIFESTS_DIR", str(manifests_dir))

    with _create_client(tmp_path, monkeypatch) as client:
        with source_model.open("rb") as handle:
            upload_res = client.post(
                "/api/processing-servers/local/vision/models/custom.detector.upload/artifact",
                files={"file": ("custom_detector_upload.onnx", handle, "application/octet-stream")},
            )
        assert upload_res.status_code == 200, upload_res.text
        body = upload_res.json()
        assert body["model_id"] == "custom.detector.upload"
        assert body["artifact_exists"] is True
        assert body["expected_filename"] == "custom_detector_upload.onnx"
        assert body["uploaded_filename"] == "custom_detector_upload.onnx"
        assert body["custom"] is True

        status_res = client.get("/api/processing-servers/local/status")
        assert status_res.status_code == 200, status_res.text
        status_body = status_res.json()
        detection_items = status_body["status"]["vision"]["task_catalogs"]["detection"]["items"]
        model_item = next(item for item in detection_items if item["model_id"] == "custom.detector.upload")
        assert model_item["artifact_exists"] is True
        assert model_item["availability"] == "available"
        assert target_model.is_file()


def test_upload_processing_server_vision_model_artifact_rejects_checkpoint_file(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    target_model = tmp_path / "installed" / "custom_detector_upload.onnx"
    manifests_dir = tmp_path / "manifests"
    manifests_dir.mkdir(parents=True, exist_ok=True)
    payload = {
        "model_id": "custom.detector.upload.checkpoint",
        "display_name": "Upload Custom Detector Checkpoint",
        "task": "detection",
        "runtime": "onnxruntime",
        "artifact_format": "onnx",
        "artifact_path": str(target_model),
        "sha256": "",
        "input": {
            "width": 4,
            "height": 4,
            "layout": "nchw",
            "color_order": "rgb",
            "tensor_name": "images",
            "normalization": {"mean": [0.0, 0.0, 0.0], "std": [1.0, 1.0, 1.0]},
        },
        "postprocess": {
            "type": "generic_boxes",
            "output_name": "boxes",
            "box_format": "xyxy01",
        },
        "classes": {"source": "test", "labels": ["person"]},
    }
    (manifests_dir / "custom_detector_upload_checkpoint.json").write_text(json.dumps(payload), encoding="utf-8")
    checkpoint_path = tmp_path / "source" / "custom_detector_upload.pth"
    checkpoint_path.parent.mkdir(parents=True, exist_ok=True)
    checkpoint_path.write_bytes(b"not-an-onnx")

    monkeypatch.setenv("TOPOSYNC_VISION_MANIFESTS_DIR", str(manifests_dir))

    with _create_client(tmp_path, monkeypatch) as client:
        with checkpoint_path.open("rb") as handle:
            upload_res = client.post(
                "/api/processing-servers/local/vision/models/custom.detector.upload.checkpoint/artifact",
                files={"file": ("custom_detector_upload.pth", handle, "application/octet-stream")},
            )
        assert upload_res.status_code == 400, upload_res.text
        assert "exported .onnx file" in upload_res.text


def test_install_processing_server_vision_model_local_build_requires_acknowledgement(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    source_model = tmp_path / "source" / "custom_detector_localbuild.onnx"
    source_model.parent.mkdir(parents=True, exist_ok=True)
    _write_constant_detection_model(source_model)
    target_model = tmp_path / "installed" / "custom_detector_localbuild.onnx"
    manifests_dir = tmp_path / "manifests"
    manifests_dir.mkdir(parents=True, exist_ok=True)
    _write_local_build_manifest(
        manifests_dir / "custom_detector_localbuild.json",
        artifact_path=target_model,
        sha256=_sha256(source_model),
    )

    monkeypatch.setenv("TOPOSYNC_VISION_MANIFESTS_DIR", str(manifests_dir))
    monkeypatch.setattr(
        "toposync_ext_vision.registry.installer.probe_local_builder",
        lambda manifest, **kwargs: {
            "supported": True,
            "reason": "ok",
            "backend": "container_local",
            "container_runtime": "docker",
        },
    )

    with _create_client(tmp_path, monkeypatch) as client:
        install_res = client.post(
            "/api/processing-servers/local/vision/models/custom.detector.localbuild/install",
            json={"mode": "local_build"},
        )
        assert install_res.status_code == 400, install_res.text
        assert "explicit consent" in install_res.text.lower()


def test_install_processing_server_vision_model_local_build_uses_builder(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    source_model = tmp_path / "source" / "custom_detector_localbuild.onnx"
    source_model.parent.mkdir(parents=True, exist_ok=True)
    _write_constant_detection_model(source_model)
    target_model = tmp_path / "installed" / "custom_detector_localbuild.onnx"
    manifests_dir = tmp_path / "manifests"
    manifests_dir.mkdir(parents=True, exist_ok=True)
    _write_local_build_manifest(
        manifests_dir / "custom_detector_localbuild.json",
        artifact_path=target_model,
        sha256=_sha256(source_model),
    )

    monkeypatch.setenv("TOPOSYNC_VISION_MANIFESTS_DIR", str(manifests_dir))

    monkeypatch.setattr(
        "toposync_ext_vision.registry.installer.probe_local_builder",
        lambda manifest, **kwargs: {
            "supported": True,
            "reason": "ok",
            "backend": "container_local",
            "container_runtime": "docker",
        },
    )

    def _fake_run_local_builder(
        manifest,
        *,
        data_dir,
        job_id,
        requested_by=None,
        on_progress=None,
        cancel_check=None,
    ):  # noqa: ANN001
        workspace_dir = Path(data_dir) / "fake-local-builds" / job_id
        output_path = workspace_dir / "output" / "end2end.onnx"
        output_path.parent.mkdir(parents=True, exist_ok=True)
        _write_constant_detection_model(output_path)
        if on_progress is not None:
            on_progress({"status": "installing", "phase": "exporting_onnx", "progress_pct": 60.0})
        return {
            "workspace_dir": str(workspace_dir),
            "output_path": str(output_path),
        }

    monkeypatch.setattr("toposync_ext_vision.registry.installer.run_local_builder", _fake_run_local_builder)

    with _create_client(tmp_path, monkeypatch) as client:
        install_res = client.post(
            "/api/processing-servers/local/vision/models/custom.detector.localbuild/install",
            json={"mode": "local_build", "acknowledge_upstream_terms": True},
        )
        assert install_res.status_code == 200, install_res.text
        install_body = install_res.json()
        assert install_body["model_id"] == "custom.detector.localbuild"
        assert install_body["source_kind"] == "local_build"
        assert install_body["requested_by"]["username"] == "bypass"

        deadline = time.time() + 5.0
        last_status: dict[str, object] | None = None
        model_item: dict[str, object] | None = None
        while time.time() < deadline:
            status_res = client.get("/api/processing-servers/local/status")
            assert status_res.status_code == 200, status_res.text
            status_body = status_res.json()
            assert status_body["ok"] is True
            detection_items = status_body["status"]["vision"]["task_catalogs"]["detection"]["items"]
            model_item = next(item for item in detection_items if item["model_id"] == "custom.detector.localbuild")
            last_status = model_item.get("install_job")
            if model_item["artifact_exists"] is True and model_item["availability"] == "available":
                assert model_item["local_build_supported"] is True
                break
            time.sleep(0.05)
        else:
            raise AssertionError(f"local build did not complete in time; last job={last_status!r}")

        assert isinstance(model_item, dict)
        install_job = model_item["install_job"]
        assert isinstance(install_job, dict)
        assert install_job["requested_by"]["username"] == "bypass"
        assert "https://download.example.com/upstream/model.pth" in list(install_job["accepted_source_labels"])
        assert install_job["output_sha256"] == _sha256(source_model)
        assert str(install_job["provenance_path"]).endswith(".json")
        assert str(install_job["build_log_path"]).endswith(".log")
        assert str(install_job["export_log_path"]).endswith(".log")
        assert target_model.is_file()


def test_install_processing_server_vision_model_local_build_reuses_active_job(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    source_model = tmp_path / "source" / "custom_detector_localbuild_locked.onnx"
    source_model.parent.mkdir(parents=True, exist_ok=True)
    _write_constant_detection_model(source_model)
    target_model = tmp_path / "installed" / "custom_detector_localbuild_locked.onnx"
    manifests_dir = tmp_path / "manifests"
    manifests_dir.mkdir(parents=True, exist_ok=True)
    _write_local_build_manifest(
        manifests_dir / "custom_detector_localbuild_locked.json",
        artifact_path=target_model,
        sha256=_sha256(source_model),
    )

    monkeypatch.setenv("TOPOSYNC_VISION_MANIFESTS_DIR", str(manifests_dir))
    monkeypatch.setattr(
        "toposync_ext_vision.registry.installer.probe_local_builder",
        lambda manifest, **kwargs: {
            "supported": True,
            "reason": "ok",
            "backend": "container_local",
            "container_runtime": "docker",
        },
    )

    def _fake_run_local_builder(
        manifest,
        *,
        data_dir,
        job_id,
        requested_by=None,
        on_progress=None,
        cancel_check=None,
    ):  # noqa: ANN001
        workspace_dir = Path(data_dir) / "fake-local-builds" / job_id
        output_path = workspace_dir / "output" / "end2end.onnx"
        output_path.parent.mkdir(parents=True, exist_ok=True)
        if on_progress is not None:
            on_progress({"status": "installing", "phase": "preflight", "progress_pct": 10.0})
        time.sleep(0.2)
        _write_constant_detection_model(output_path)
        if on_progress is not None:
            on_progress({"status": "installing", "phase": "exporting_onnx", "progress_pct": 60.0})
        return {
            "workspace_dir": str(workspace_dir),
            "output_path": str(output_path),
        }

    monkeypatch.setattr("toposync_ext_vision.registry.installer.run_local_builder", _fake_run_local_builder)

    with _create_client(tmp_path, monkeypatch) as client:
        first = client.post(
            "/api/processing-servers/local/vision/models/custom.detector.localbuild/install",
            json={"mode": "local_build", "acknowledge_upstream_terms": True},
        )
        assert first.status_code == 200, first.text
        second = client.post(
            "/api/processing-servers/local/vision/models/custom.detector.localbuild/install",
            json={"mode": "local_build", "acknowledge_upstream_terms": True},
        )
        assert second.status_code == 200, second.text
        assert second.json()["job_id"] == first.json()["job_id"]

        deadline = time.time() + 5.0
        while time.time() < deadline:
            status_res = client.get("/api/processing-servers/local/status")
            assert status_res.status_code == 200, status_res.text
            status_body = status_res.json()
            detection_items = status_body["status"]["vision"]["task_catalogs"]["detection"]["items"]
            model_item = next(item for item in detection_items if item["model_id"] == "custom.detector.localbuild")
            if model_item["artifact_exists"] is True and model_item["availability"] == "available":
                break
            time.sleep(0.05)
        else:
            raise AssertionError("reused local build job did not complete in time")


def test_install_processing_server_vision_model_local_build_can_cancel_and_retry(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    source_model = tmp_path / "source" / "custom_detector_localbuild_retry.onnx"
    source_model.parent.mkdir(parents=True, exist_ok=True)
    _write_constant_detection_model(source_model)
    target_model = tmp_path / "installed" / "custom_detector_localbuild.onnx"
    manifests_dir = tmp_path / "manifests"
    manifests_dir.mkdir(parents=True, exist_ok=True)
    _write_local_build_manifest(
        manifests_dir / "custom_detector_localbuild_retry.json",
        artifact_path=target_model,
        sha256=_sha256(source_model),
    )

    monkeypatch.setenv("TOPOSYNC_VISION_MANIFESTS_DIR", str(manifests_dir))
    monkeypatch.setattr(
        "toposync_ext_vision.registry.installer.probe_local_builder",
        lambda manifest, **kwargs: {
            "supported": True,
            "reason": "ok",
            "backend": "container_local",
            "container_runtime": "docker",
        },
    )

    attempts = {"count": 0}

    def _fake_run_local_builder(
        manifest,
        *,
        data_dir,
        job_id,
        requested_by=None,
        on_progress=None,
        cancel_check=None,
    ):  # noqa: ANN001
        attempts["count"] += 1
        workspace_dir = Path(data_dir) / "fake-local-builds" / job_id
        output_path = workspace_dir / "output" / "end2end.onnx"
        output_path.parent.mkdir(parents=True, exist_ok=True)
        if on_progress is not None:
            on_progress({"status": "installing", "phase": "preflight", "progress_pct": 10.0})
        deadline = time.time() + 1.0
        while time.time() < deadline:
            if cancel_check is not None and cancel_check():
                raise BuildCancelledError("canceled by test")
            time.sleep(0.05)
        _write_constant_detection_model(output_path)
        return {
            "workspace_dir": str(workspace_dir),
            "output_path": str(output_path),
        }

    monkeypatch.setattr("toposync_ext_vision.registry.installer.run_local_builder", _fake_run_local_builder)

    with _create_client(tmp_path, monkeypatch) as client:
        install_res = client.post(
            "/api/processing-servers/local/vision/models/custom.detector.localbuild/install",
            json={"mode": "local_build", "acknowledge_upstream_terms": True},
        )
        assert install_res.status_code == 200, install_res.text

        cancel_res = client.post(
            "/api/processing-servers/local/vision/models/custom.detector.localbuild/cancel",
            json={},
        )
        assert cancel_res.status_code == 200, cancel_res.text
        assert cancel_res.json()["status"] == "canceling"

        deadline = time.time() + 5.0
        while time.time() < deadline:
            status_res = client.get("/api/processing-servers/local/status")
            assert status_res.status_code == 200, status_res.text
            detection_items = status_res.json()["status"]["vision"]["task_catalogs"]["detection"]["items"]
            model_item = next(item for item in detection_items if item["model_id"] == "custom.detector.localbuild")
            install_job = model_item.get("install_job") or {}
            if install_job.get("status") == "canceled":
                assert install_job.get("error") == "Canceled by user"
                break
            time.sleep(0.05)
        else:
            raise AssertionError("cancel request did not complete in time")

        retry_res = client.post(
            "/api/processing-servers/local/vision/models/custom.detector.localbuild/retry",
            json={},
        )
        assert retry_res.status_code == 200, retry_res.text
        assert retry_res.json()["status"] in {"queued", "installing"}

        deadline = time.time() + 5.0
        while time.time() < deadline:
            status_res = client.get("/api/processing-servers/local/status")
            assert status_res.status_code == 200, status_res.text
            detection_items = status_res.json()["status"]["vision"]["task_catalogs"]["detection"]["items"]
            model_item = next(item for item in detection_items if item["model_id"] == "custom.detector.localbuild")
            if model_item["artifact_exists"] is True and model_item["availability"] == "available":
                break
            time.sleep(0.05)
        else:
            raise AssertionError("retry install did not complete in time")

        assert attempts["count"] >= 2


def test_local_preparation_status_is_scoped_and_skips_system_report(tmp_path, monkeypatch):
    import toposync.app as app_module

    async def unexpected_report(**kwargs):
        pytest.fail("A single model must not request the full processing diagnostics")

    monkeypatch.setattr(app_module, "collect_processing_server_diagnostics", unexpected_report)
    with _create_client(tmp_path, monkeypatch) as client:
        endpoint = "/api/processing-servers/local/status"
        response = client.get(endpoint, params={"preparation_model": "rfdetr_det_medium"})
        assert response.status_code == 200, response.text
        status = response.json()["status"]
        assert status["id"] == "local"
        item, = status["vision"]["task_catalogs"]["detection"]["items"]
        assert item["model_id"] == "rfdetr_det_medium"
        assert item["explicit_consent_required"]
        assert "artifact_path" not in item
        assert "system" not in status and "cameras" not in status
        missing = client.get(endpoint, params={"preparation_model": "does-not-exist"})
        assert missing.json()["status"]["vision"]["task_catalogs"]["detection"]["items"] == []
