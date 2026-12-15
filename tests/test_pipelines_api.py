from __future__ import annotations

import asyncio
from pathlib import Path
import time
from typing import Any

from fastapi import HTTPException
from fastapi.testclient import TestClient
import numpy as np
import pytest

from toposync.app import (
    CLIENT_CLOSED_REQUEST_STATUS,
    _watch_request_disconnect,
    create_app,
    _run_cancelable_async_request_work,
    _run_cancelable_request_work,
)
from toposync.runtime.config_store import Pipeline, ProcessingServer
from toposync.runtime.pipelines.operators_sinks import _encode_image_bytes
from toposync.runtime.pipelines.step_snapshots import build_step_input_snapshot_rel_path
from toposync.runtime.pipelines.templates import build_pipeline_graph_v2
import toposync.extensions.manager as ext_manager_mod
from toposync_ext_cameras.pipelines import register_camera_pipeline_operators
from toposync_ext_vision.pipelines import register_vision_pipeline_operators


def _create_client(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> TestClient:
    monkeypatch.setenv("TOPOSYNC_DATA_DIR", str(tmp_path / "data"))
    monkeypatch.setenv("TOPOSYNC_NO_FRONTEND", "1")
    monkeypatch.setenv("TOPOSYNC_AUTH_MODE", "bypass")
    monkeypatch.setattr(ext_manager_mod, "_iter_entry_points", lambda _group: [])
    return TestClient(create_app())


class _FakeDisconnectRequest:
    def __init__(self) -> None:
        self.disconnected = False

    async def is_disconnected(self) -> bool:
        return bool(self.disconnected)


def _register_preview_test_operators(client: TestClient) -> None:
    registry = client.app.state.pipeline_operator_registry
    if registry.get("camera.source") is None:
        register_camera_pipeline_operators(registry)
    if registry.get("vision.segment_instances") is None:
        register_vision_pipeline_operators(registry)


def _v2_graph(
    graph_uid: str,
    *,
    nodes: list[dict[str, Any]] | None = None,
    edges: list[dict[str, Any]] | None = None,
    limits: dict[str, Any] | None = None,
) -> dict[str, Any]:
    return build_pipeline_graph_v2(
        graph_uid=graph_uid,
        nodes=list(nodes or []),
        edges=list(edges or []),
        limits=limits,
    )


def _png_size(blob: bytes) -> tuple[int, int]:
    assert blob[:8] == b"\x89PNG\r\n\x1a\n"
    width = int.from_bytes(blob[16:20], "big")
    height = int.from_bytes(blob[20:24], "big")
    return width, height


def test_pipeline_preview_frame_replays_upstream_slice_and_skips_filters(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    import toposync_ext_cameras.pipelines.operators as camera_ops

    class _FakeFrameGrabber:
        start_calls = 0
        stop_calls = 0

        def __init__(
            self, rtsp_url: str, *, target_fps: float = 15.0, backend: str = "auto", **_kwargs: Any
        ) -> None:
            self.rtsp_url = rtsp_url
            self.target_fps = float(target_fps)
            self.backend = str(backend)
            self._frame = np.zeros((40, 60, 3), dtype=np.uint8)
            self._frame[:, :30, 1] = 255
            self._frame_ts = 1_710_000_000.0

        def start(self) -> "_FakeFrameGrabber":
            type(self).start_calls += 1
            return self

        def get_latest(self) -> tuple[Any, float]:
            return self._frame, self._frame_ts

        def metrics_snapshot(self) -> dict[str, Any]:
            return {"backend": self.backend}

        def stop(self) -> None:
            type(self).stop_calls += 1

    monkeypatch.setattr(camera_ops, "FrameGrabber", _FakeFrameGrabber)

    with _create_client(tmp_path, monkeypatch) as client:
        _register_preview_test_operators(client)

        payload = {
            "pipeline": {
                "name": "preview_crop_runtime",
                "graph": _v2_graph(
                    "preview_crop_runtime",
                    nodes=[
                        {
                            "id": "source",
                            "operator": "camera.source",
                            "config": {"rtsp_url": "rtsp://preview-crop-runtime", "fps": 5.0},
                        },
                        {
                            "id": "filter",
                            "operator": "core.filter",
                            "config": {"expression": "False"},
                        },
                        {
                            "id": "throttle",
                            "operator": "core.throttle",
                            "config": {"interval_seconds": 60.0},
                        },
                        {
                            "id": "crop",
                            "operator": "camera.image_crop",
                            "config": {
                                "units": "percent",
                                "left": 25.0,
                                "top": 10.0,
                                "right": 75.0,
                                "bottom": 60.0,
                                "min_crop_size_px": 8,
                            },
                        },
                    ],
                    edges=[
                        {
                            "from": {"node": "source", "port": "out"},
                            "to": {"node": "filter", "port": "in"},
                            "traffic": {
                                "modality": "video.frame",
                                "semantic_class": "frame",
                                "continuous": True,
                            },
                        },
                        {
                            "from": {"node": "filter", "port": "out"},
                            "to": {"node": "throttle", "port": "in"},
                            "traffic": {
                                "modality": "video.frame",
                                "semantic_class": "frame",
                                "continuous": True,
                            },
                        },
                        {
                            "from": {"node": "throttle", "port": "out"},
                            "to": {"node": "crop", "port": "in"},
                            "traffic": {
                                "modality": "video.frame",
                                "semantic_class": "frame",
                                "continuous": True,
                            },
                        },
                    ],
                ),
            },
            "timeout_seconds": 5.0,
            "format": "png",
        }

        response = client.post("/api/pipelines/preview/frame", json=payload)

    assert response.status_code == 200
    assert response.headers["content-type"] == "image/png"
    assert response.headers["x-toposync-pipeline-preview-mode"] == "runtime"
    assert _png_size(response.content) == (30, 20)
    assert _FakeFrameGrabber.start_calls >= 1
    assert _FakeFrameGrabber.stop_calls == _FakeFrameGrabber.start_calls


def test_pipeline_preview_frame_falls_back_to_stored_snapshot_for_upstream_segmentation(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    with _create_client(tmp_path, monkeypatch) as client:
        _register_preview_test_operators(client)

        config_store = client.app.state.config_store
        fallback = {
            "pipeline_name": "preview_segmentation_fallback",
            "node_id": "segment",
            "source_id": "camera:adhoc",
        }
        rel_path = build_step_input_snapshot_rel_path(
            pipeline_name=fallback["pipeline_name"],
            node_id=fallback["node_id"],
            source_id=fallback["source_id"],
            filename="input.png",
        )
        fallback_path = config_store.paths.files_dir / rel_path
        frame = np.full((24, 36, 3), 180, dtype=np.uint8)
        blob, _ext, _mime = _encode_image_bytes(frame, fmt="png", jpeg_quality=85)
        fallback_path.parent.mkdir(parents=True, exist_ok=True)
        fallback_path.write_bytes(blob)

        payload = {
            "pipeline": {
                "name": "preview_segmentation_runtime",
                "graph": _v2_graph(
                    "preview_segmentation_runtime",
                    nodes=[
                        {
                            "id": "source",
                            "operator": "camera.source",
                            "config": {
                                "rtsp_url": "rtsp://preview-segmentation-fallback",
                                "fps": 5.0,
                            },
                        },
                        {
                            "id": "segment",
                            "operator": "vision.segment_instances",
                            "config": {},
                        },
                    ],
                    edges=[
                        {
                            "from": {"node": "source", "port": "out"},
                            "to": {"node": "segment", "port": "in"},
                        },
                    ],
                ),
            },
            "fallback_snapshot": fallback,
            "timeout_seconds": 5.0,
            "format": "png",
        }

        response = client.post("/api/pipelines/preview/frame", json=payload)

    assert response.status_code == 200
    assert response.headers["content-type"] == "image/png"
    assert response.headers["x-toposync-pipeline-preview-mode"] == "fallback_snapshot"
    assert response.content == blob


def test_pipeline_preview_frame_returns_guided_message_when_fallback_is_missing(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    with _create_client(tmp_path, monkeypatch) as client:
        _register_preview_test_operators(client)

        payload = {
            "pipeline": {
                "name": "preview_segmentation_missing",
                "graph": _v2_graph(
                    "preview_segmentation_missing",
                    nodes=[
                        {
                            "id": "source",
                            "operator": "camera.source",
                            "config": {
                                "rtsp_url": "rtsp://preview-segmentation-missing",
                                "fps": 5.0,
                            },
                        },
                        {
                            "id": "segment",
                            "operator": "vision.segment_instances",
                            "config": {},
                        },
                    ],
                    edges=[
                        {
                            "from": {"node": "source", "port": "out"},
                            "to": {"node": "segment", "port": "in"},
                        },
                    ],
                ),
            },
            "fallback_snapshot": {
                "pipeline_name": "preview_segmentation_missing",
                "node_id": "segment",
                "source_id": "camera:adhoc",
            },
            "timeout_seconds": 5.0,
            "format": "png",
        }

        response = client.post("/api/pipelines/preview/frame", json=payload)

    assert response.status_code == 409
    assert response.json()["detail"] != "File not found"
    assert "Leave the pipeline running until this point" in str(response.json()["detail"])


def test_disconnect_watcher_yields_between_checks():
    import threading

    class Probe:
        checks = 0

        async def is_disconnected(self):
            self.checks += 1
            return False

    async def scenario():
        request = Probe()
        stop = threading.Event()
        task = asyncio.create_task(_watch_request_disconnect(request, stop))
        await asyncio.sleep(0.12)
        stop.set()
        assert not await task
        assert 1 <= request.checks <= 30

    asyncio.run(scenario())


def test_pipeline_preview_cancelable_async_request_runs_cleanup_on_disconnect() -> None:
    async def scenario() -> None:
        request = _FakeDisconnectRequest()
        started = asyncio.Event()
        cleanup_ran = False

        async def work(check_cancelled):  # noqa: ANN001
            nonlocal cleanup_ran
            started.set()
            try:
                while True:
                    check_cancelled()
                    await asyncio.sleep(0.01)
            finally:
                cleanup_ran = True

        task = asyncio.create_task(_run_cancelable_async_request_work(request, work))
        await asyncio.wait_for(started.wait(), timeout=1.0)
        request.disconnected = True

        with pytest.raises(HTTPException) as exc_info:
            await task
        assert exc_info.value.status_code == CLIENT_CLOSED_REQUEST_STATUS
        assert cleanup_ran is True

    asyncio.run(scenario())


def test_pipeline_preview_limiter_cancels_waiter_before_work_starts(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    async def scenario(limiter) -> None:  # noqa: ANN001
        await limiter.acquire()
        await limiter.acquire()
        request = _FakeDisconnectRequest()
        work_ran = False

        async def work(_check_cancelled):  # noqa: ANN001
            nonlocal work_ran
            work_ran = True
            return {"ok": True}

        task = asyncio.create_task(
            _run_cancelable_async_request_work(request, work, limiter=limiter)
        )
        await asyncio.sleep(0.12)
        assert not work_ran
        request.disconnected = True

        with pytest.raises(HTTPException) as exc_info:
            await task
        assert exc_info.value.status_code == CLIENT_CLOSED_REQUEST_STATUS
        assert not work_ran
        limiter.release()
        limiter.release()

    with _create_client(tmp_path, monkeypatch) as client:
        asyncio.run(scenario(client.app.state.pipeline_preview_frame_limiter))


def test_pipeline_compile_limiter_cancels_waiter_before_work_starts(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    async def scenario(limiter) -> None:  # noqa: ANN001
        await limiter.acquire()
        await limiter.acquire()
        request = _FakeDisconnectRequest()
        work_ran = False

        async def work(_check_cancelled):  # noqa: ANN001
            nonlocal work_ran
            work_ran = True
            return {"ok": True}

        task = asyncio.create_task(
            _run_cancelable_async_request_work(request, work, limiter=limiter)
        )
        await asyncio.sleep(0.12)
        assert not work_ran
        request.disconnected = True

        with pytest.raises(HTTPException) as exc_info:
            await task
        assert exc_info.value.status_code == CLIENT_CLOSED_REQUEST_STATUS
        assert not work_ran
        limiter.release()
        limiter.release()

    with _create_client(tmp_path, monkeypatch) as client:
        asyncio.run(scenario(client.app.state.pipeline_compile_limiter))


def test_processing_server_status_limiter_cancels_waiter_before_work_starts(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    async def scenario(limiter) -> None:  # noqa: ANN001
        for _ in range(4):
            await limiter.acquire()
        request = _FakeDisconnectRequest()
        work_ran = False

        async def work(_check_cancelled):  # noqa: ANN001
            nonlocal work_ran
            work_ran = True
            return {"ok": True}

        task = asyncio.create_task(
            _run_cancelable_async_request_work(request, work, limiter=limiter)
        )
        await asyncio.sleep(0.12)
        assert not work_ran
        request.disconnected = True

        with pytest.raises(HTTPException) as exc_info:
            await task
        assert exc_info.value.status_code == CLIENT_CLOSED_REQUEST_STATUS
        assert not work_ran
        for _ in range(4):
            limiter.release()

    with _create_client(tmp_path, monkeypatch) as client:
        asyncio.run(scenario(client.app.state.processing_server_status_limiter))


def test_pipelines_api_crud(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    with _create_client(tmp_path, monkeypatch) as client:
        res = client.get("/api/pipelines")
        assert res.status_code == 200
        assert res.json() == {"pipelines": []}

        payload = Pipeline(
            name="camera1_tracking",
            graph=_v2_graph("camera1_tracking"),
        ).model_dump()
        res = client.post("/api/pipelines", json=payload)
        assert res.status_code == 201
        assert res.json()["name"] == "camera1_tracking"

        res = client.post("/api/pipelines", json=payload)
        assert res.status_code == 409

        res = client.get("/api/pipelines")
        assert res.status_code == 200
        body = res.json()
        assert len(body["pipelines"]) == 1
        assert body["pipelines"][0]["name"] == "camera1_tracking"

        replacement_payload = Pipeline(
            name="camera1_alerts",
            graph=_v2_graph("camera1_alerts"),
        ).model_dump()
        res = client.put("/api/pipelines/camera1_tracking", json=replacement_payload)
        assert res.status_code == 200
        assert res.json()["name"] == "camera1_alerts"
        assert "type" not in res.json()

        res = client.get("/api/pipelines/camera1_alerts")
        assert res.status_code == 200
        assert res.json()["graph"]["schema_version"] == 2

        res = client.delete("/api/pipelines/camera1_alerts")
        assert res.status_code == 200
        assert res.json()["name"] == "camera1_alerts"

        res = client.get("/api/pipelines")
        assert res.status_code == 200
        assert res.json() == {"pipelines": []}


def test_pipelines_api_emits_lifecycle_events(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    with _create_client(tmp_path, monkeypatch) as client:
        events: list[tuple[str, dict[str, Any], dict[str, Any]]] = []
        bus = client.app.state.bus

        def _record_saved(payload: Any, context: dict[str, Any]) -> None:
            events.append(("saved", dict(payload), dict(context)))

        def _record_deleted(payload: Any, context: dict[str, Any]) -> None:
            events.append(("deleted", dict(payload), dict(context)))

        bus.on("core.pipeline.saved", _record_saved)
        bus.on("core.pipeline.deleted", _record_deleted)

        created = client.post(
            "/api/pipelines",
            json=Pipeline(
                name="manual_publish",
                graph=_v2_graph("manual_publish"),
            ).model_dump(),
        )
        assert created.status_code == 201, created.text

        replaced = client.put(
            "/api/pipelines/manual_publish",
            json=Pipeline(
                name="manual_publish_v2",
                graph=_v2_graph("manual_publish_v2"),
            ).model_dump(),
        )
        assert replaced.status_code == 200, replaced.text

        deleted = client.delete("/api/pipelines/manual_publish_v2")
        assert deleted.status_code == 200, deleted.text

        assert [event[0] for event in events] == ["saved", "saved", "deleted"]
        assert events[0][1]["operation"] == "create"
        assert events[0][1]["pipeline_name"] == "manual_publish"
        assert events[0][2]["source"] == "core.pipelines.api"
        assert events[1][1]["operation"] == "replace"
        assert events[1][1]["pipeline_name"] == "manual_publish_v2"
        assert events[1][1]["previous_name"] == "manual_publish"
        assert events[2][1]["operation"] == "delete"
        assert events[2][1]["pipeline_name"] == "manual_publish_v2"


def test_pipelines_api_duplicate(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    with _create_client(tmp_path, monkeypatch) as client:
        payload = Pipeline(
            name="camera1_tracking",
            graph=_v2_graph("camera1_tracking"),
        ).model_dump()
        res = client.post("/api/pipelines", json=payload)
        assert res.status_code == 201

        res = client.post(
            "/api/pipelines/camera1_tracking/duplicate", json={"new_name": "camera1_tracking_2"}
        )
        assert res.status_code == 201
        assert res.json()["name"] == "camera1_tracking_2"
        assert "type" not in res.json()
        assert res.json()["graph"]["schema_version"] == 2

        res = client.post("/api/pipelines/camera1_tracking/duplicate")
        assert res.status_code == 201
        assert res.json()["name"] == "camera1_tracking_3"

        res = client.get("/api/pipelines")
        assert res.status_code == 200
        names = {item["name"] for item in res.json()["pipelines"]}
        assert names == {"camera1_tracking", "camera1_tracking_2", "camera1_tracking_3"}

        res = client.post(
            "/api/pipelines/camera1_tracking/duplicate", json={"new_name": "camera1_tracking_2"}
        )
        assert res.status_code == 409

        res = client.post(
            "/api/pipelines/unknown_pipeline/duplicate", json={"new_name": "unknown_pipeline_2"}
        )
        assert res.status_code == 404


def test_pipelines_api_duplicate_python_pipeline_adds_pipeline_alias(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    with _create_client(tmp_path, monkeypatch) as client:
        payload = Pipeline(
            name="dsl_pipeline",
            editor_mode="python",
            python_source='dsl_pipeline = core.demo_frame_sequence_source(_id="source") | core.notify(_id="notify")',
            graph=_v2_graph("dsl_pipeline"),
        ).model_dump(mode="json")
        res = client.post("/api/pipelines", json=payload)
        assert res.status_code == 201

        res = client.post(
            "/api/pipelines/dsl_pipeline/duplicate", json={"new_name": "dsl_pipeline_2"}
        )
        assert res.status_code == 201
        duplicated = res.json()
        assert duplicated["name"] == "dsl_pipeline_2"
        assert duplicated["editor_mode"] == "python"
        assert "PIPELINE = dsl_pipeline" in str(duplicated.get("python_source") or "")

        res = client.post("/api/pipelines/compile-python", json={"pipeline": duplicated})
        assert res.status_code == 200
        compiled = res.json()
        assert compiled["graph"]["schema_version"] == 2
        assert {node["id"] for node in compiled["graph"]["nodes"]} == {"source", "notify"}


def test_pipeline_payload_validation(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    with _create_client(tmp_path, monkeypatch) as client:
        invalid_name = {
            "name": "bad-name",
            "graph": _v2_graph("bad_name"),
        }
        res = client.post("/api/pipelines", json=invalid_name)
        assert res.status_code == 422

        missing_graph_schema_version = {
            "name": "camera1_tracking",
            "graph": {"nodes": []},
        }
        res = client.post("/api/pipelines", json=missing_graph_schema_version)
        assert res.status_code == 422


@pytest.mark.parametrize("editor_mode", ["json", "python"])
def test_compile_checks_selected_server_and_closes_transport(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, editor_mode: str
) -> None:
    import httpx
    from toposync.runtime.pipelines.distributed.transport import HttpProcessingTransport

    clients = []
    requests = []
    remote_status = {"vision": {"models_installed": [
        {"model_id": "remote_only", "task": "detection", "artifact_exists": True},
    ]}}
    unavailable = False

    def respond(request):
        requests.append((request.method, str(request.url)))
        assert request.url.path == "/api/processing/status"
        return httpx.Response(503 if unavailable else 200, json=remote_status)

    async def ensure_client(transport):
        if transport._client is None:
            transport._client = httpx.AsyncClient(transport=httpx.MockTransport(respond))
            clients.append(transport._client)
        return transport._client

    monkeypatch.setattr(HttpProcessingTransport, "_ensure_client", ensure_client)
    with _create_client(tmp_path, monkeypatch) as client:
        client.portal.call(client.app.state.pipelines_orchestrator.stop)
        _register_preview_test_operators(client)
        response = client.put("/api/processing-servers/remote", json={
            "id": "remote", "name": "Remote fixture", "kind": "http", "url": "http://remote.invalid",
        })
        assert response.status_code == 200
        pipeline = {
            "name": "remote_diagnostic", "enabled": False, "processing_server_id": "remote",
            "editor_mode": editor_mode,
            "graph": _v2_graph("remote_diagnostic", nodes=[
                {"id": "source", "operator": "core.synthetic_source", "config": {}},
                {"id": "detect", "operator": "vision.detect", "config": {"model_id": "remote_only"}},
            ], edges=[{
                "from": {"node": "source", "port": "out"},
                "to": {"node": "detect", "port": "in"},
            }]),
            "python_source": (
                'PIPELINE = core.synthetic_source(_id="source") '
                '| vision.detect(_id="detect", model_id="remote_only")'
            ),
        }
        endpoint = "/api/pipelines/compile-python" if editor_mode == "python" else "/api/pipelines/compile"
        response = client.post(endpoint, json={"pipeline": pipeline})
        assert response.status_code == 200, response.text
        assert not any(a["code"].startswith("vision_model_") for a in response.json()["alerts"])
        pipeline["processing_server_id"] = "local"
        response = client.post(endpoint, json={"pipeline": pipeline})
        assert response.status_code == 200
        assert any(a["code"] == "vision_model_unresolved" for a in response.json()["alerts"])
        assert len(requests) == 1, "Local compilation must not contact a remote server"
        pipeline["processing_server_id"] = "remote"
        unavailable = True
        response = client.post(endpoint, json={"pipeline": pipeline})
        assert response.status_code == 200
        assert response.json()["alerts"][0]["code"] == "processing_server_unavailable"
        assert response.json()["alerts"][0]["severity"] == "error"
        assert requests == [("GET", "http://remote.invalid/api/processing/status")] * 2
        assert all(item.is_closed for item in clients)
        assert client.get("/api/pipelines").json()["pipelines"] == []
        saved = client.post("/api/pipelines", json=pipeline)
        assert saved.status_code == 201, saved.text
        assert len(requests) == 2, "An offline server must not prevent saving a disabled draft"
        pipeline["enabled"] = True
        rejected = client.put("/api/pipelines/remote_diagnostic", json=pipeline)
        assert rejected.status_code == 400
        assert client.get("/api/pipelines/remote_diagnostic").json()["enabled"] is False
        unavailable = False
        enabled = client.put("/api/pipelines/remote_diagnostic", json=pipeline)
        assert enabled.status_code == 200, enabled.text
        remote_status["vision"]["models_installed"][0]["artifact_exists"] = False
        assert client.put("/api/pipelines/remote_diagnostic", json=pipeline).status_code == 400
        pipeline["enabled"] = False
        assert client.put("/api/pipelines/remote_diagnostic", json=pipeline).status_code == 200
        assert len(requests) == 5, "Disabling must not contact the processing server"
        assert all(item.is_closed for item in clients)


@pytest.mark.parametrize("editor_mode", ["json", "python"])
def test_pipeline_writes_require_models_only_when_enabling(tmp_path, monkeypatch, editor_mode):
    import json

    with _create_client(tmp_path, monkeypatch) as client:
        # Exercise persistence and diagnostics without starting any runtime.
        client.portal.call(client.app.state.pipelines_orchestrator.stop)
        _register_preview_test_operators(client)
        pipeline = {
            "name": "missing_model", "enabled": True, "editor_mode": editor_mode,
            "graph": _v2_graph("missing_model", nodes=[
                {"id": "source", "operator": "core.synthetic_source", "config": {}},
                {"id": "detect", "operator": "vision.detect", "config": {"model_id": "absent"}},
            ], edges=[{
                "from": {"node": "source", "port": "out"},
                "to": {"node": "detect", "port": "in"},
            }]),
            "python_source": (
                'PIPELINE = core.synthetic_source(_id="source") '
                '| vision.detect(_id="detect", model_id="absent")'
            ),
        }
        rejected = client.post("/api/pipelines", json=pipeline)
        assert rejected.status_code == 400, rejected.text
        assert "Pipeline cannot be enabled" in rejected.json()["detail"]
        assert client.get("/api/pipelines").json()["pipelines"] == []

        pipeline["enabled"] = False
        saved = client.post("/api/pipelines", json=pipeline)
        assert saved.status_code == 201, saved.text
        pipeline = saved.json()
        pipeline["enabled"] = True
        rejected = client.put("/api/pipelines/missing_model", json=pipeline)
        assert rejected.status_code == 400
        assert client.get("/api/pipelines/missing_model").json()["enabled"] is False

        # A previously enabled/manual configuration must still be possible to stop.
        path = client.app.state.config_store.paths.config_path
        config = json.loads(path.read_text())
        config["pipelines"][0]["enabled"] = True
        path.write_text(json.dumps(config))
        duplicate = client.post("/api/pipelines/missing_model/duplicate")
        assert duplicate.status_code == 400, duplicate.text
        orchestrator = client.app.state.pipelines_orchestrator
        client.portal.call(orchestrator._reconcile)
        assert "missing_model" in orchestrator.status()["activation_errors"]
        assert orchestrator.status()["pipelines"] == []
        # External edits invalidate the editor snapshot, including when stopping.
        pipeline = client.get("/api/pipelines/missing_model").json()
        pipeline["enabled"] = False
        stopped = client.put("/api/pipelines/missing_model", json=pipeline)
        assert stopped.status_code == 200, stopped.text
        assert stopped.json()["enabled"] is False
        assert len(client.get("/api/pipelines").json()["pipelines"]) == 1


@pytest.mark.parametrize("operator,description_field", [
    ("ai.smart_crop", "target_description"),
    ("ai.condition_filter", "condition_description"),
])
@pytest.mark.parametrize("scenario,code", [
    ("disabled", "ai_profile_unavailable"),
    ("missing", "ai_model_unavailable"),
    ("unavailable", "ai_provider_unavailable"),
    ("listed", "ai_model_inventory_checked"),
])
def test_pipeline_activation_checks_ai_configuration_and_preserves_disabled_drafts(
    tmp_path, monkeypatch, operator, description_field, scenario, code
):
    from toposync_ext_ai.pipelines import register_ai_pipeline_operators

    async def list_models(_self):
        if scenario == "unavailable":
            raise RuntimeError("secret-never-returned")
        return [{"name": "fixture-model"}] if scenario == "listed" else []

    monkeypatch.setattr("toposync_ext_ai.router.OllamaProvider.list_models", list_models)
    with _create_client(tmp_path, monkeypatch) as client:
        client.portal.call(client.app.state.pipelines_orchestrator.stop)
        register_ai_pipeline_operators(client.app.state.pipeline_operator_registry)
        client.portal.call(client.app.state.config_store.patch_extension_settings, "com.toposync.ai", {
            "profiles": [{"id": "selected", "model": "fixture-model", "enabled": scenario != "disabled"}],
        })
        pipeline = {
            "name": "ai_preflight", "enabled": False,
            "graph": _v2_graph("ai_preflight", nodes=[
                {"id": "source", "operator": "core.demo_frame_sequence_source", "config": {}},
                {"id": "fps", "operator": "core.fps_reducer", "config": {"target_fps": 0.5}},
                {"id": "ai", "operator": operator, "config": {
                    "profile_id": "selected", description_field: "Observe the doorway",
                }},
            ], edges=[{
                "from": {"node": "source", "port": "out"},
                "to": {"node": "fps", "port": "in"},
            }, {
                "from": {"node": "fps", "port": "out"},
                "to": {"node": "ai", "port": "in"},
                "traffic": {"modality": "image", "semantic_class": "frame", "continuous": False},
            }]),
        }
        compiled = client.post("/api/pipelines/compile", json={"pipeline": pipeline})
        assert compiled.status_code == 200, compiled.text
        assert any(a["code"] == code for a in compiled.json()["alerts"])
        assert "secret-never-returned" not in compiled.text
        assert client.post("/api/pipelines", json=pipeline).status_code == 201
        pipeline["enabled"] = True
        rejected = client.put("/api/pipelines/ai_preflight", json=pipeline)
        assert rejected.status_code == (200 if scenario == "listed" else 400), rejected.text
        assert "secret-never-returned" not in rejected.text
        assert client.get("/api/pipelines/ai_preflight").json()["enabled"] is (scenario == "listed")
        assert client.app.state.pipelines_orchestrator.status()["pipelines"] == []


def test_pipeline_rejects_edges_from_sink_operators(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    with _create_client(tmp_path, monkeypatch) as client:
        payload = {
            "name": "invalid_notify_chain",
            "graph": _v2_graph(
                "invalid_notify_chain",
                nodes=[
                    {"id": "source", "operator": "core.synthetic_source", "config": {}},
                    {"id": "notify", "operator": "core.notify", "config": {}},
                    {"id": "debug", "operator": "core.debug", "config": {}},
                ],
                edges=[
                    {
                        "from": {"node": "source", "port": "out"},
                        "to": {"node": "notify", "port": "in"},
                    },
                    {
                        "from": {"node": "notify", "port": "out"},
                        "to": {"node": "debug", "port": "in"},
                    },
                ],
            ),
        }

        res = client.post("/api/pipelines", json=payload)
        assert res.status_code == 400
        assert "has no output port 'out'" in str(res.json().get("detail") or "")


def test_pipeline_publish_video_host_mismatch_returns_400(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    with _create_client(tmp_path, monkeypatch) as client:
        client.portal.call(
            client.app.state.config_store.patch_extension_settings, "com.toposync.streaming",
            {
                "transmissions": [
                    {
                        "id": "tx_edge",
                        "name": "Edge transmission",
                        "host_server_id": "edge_gpu",
                        "path": "edge-cam",
                        "outputs": [],
                    }
                ]
            },
        )

        payload = {
            "name": "pipeline_with_publish_video",
            "processing_server_id": "local",
            "graph": _v2_graph(
                "pipeline_with_publish_video",
                nodes=[
                    {
                        "id": "stream_sink",
                        "operator": "stream.publish_video",
                        "config": {"transmission_id": "tx_edge"},
                    }
                ],
            ),
        }
        res = client.post("/api/pipelines", json=payload)
        assert res.status_code == 400
        assert "stream.publish_video host mismatch" in str(res.json().get("detail") or "")


def test_pipelines_telemetry_aggregate_endpoints_filter_by_pipeline_name(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    with _create_client(tmp_path, monkeypatch) as client:
        telemetry_store = getattr(client.app.state, "pipeline_telemetry_store", None)
        assert telemetry_store is not None
        now_s = time.time()

        telemetry_store.observe_numeric("pipe_a", "node", "motion.score", 0.2, now_s=now_s)
        telemetry_store.observe_numeric("pipe_b", "node", "motion.score", 0.9, now_s=now_s)
        telemetry_store.record_image_marker(
            "pipe_a",
            node_id="node",
            rel_path="pipelines/a/frame.png",
            metric_id="store.image",
            ts_s=now_s,
        )
        telemetry_store.record_image_marker(
            "pipe_b",
            node_id="node",
            rel_path="pipelines/b/frame.png",
            metric_id="store.image",
            ts_s=now_s,
        )

        numeric_res = client.get(
            "/api/pipelines/telemetry/all/numeric",
            params=[
                ("metric_id", "motion.score"),
                ("pipeline_name", "pipe_a"),
                ("window_seconds", "3600"),
            ],
        )
        assert numeric_res.status_code == 200
        numeric_body = numeric_res.json()
        assert numeric_body["aggregation"] == "max"
        assert len(numeric_body["series"]) == 1
        assert numeric_body["series"][0]["pipeline_count"] == 1
        assert numeric_body["series"][0]["series_count"] == 1
        assert [point["avg"] for point in numeric_body["series"][0]["points"]] == [0.2]

        markers_res = client.get(
            "/api/pipelines/telemetry/all/image-markers",
            params=[
                ("metric_id", "store.image"),
                ("pipeline_name", "pipe_b"),
                ("window_seconds", "3600"),
            ],
        )
        assert markers_res.status_code == 200
        markers_body = markers_res.json()
        assert markers_body["pipeline_count"] == 1
        assert [item["pipeline_name"] for item in markers_body["markers"]] == ["pipe_b"]
        assert [item["rel_path"] for item in markers_body["markers"]] == ["pipelines/b/frame.png"]


def test_pipeline_telemetry_limiter_cancels_waiter_before_work_starts(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    async def scenario(limiter) -> None:  # noqa: ANN001
        await limiter.acquire()
        request = _FakeDisconnectRequest()
        work_ran = False

        def work(_check_cancelled):  # noqa: ANN001
            nonlocal work_ran
            work_ran = True
            return {"ok": True}

        task = asyncio.create_task(_run_cancelable_request_work(request, work, limiter=limiter))
        await asyncio.sleep(0.12)
        assert not work_ran
        request.disconnected = True

        with pytest.raises(HTTPException) as exc_info:
            await task
        assert exc_info.value.status_code == CLIENT_CLOSED_REQUEST_STATUS
        assert not work_ran
        limiter.release()

    with _create_client(tmp_path, monkeypatch) as client:
        limiter = client.app.state.pipeline_telemetry_read_limiters["aggregate_image_markers"]
        asyncio.run(scenario(limiter))


def test_pipeline_telemetry_limiters_are_independent_by_family(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    async def scenario(blocked_limiter, independent_limiter) -> None:  # noqa: ANN001
        await blocked_limiter.acquire()

        def work(_check_cancelled):  # noqa: ANN001
            return {"detail": True}

        try:
            result = await _run_cancelable_request_work(
                _FakeDisconnectRequest(),
                work,
                limiter=independent_limiter,
            )
        finally:
            blocked_limiter.release()

        assert result == {"detail": True}

    with _create_client(tmp_path, monkeypatch) as client:
        limiters = client.app.state.pipeline_telemetry_read_limiters
        asyncio.run(
            scenario(
                limiters["aggregate_image_markers"],
                limiters["pipeline_numeric"],
            )
        )


def test_pipeline_storage_summary_and_cleanup_api(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    with _create_client(tmp_path, monkeypatch) as client:
        payload = Pipeline(
            name="storage_api",
            enabled=False,
            graph=_v2_graph(
                "storage_api",
                limits={"storage_max_bytes": 80},
                nodes=[
                    {"id": "source", "operator": "core.demo_frame_sequence_source", "config": {}},
                    {
                        "id": "store",
                        "operator": "core.store_images",
                        "config": {"format": "png", "max_files_per_layer": 1},
                    },
                ],
                edges=[
                    {
                        "from": {"node": "source", "port": "out"},
                        "to": {"node": "store", "port": "in"},
                        "traffic": {
                            "modality": "video.frame",
                            "semantic_class": "frame",
                            "continuous": True,
                        },
                    }
                ],
            ),
        ).model_dump(mode="json")
        created = client.post("/api/pipelines", json=payload)
        assert created.status_code == 201

        storage_manager = getattr(client.app.state, "pipeline_storage_manager", None)
        telemetry_store = getattr(client.app.state, "pipeline_telemetry_store", None)
        assert storage_manager is not None
        assert telemetry_store is not None

        first = storage_manager.store_blob(
            pipeline_name="storage_api",
            node_id="store",
            artifact_name="main",
            layer_label="Original",
            filename_hint="first",
            ext=".bin",
            mime_type="application/octet-stream",
            blob=b"a" * 50,
            frame_ts=time.time() - 10,
        )
        second = storage_manager.store_blob(
            pipeline_name="storage_api",
            node_id="store",
            artifact_name="main",
            layer_label="Original",
            filename_hint="second",
            ext=".bin",
            mime_type="application/octet-stream",
            blob=b"b" * 50,
            frame_ts=time.time(),
        )
        telemetry_store.record_image_marker(
            "storage_api",
            node_id="store",
            rel_path=first.rel_path,
            metric_id="store.image",
            ts_s=time.time() - 10,
        )
        telemetry_store.record_image_marker(
            "storage_api",
            node_id="store",
            rel_path=second.rel_path,
            metric_id="store.image",
            ts_s=time.time(),
        )

        summary_res = client.get("/api/pipelines/storage_api/storage")
        assert summary_res.status_code == 200
        summary = summary_res.json()
        assert summary["used_bytes"] == 100
        assert summary["limit_bytes"] == 80
        assert summary["file_count"] == 2
        assert summary["over_limit"] is True
        assert summary["layers"][0]["layer_label"] == "Original"

        cleanup_res = client.post("/api/pipelines/storage_api/storage/cleanup")
        assert cleanup_res.status_code == 200
        cleaned = cleanup_res.json()
        assert cleaned["file_count"] == 1
        assert cleaned["used_bytes"] == 50
        assert cleaned["layers"][0]["file_count"] == 1

        markers = telemetry_store.list_image_markers("storage_api")
        assert [item["rel_path"] for item in markers] == [second.rel_path]

        purge_res = client.post(
            "/api/pipelines/storage_api/storage/cleanup",
            params={"purge": "true"},
        )
        assert purge_res.status_code == 200
        purged = purge_res.json()
        assert purged["file_count"] == 0
        assert purged["used_bytes"] == 0
        assert purged["layers"] == []
        assert not (tmp_path / "files" / second.rel_path).exists()
        assert telemetry_store.list_image_markers("storage_api") == []


def test_processing_servers_api_crud(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    with _create_client(tmp_path, monkeypatch) as client:
        res = client.get("/api/processing-servers")
        assert res.status_code == 200
        body = res.json()
        assert isinstance(body.get("servers"), list)
        assert any(item.get("id") == "local" for item in body["servers"])

        server = ProcessingServer(
            id="remote_gpu",
            name="Garage GPU",
            kind="http",
            url="http://192.168.1.50:49321",
            username="test-user",
            password="secret",
        ).model_dump()
        res = client.put("/api/processing-servers/remote_gpu", json=server)
        assert res.status_code == 200
        assert res.json()["id"] == "remote_gpu"
        assert res.json()["url"] == "http://192.168.1.50:49321"
        assert res.json()["username"] == "test-user"
        assert res.json()["password"] == "secret"

        res = client.get("/api/processing-servers")
        assert res.status_code == 200
        servers = res.json()["servers"]
        assert any(item.get("id") == "remote_gpu" for item in servers)

        res = client.get("/api/processing-servers/local/status")
        assert res.status_code == 200
        status_body = res.json()
        assert status_body["ok"] is True
        assert isinstance(status_body.get("status"), dict)
        assert "system" in status_body["status"]
        assert "vision" in status_body["status"]
        assert "cameras" in status_body["status"]

        res = client.delete("/api/processing-servers/remote_gpu")
        assert res.status_code == 200
        assert res.json()["id"] == "remote_gpu"


@pytest.mark.parametrize("invalid,code", [("private-value", "int_parsing"), (0, "greater_than_equal"), (13, "value_error")])
def test_pipeline_compile_preserves_legacy_detail_and_adds_safe_field_errors(tmp_path, monkeypatch, invalid, code):
    import json
    from pydantic import BaseModel, Field, field_validator

    class Configuration(BaseModel):
        count: int = Field(default=1, ge=1)

        @field_validator("count")
        @classmethod
        def allowed_count(cls, value):
            if value == 13:
                raise ValueError("count is reserved")
            return value

    with _create_client(tmp_path, monkeypatch) as client:
        client.app.state.pipeline_operator_registry.register_operator(
            operator_id="test.configuration", config_model=Configuration, inputs=[], outputs=[])
        pipeline = Pipeline(name="validation", enabled=False, graph=_v2_graph("validation", nodes=[{
            "id": "source", "operator": "test.configuration", "config": {"count": invalid},
        }])).model_dump(mode="json")
        response = client.post("/api/pipelines/compile", json={"pipeline": pipeline})
        assert response.status_code == 400
        result = response.json()
        assert isinstance(result["detail"], str) and "Invalid config for operator" in result["detail"]
        errors = result["validation_errors"]
        assert len(errors) == 1
        assert errors[0]["node_id"] == "source" and errors[0]["operator_id"] == "test.configuration"
        assert errors[0]["loc"] == ["count"] and errors[0]["type"] == code
        assert set(errors[0]) == {"node_id", "operator_id", "loc", "type", "msg"}
        assert "private-value" not in json.dumps(errors)
        textual = client.post("/api/pipelines/compile", content=json.dumps({"pipeline": pipeline}),
                              headers={"content-type": "application/json"})
        assert textual.status_code == 400 and textual.json() == result
        pipeline["graph"]["nodes"][0]["operator"] = "test.missing"
        unknown = client.post("/api/pipelines/compile", json={"pipeline": pipeline})
        assert unknown.status_code == 400
        assert unknown.json() == {"detail": "Unknown operator id: test.missing"}


def test_pipeline_compile_returns_recommendations(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    with _create_client(tmp_path, monkeypatch) as client:
        pipeline = Pipeline(
            name="demo_pipeline",
            graph={
                "schema_version": 2,
                "uid": "graph_demo_pipeline",
                "nodes": [
                    {
                        "uid": "node_source",
                        "id": "source",
                        "operator": "core.demo_frame_sequence_source",
                        "config": {},
                    },
                    {
                        "uid": "node_notify",
                        "id": "notify",
                        "operator": "core.notify",
                        "config": {"input_artifact_name": "main"},
                    },
                ],
                "edges": [
                    {
                        "uid": "edge_source_notify",
                        "from": {"node": "source", "port": "out"},
                        "to": {"node": "notify", "port": "in"},
                        "traffic": {
                            "modality": "video.frame",
                            "semantic_class": "frame",
                            "continuous": True,
                        },
                        "queue": {"max_items": 1, "drop_policy": "latest_only"},
                    },
                ],
            },
        ).model_dump(mode="json")
        res = client.post("/api/pipelines/compile", json={"pipeline": pipeline})
        assert res.status_code == 200
        body = res.json()
        assert isinstance(body.get("alerts"), list)
        assert any(item.get("code") == "notify_missing_store_images" for item in body["alerts"])
        compiled_edge = body["pipeline"]["edges"][0]
        assert compiled_edge["traffic"] == {
            "modality": "video.frame",
            "semantic_class": "frame",
            "continuous": True,
            "loss_tolerance": "lossy_updates_only",
        }
        assert compiled_edge["queue"] == {
            "max_items": 1,
            "max_artifact_bytes": None,
            "max_age_ms": None,
            "drop_policy": "latest_only",
            "key_policy": "none",
            "key_path": "",
        }
        assert compiled_edge["lifecycle"] == {
            "preserve_open": True,
            "preserve_close": True,
            "compact_updates": True,
        }
        assert compiled_edge["debug"] == {
            "sample_headers": True,
            "retain_last": 10,
            "retain_artifact_refs": True,
            "retain_artifact_data": False,
        }

        pipeline["graph"]["nodes"][1]["config"] = {}
        text_only = client.post("/api/pipelines/compile", json={"pipeline": pipeline})
        assert text_only.status_code == 200
        assert not any(
            item.get("code") == "notify_missing_store_images"
            for item in text_only.json().get("alerts", [])
        )


def test_pipeline_telemetry_endpoints_return_numeric_and_markers(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    with _create_client(tmp_path, monkeypatch) as client:
        payload = Pipeline(
            name="telemetry_pipeline",
            graph=_v2_graph("telemetry_pipeline"),
        ).model_dump(mode="json")
        created = client.post("/api/pipelines", json=payload)
        assert created.status_code == 201

        telemetry_store = getattr(client.app.state, "pipeline_telemetry_store", None)
        assert telemetry_store is not None
        now = time.time()
        telemetry_store.observe_numeric(
            "telemetry_pipeline", "gate", "motion.score", 0.021, now_s=now
        )
        telemetry_store.observe_numeric(
            "telemetry_pipeline", "gate", "motion.score", 0.037, now_s=now + 1.0
        )
        telemetry_store.record_image_marker(
            "telemetry_pipeline",
            node_id="store",
            metric_id="store.image",
            rel_path="pipelines/telemetry_pipeline/frame_1.png",
            ts_s=now - 120.0,
        )
        telemetry_store.record_image_marker(
            "telemetry_pipeline",
            node_id="store",
            metric_id="store.image",
            rel_path="pipelines/telemetry_pipeline/frame_2.png",
            ts_s=now - 5.0,
        )

        numeric_res = client.get(
            "/api/pipelines/telemetry_pipeline/telemetry/numeric",
            params={"node_id": "gate", "metric_id": "motion.score", "point_limit": 200},
        )
        assert numeric_res.status_code == 200
        numeric_body = numeric_res.json()
        assert numeric_body["pipeline_name"] == "telemetry_pipeline"
        assert numeric_body["node_id"] == "gate"
        assert numeric_body["metric_id"] == "motion.score"
        assert int(numeric_body["total_count"]) == 2
        assert isinstance(numeric_body.get("histogram_bins"), list)

        markers_res = client.get(
            "/api/pipelines/telemetry_pipeline/telemetry/image-markers",
            params={"metric_id": "store.image", "limit": 10},
        )
        assert markers_res.status_code == 200
        markers_body = markers_res.json()
        assert markers_body["pipeline_name"] == "telemetry_pipeline"
        assert isinstance(markers_body.get("markers"), list)
        assert len(markers_body["markers"]) == 2
        assert markers_body["markers"][0]["rel_path"] == "pipelines/telemetry_pipeline/frame_1.png"

        recent_markers_res = client.get(
            "/api/pipelines/telemetry_pipeline/telemetry/image-markers",
            params={"metric_id": "store.image", "limit": 10, "window_seconds": 30},
        )
        assert recent_markers_res.status_code == 200
        recent_markers_body = recent_markers_res.json()
        assert [item["rel_path"] for item in recent_markers_body["markers"]] == [
            "pipelines/telemetry_pipeline/frame_2.png"
        ]


def test_pipelines_telemetry_overview_endpoints_aggregate_all_pipelines(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    with _create_client(tmp_path, monkeypatch) as client:
        for pipeline_name in ("alpha_pipeline", "beta_pipeline"):
            payload = Pipeline(
                name=pipeline_name,
                graph=_v2_graph(pipeline_name),
            ).model_dump(mode="json")
            created = client.post("/api/pipelines", json=payload)
            assert created.status_code == 201

        telemetry_store = getattr(client.app.state, "pipeline_telemetry_store", None)
        assert telemetry_store is not None
        now = time.time()

        telemetry_store.observe_numeric(
            "alpha_pipeline", "motion_a", "motion.score", 0.22, now_s=now - 120.0
        )
        telemetry_store.observe_numeric(
            "beta_pipeline", "motion_b", "motion.score", 0.81, now_s=now - 120.0
        )
        telemetry_store.observe_numeric(
            "alpha_pipeline", "yolo_a", "vision.confidence", 0.33, now_s=now - 30.0
        )
        telemetry_store.observe_numeric(
            "beta_pipeline", "yolo_b", "vision.confidence", 0.67, now_s=now - 30.0
        )

        telemetry_store.record_image_marker(
            "alpha_pipeline",
            node_id="store_a",
            metric_id="store.image",
            rel_path="pipelines/alpha_pipeline/frame_1.png",
            ts_s=now - 90.0,
        )
        telemetry_store.record_image_marker(
            "beta_pipeline",
            node_id="store_b",
            metric_id="store.image",
            rel_path="pipelines/beta_pipeline/frame_2.png",
            ts_s=now - 15.0,
        )

        numeric_res = client.get(
            "/api/pipelines/telemetry/all/numeric",
            params=[
                ("metric_id", "motion.score"),
                ("metric_id", "vision.confidence"),
                ("point_limit", "200"),
            ],
        )
        assert numeric_res.status_code == 200
        numeric_body = numeric_res.json()
        assert numeric_body["aggregation"] == "max"
        assert [item["metric_id"] for item in numeric_body["series"]] == [
            "motion.score",
            "vision.confidence",
        ]
        motion_series = next(
            item for item in numeric_body["series"] if item["metric_id"] == "motion.score"
        )
        yolo_series = next(
            item for item in numeric_body["series"] if item["metric_id"] == "vision.confidence"
        )
        assert motion_series["pipeline_count"] == 2
        assert motion_series["series_count"] == 2
        assert motion_series["points"][-1]["avg"] == pytest.approx(0.81)
        assert yolo_series["points"][-1]["avg"] == pytest.approx(0.67)

        markers_res = client.get("/api/pipelines/telemetry/all/image-markers", params={"limit": 20})
        assert markers_res.status_code == 200
        markers_body = markers_res.json()
        assert markers_body["aggregation"] == "max"
        assert markers_body["pipeline_count"] == 2
        assert [item["pipeline_name"] for item in markers_body["markers"]] == [
            "alpha_pipeline",
            "beta_pipeline",
        ]
        assert [item["rel_path"] for item in markers_body["markers"]] == [
            "pipelines/alpha_pipeline/frame_1.png",
            "pipelines/beta_pipeline/frame_2.png",
        ]


def test_pipeline_display_names_persist_and_remain_unique(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    with _create_client(tmp_path, monkeypatch) as client:
        payload = Pipeline(name="natural_name", display_name="Ensaio pose vídeo local", enabled=False,
                           graph=_v2_graph("natural_name")).model_dump()
        assert client.post("/api/pipelines", json=payload).status_code == 201
        duplicate = client.post("/api/pipelines/natural_name/duplicate", json={
            "new_name": "natural_copy", "display_name": "Cópia do ensaio"})
        assert duplicate.status_code == 201
        assert duplicate.json()["display_name"] == "Cópia do ensaio"
        assert duplicate.json()["name"] == "natural_copy"
        assert duplicate.json()["enabled"] is False
        collision = {**payload, "name": "different_identifier"}
        assert client.post("/api/pipelines", json=collision).status_code == 409
        assert client.put("/api/pipelines/natural_copy", json={**duplicate.json(),
                          "display_name": payload["display_name"]}).status_code == 409
        for label in ["x" * 161, "bad\nname", "\nname"]:
            assert client.post("/api/pipelines", json={**collision, "display_name": label}).status_code == 422
            assert client.post("/api/pipelines/natural_name/duplicate", json={
                "new_name": "invalid_copy", "display_name": label}).status_code in (400, 422)
        assert client.post("/api/pipelines", json={**payload, "name": "Nome inválido"}).status_code == 422
        legacy_collision = {**collision, "display_name": "legacy_name"}
        assert client.post("/api/pipelines", json=legacy_collision).status_code == 201
        assert client.post("/api/pipelines", json={**payload, "name": "legacy_name", "display_name": ""}).status_code == 409
    with _create_client(tmp_path, monkeypatch) as client:
        saved = client.get("/api/pipelines/natural_name").json()
        assert saved["display_name"] == "Ensaio pose vídeo local"
        assert saved["enabled"] is False
        for name in ("natural_name", "natural_copy", "different_identifier"):
            assert client.delete(f"/api/pipelines/{name}").status_code == 200
