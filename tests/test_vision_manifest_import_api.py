from __future__ import annotations

import json
from pathlib import Path

from fastapi.testclient import TestClient
import pytest

from toposync.app import create_app
import toposync.extensions.manager as ext_manager_mod


def _create_client(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> TestClient:
    monkeypatch.setenv("TOPOSYNC_DATA_DIR", str(tmp_path / "data"))
    monkeypatch.setenv("TOPOSYNC_NO_FRONTEND", "1")
    monkeypatch.setenv("TOPOSYNC_AUTH_MODE", "bypass")
    monkeypatch.setattr(ext_manager_mod, "_iter_entry_points", lambda _group: [])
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
        "toposync_custom_detector",
        [input_tensor],
        [output_tensor],
    )
    model = helper.make_model(graph, opset_imports=[helper.make_operatorsetid("", 13)])
    model.ir_version = 10
    onnx.save(model, path)
    return path


def _write_constant_classification_model(path: Path) -> Path:
    import onnx
    from onnx import TensorProto, helper

    input_tensor = helper.make_tensor_value_info("pixel_values", TensorProto.FLOAT, [1, 3, 4, 4])
    output_tensor = helper.make_tensor_value_info("logits", TensorProto.FLOAT, [1, 2])
    constant_logits = helper.make_tensor("constant_logits", TensorProto.FLOAT, [1, 2], [0.1, 2.4])
    graph = helper.make_graph(
        [helper.make_node("Constant", inputs=[], outputs=["logits"], value=constant_logits)],
        "toposync_custom_classifier",
        [input_tensor],
        [output_tensor],
    )
    model = helper.make_model(graph, opset_imports=[helper.make_operatorsetid("", 13)])
    model.ir_version = 10
    onnx.save(model, path)
    return path


def _detector_manifest(tmp_path: Path) -> dict:
    model_path = _write_constant_detection_model(tmp_path / "custom_detector.onnx")
    manifest_payload = {
        "model_id": "custom.detector",
        "display_name": "Custom Detector",
        "task": "detection",
        "runtime": "onnxruntime",
        "artifact_format": "onnx",
        "artifact_path": str(model_path),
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
    return manifest_payload


def test_import_custom_vision_manifest_persists_and_appears_in_catalog(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    manifest_payload = _detector_manifest(tmp_path)
    with _create_client(tmp_path, monkeypatch) as client:
        import_res = client.post(
            "/api/processing-servers/local/vision/manifests/import",
            json={
                "manifest_text": json.dumps(manifest_payload),
                "replace_existing": False,
            },
        )
        assert import_res.status_code == 200
        body = import_res.json()
        assert body["model_id"] == "custom.detector"
        assert body["task"] == "detection"
        assert body["artifact_exists"] is True
        assert body["provenance"]["origin"] == "custom_manifest"
        assert body["provenance"]["imported_via"] == "api_processing_server_import"
        assert body["provenance"]["imported_by"]["username"] == "bypass"
        manifest_path = Path(body["manifest_path"])
        assert manifest_path.is_file()
        saved_manifest = json.loads(manifest_path.read_text(encoding="utf-8"))
        assert saved_manifest["provenance"]["origin"] == "custom_manifest"
        assert saved_manifest["provenance"]["imported_by"]["username"] == "bypass"

        status_res = client.get("/api/processing-servers/local/status")
        assert status_res.status_code == 200
        status_body = status_res.json()
        assert status_body["ok"] is True
        detection_catalog = status_body["status"]["vision"]["task_catalogs"]["detection"]["items"]
        custom_item = next(
            item for item in detection_catalog if item["model_id"] == "custom.detector"
        )
        assert custom_item["source_kind"] == "custom"
        assert custom_item["availability"] == "available"
        assert custom_item["artifact_exists"] is True
        assert custom_item["adapter_family"] == "generic_boxes"
        assert custom_item["input"]["rescale_factor"] == pytest.approx(1.0)
        assert custom_item["provenance"]["origin"] == "custom_manifest"


def test_import_custom_classification_manifest_appears_in_classification_catalog(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    model_path = _write_constant_classification_model(tmp_path / "custom_classifier.onnx")
    manifest_payload = {
        "model_id": "custom.classifier",
        "display_name": "Custom Classifier",
        "task": "classification",
        "runtime": "onnxruntime",
        "artifact_format": "onnx",
        "artifact_path": str(model_path),
        "input": {
            "width": 4,
            "height": 4,
            "layout": "nchw",
            "color_order": "rgb",
            "tensor_name": "pixel_values",
            "normalization": {"mean": [0.0, 0.0, 0.0], "std": [1.0, 1.0, 1.0]},
        },
        "postprocess": {
            "adapter_family": "image_classification_logits",
            "output_name": "logits",
        },
        "classes": {"source": "test", "labels": ["normal", "nsfw"]},
    }

    with _create_client(tmp_path, monkeypatch) as client:
        import_res = client.post(
            "/api/processing-servers/local/vision/manifests/import",
            json={"manifest_text": json.dumps(manifest_payload)},
        )
        assert import_res.status_code == 200
        body = import_res.json()
        assert body["task"] == "classification"

        status_res = client.get("/api/processing-servers/local/status")
        assert status_res.status_code == 200
        status_body = status_res.json()
        classification_catalog = status_body["status"]["vision"]["task_catalogs"]["classification"][
            "items"
        ]
        custom_item = next(
            item for item in classification_catalog if item["model_id"] == "custom.classifier"
        )
        assert custom_item["availability"] == "available"
        assert custom_item["adapter_family"] == "image_classification_logits"
        assert custom_item["provenance"]["origin"] == "custom_manifest"


def test_import_future_runtime_manifest_is_cataloged_as_backend_unavailable(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    model_path = tmp_path / "future_detector_edgetpu.tflite"
    model_path.write_bytes(b"future-tflite-placeholder")
    manifest_payload = {
        "model_id": "future.edge.detector",
        "display_name": "Future Edge Detector",
        "task": "detection",
        "runtime": "tflite_edgetpu",
        "artifact_format": "tflite",
        "artifact_path": str(model_path),
        "input": {
            "width": 320,
            "height": 320,
            "dtype": "uint8",
            "layout": "nhwc",
            "color_order": "rgb",
        },
        "postprocess": {
            "type": "ssd_boxes",
            "output_name": "boxes",
            "label_output_name": "classes",
            "box_format": "xyxy01",
        },
        "classes": {"source": "coco80"},
        "hardware_profiles": {"accelerators": ["edge_tpu"]},
        "acquisition": {
            "mode": "guided_upload",
            "artifact_source": "tflite_compiled",
            "builder_backend": "edge_tpu_compiler",
        },
    }

    with _create_client(tmp_path, monkeypatch) as client:
        import_res = client.post(
            "/api/processing-servers/local/vision/manifests/import",
            json={"manifest_text": json.dumps(manifest_payload)},
        )
        assert import_res.status_code == 200, import_res.text
        body = import_res.json()
        assert body["model_id"] == "future.edge.detector"
        assert body["runtime"] == "tflite_edgetpu"
        assert body["artifact_exists"] is True

        status_res = client.get("/api/processing-servers/local/status")
        assert status_res.status_code == 200
        status_body = status_res.json()
        detection_catalog = status_body["status"]["vision"]["task_catalogs"]["detection"]["items"]
        future_item = next(
            item for item in detection_catalog if item["model_id"] == "future.edge.detector"
        )
        assert future_item["runtime"] == "tflite_edgetpu"
        assert future_item["artifact_format"] == "tflite"
        assert future_item["artifact_exists"] is True
        assert future_item["availability"] == "incompatible"
        assert future_item["availability_reason"] == "backend_unavailable"
        assert future_item["accelerator_ids"] == ["edge_tpu"]
        assert future_item["input"]["dtype"] == "uint8"
        assert future_item["acquisition"]["artifact_source"] == "tflite_compiled"
        assert future_item["acquisition"]["builder_backend"] == "edge_tpu_compiler"


def test_import_custom_manifest_replace_reports_provenance_diff(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    model_path = _write_constant_detection_model(tmp_path / "custom_detector_replace.onnx")
    initial_manifest = {
        "model_id": "custom.detector.replaceable",
        "display_name": "Custom Detector Replaceable",
        "task": "detection",
        "runtime": "onnxruntime",
        "artifact_format": "onnx",
        "artifact_path": str(model_path),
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
        "provenance": {
            "origin": "custom_manifest",
            "source_url": "https://example.com/original.onnx",
            "source_ref": "v1",
        },
    }
    replacement_manifest = {
        **initial_manifest,
        "display_name": "Custom Detector Replaceable v2",
        "provenance": {
            "origin": "huggingface_hub",
            "source_url": "https://huggingface.co/example/custom-detector",
            "source_ref": "main",
        },
    }

    with _create_client(tmp_path, monkeypatch) as client:
        first_res = client.post(
            "/api/processing-servers/local/vision/manifests/import",
            json={"manifest_text": json.dumps(initial_manifest)},
        )
        assert first_res.status_code == 200, first_res.text
        assert first_res.json()["replaced"] is False
        assert first_res.json()["provenance_diff"] == {}

        replace_res = client.post(
            "/api/processing-servers/local/vision/manifests/import",
            json={
                "manifest_text": json.dumps(replacement_manifest),
                "replace_existing": True,
            },
        )
        assert replace_res.status_code == 200, replace_res.text
        body = replace_res.json()
        assert body["replaced"] is True
        assert body["provenance"]["origin"] == "huggingface_hub"
        assert body["provenance_diff"]["origin"] == {
            "before": "custom_manifest",
            "after": "huggingface_hub",
        }
        assert body["provenance_diff"]["source_ref"] == {
            "before": "v1",
            "after": "main",
        }
        assert body["provenance_diff"]["source_url"] == {
            "before": "https://example.com/original.onnx",
            "after": "https://huggingface.co/example/custom-detector",
        }


@pytest.mark.parametrize("remote", [False, True], ids=["local", "remote"])
@pytest.mark.parametrize("state", ["active", "disabled", "missing", "incompatible"])
@pytest.mark.parametrize("permitted", [True, False], ids=["write", "forbidden"])
def test_manifest_destination_policy(tmp_path, monkeypatch, remote, state, permitted):
    import sys
    from contextlib import ExitStack
    from importlib.metadata import EntryPoint

    import httpx
    from fastapi import HTTPException

    import toposync.app as origin
    from toposync.processing_server import create_app as create_processor
    from toposync.runtime.config_store import ProcessingServer
    from toposync.runtime.pipelines.distributed.transport import HttpProcessingTransport

    identifier = "com.toposync.vision"
    entry = EntryPoint(
        name="vision",
        value="toposync_ext_vision.plugin:VisionExtension",
        group="toposync.extensions",
    )
    data = tmp_path / ("processor" if remote else "data")
    data.mkdir()
    if state == "disabled":
        settings = {"core": {"extension_management": {"disabled_extension_ids": [identifier]}}}
        (data / "config.json").write_text(json.dumps({"settings": settings}))
    body = {"manifest_text": json.dumps(_detector_manifest(tmp_path))}
    connections = []
    with ExitStack() as stack:
        client = _create_client(tmp_path, monkeypatch)
        if remote:
            stack.enter_context(client)
            monkeypatch.setenv("TOPOSYNC_DATA_DIR", str(data))
            monkeypatch.setenv("TOPOSYNC_ROLE", "processing")
            monkeypatch.setenv("TOPOSYNC_PROCESSING_USERNAME", "test")
            monkeypatch.setenv("TOPOSYNC_PROCESSING_PASSWORD", "test-only")
        if state in ("active", "disabled"):
            monkeypatch.setattr(ext_manager_mod, "_iter_entry_points", lambda group: [entry])
        target = stack.enter_context(TestClient(create_processor()) if remote else client)
        manager = target.app.state.extensions
        assert manager.is_ready(identifier) == (state == "active")
        if remote:
            assert not client.app.state.extensions.is_ready(identifier)
            def no_origin_package(*args):
                pytest.fail("A remote request must not load the local Vision package")
            monkeypatch.setattr(client.app.state.extensions, "check_maintenance_package", no_origin_package)
            assert (
                target.post("/api/processing/vision/manifests/import", json=body).status_code == 401
            )

            async def servers():
                return [
                    ProcessingServer(
                        id="worker",
                        kind="http",
                        url="http://processor.test",
                        username="test",
                        password="test-only",
                    )
                ]

            async def connect(transport):
                assert transport._timeout_s == 20
                transport._client = httpx.AsyncClient(
                    transport=httpx.ASGITransport(app=target.app),
                    auth=(transport._username, transport._password),
                )
                connections.append(transport._client)
                return transport._client

            monkeypatch.setattr(client.app.state.config_store, "list_processing_servers", servers)
            monkeypatch.setattr(HttpProcessingTransport, "_ensure_client", connect)

        if state == "incompatible":
            monkeypatch.setattr(ext_manager_mod, "_current_core_version", lambda: "0.1.0")
        if state == "missing":
            for module in tuple(sys.modules):
                if module.startswith("toposync_ext_vision."):
                    monkeypatch.delitem(sys.modules, module)
            monkeypatch.setitem(sys.modules, "toposync_ext_vision", None)
        if not permitted:

            def deny(request, *, action):
                assert action == "core:processing_servers:write"
                raise HTTPException(403, "denied")

            monkeypatch.setattr(origin, "_require", deny)

        server = "worker" if remote else "local"
        response = client.post(
            f"/api/processing-servers/{server}/vision/manifests/import", json=body
        )
        assert len(connections) == int(remote and permitted)
        assert all(connection.is_closed for connection in connections)
        assert manager.is_ready(identifier) == (state == "active")
        if not permitted or state in ("missing", "incompatible"):
            assert response.status_code == (403 if not permitted else 502 if remote else 500), (
                response.text
            )
            if permitted:
                assert "Vision extension unavailable" in response.text
            assert not list(tmp_path.rglob("*custom.detector*.json"))
        else:
            assert response.status_code == 200, response.text
            result = response.json()
            saved = Path(result["manifest_path"])
            assert saved.is_relative_to(data) and saved.is_file()
            assert result["provenance"]["imported_by"]["username"] == "bypass"
            assert result["provenance"]["imported_via"] == "api_processing_server_import"
            if remote:
                assert not list((tmp_path / "data").rglob(saved.name))


def test_processor_requires_authentication_confirmation_and_active_services(tmp_path, monkeypatch):
    from toposync.processing_server import create_app as create_processor

    monkeypatch.setattr(ext_manager_mod, "_iter_entry_points", lambda group: [])
    monkeypatch.setenv("TOPOSYNC_DATA_DIR", str(tmp_path / "worker"))
    monkeypatch.setenv("TOPOSYNC_ROLE", "processing")
    for name in ("TOPOSYNC_PROCESSING_USERNAME", "TOPOSYNC_PROCESSING_PASSWORD"):
        monkeypatch.delenv(name, raising=False)
    with TestClient(create_processor()) as client:
        cleanup = "/api/processing/vision/models/builder/cleanup"
        probe = "/api/processing/vision/runtime/probe"
        body = {"model_id": "test", "acknowledge_cleanup": True}
        assert client.post(cleanup, json=body).status_code == 403
        assert client.post(probe, json={}).status_code == 403
        monkeypatch.setenv("TOPOSYNC_PROCESSING_USERNAME", "worker")
        monkeypatch.setenv("TOPOSYNC_PROCESSING_PASSWORD", "test-only")
        client.auth = ("worker", "test-only")
        assert client.post(cleanup, json={"model_id": "test"}).status_code == 400
        for operation in ("install", "cancel", "retry"):
            result = client.post(f"/api/processing/vision/models/test/{operation}", json={})
            assert result.status_code == 500
            assert "Vision install service unavailable" in result.text

        calls = []
        def busy(**options):
            calls.append(options)
            raise RuntimeError("busy")

        client.app.state.services.register("vision.model_install.cleanup_builder", busy)
        client.app.state.services.register("vision.runtime.probe", busy)
        assert client.post(cleanup, json=body).status_code == 409
        assert client.post(probe, json={}).status_code == 409
        assert len(calls) == 2
        assert all(call["data_dir"] == tmp_path / "worker" for call in calls)
