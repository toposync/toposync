from __future__ import annotations

import asyncio
import threading
import weakref
from pathlib import Path

import pytest

from toposync.runtime.notifications import NotificationsRuntime
from toposync.runtime.pipelines.execution import PipelineRuntimeDependencies
from toposync.runtime.pipelines.operators_sinks import NotifyRuntime
from toposync.runtime.pipelines.runtime import Artifact, Lifecycle, Packet
from toposync_ext_vision.pipelines import DetectionObject, ModelRegistry, VisionDetectRuntime
from toposync_ext_vision.registry import ModelManifest


class _Context:
    pipeline_name = "test_pipeline"
    node_id = "detect"

    async def run_blocking(self, func, /, *args, **kwargs):  # noqa: ANN001
        _ = kwargs
        return func(*args)


class _NotifyContext:
    pipeline_name = "test_pipeline"
    node_id = "notify"


def _build_registry() -> ModelRegistry:
    return ModelRegistry(
        [
            ModelManifest(
                model_id="fake.detector",
                display_name="Fake Detector",
                task="detection",
                runtime="fake",
                artifact_format="fake",
                artifact_path="fake://detector",
            )
        ]
    )


@pytest.mark.parametrize("emit_mode", ["annotate", "filter", "events"])
@pytest.mark.parametrize("has_image", [False, True])
def test_detector_close_without_model_respects_output_contract(emit_mode, has_image):
    async def scenario():
        # The configured model is deliberately unavailable: closing a stream
        # must never require preparing a model or decoding an image.
        runtime = VisionDetectRuntime(
            {"model_id": "missing.detector", "emit_mode": emit_mode},
            PipelineRuntimeDependencies(vision_model_registry=ModelRegistry([])),
        )
        runtime._last_inference_by_stream.update({"source:a": 1.0, "source:b": 2.0})
        packet = Packet.create(
            stream_id="source:a", lifecycle=Lifecycle.CLOSE,
            payload={"camera_id": "camera:a", "source_stream_id": "source:a"},
            artifacts={"main": Artifact("main", object(), mime_type="image/raw")} if has_image else {},
        )
        outputs = await runtime.process_packet(packet, _Context())
        assert outputs == ([packet] if emit_mode == "annotate" else [])
        if outputs:
            assert outputs[0] is packet
        assert runtime._backend is None
        assert runtime._last_inference_by_stream == {"source:b": 2.0}

    asyncio.run(scenario())


def test_detector_shutdown_clears_stream_lifecycle_state():
    async def scenario():
        runtime = VisionDetectRuntime(
            {"model_id": "missing.detector", "emit_mode": "filter"},
            PipelineRuntimeDependencies(vision_model_registry=ModelRegistry([])),
        )
        runtime._last_inference_by_stream.update({"source:a": 1.0, "source:b": 2.0})
        runtime._forwarded_filter_streams.update({"source:a", "source:b"})
        close = Packet.create(stream_id="source:a", lifecycle=Lifecycle.CLOSE)
        assert await runtime.process_packet(close, _Context()) == [close]
        assert runtime._forwarded_filter_streams == {"source:b"}
        assert runtime._last_inference_by_stream == {"source:b": 2.0}
        await runtime.shutdown()
        assert not runtime._last_inference_by_stream
        assert not runtime._forwarded_filter_streams
        assert runtime._backend is None

    asyncio.run(scenario())


@pytest.mark.parametrize("emit_mode", ["annotate", "filter", "events"])
def test_detector_pending_inference_cannot_repopulate_after_shutdown(emit_mode):
    async def scenario():
        entered, release = asyncio.Event(), asyncio.Event()

        class PendingContext(_Context):
            async def run_blocking(self, func, /, *args, **kwargs):
                entered.set()
                await release.wait()
                return [DetectionObject(label="person", label_id=0, score=0.9,
                                        bbox01=(0.1, 0.2, 0.3, 0.4), model_id="fake.detector")]

        class Backend:
            backend_id = "fake"

            def detect(self, frame, *, categories=None):
                raise AssertionError("PendingContext supplies the controlled result")

        runtime = VisionDetectRuntime(
            {"model_id": "fake.detector", "emit_mode": emit_mode,
             "inference_interval_seconds": 1},
            PipelineRuntimeDependencies(vision_model_registry=_build_registry(),
                                        detector_backend_factory=lambda manifest: Backend()),
        )
        packet = Packet.create(stream_id="source:a", artifacts={
            "main": Artifact("main", object(), mime_type="image/raw")})
        await runtime.prepare(_Context())
        task = asyncio.create_task(runtime.process_packet(packet, PendingContext()))
        await entered.wait()
        await runtime.shutdown()
        release.set()
        assert await task == []
        assert await runtime.process_packet(packet, _Context()) == []
        assert not runtime._last_inference_by_stream
        assert not runtime._forwarded_filter_streams

    asyncio.run(scenario())


class _ThreadContext(_Context):
    async def run_blocking(self, func, /, *args, **kwargs):
        return await asyncio.to_thread(func, *args)


@pytest.mark.parametrize("cancel", [False, True])
def test_detector_does_not_attach_late_backend_after_shutdown_or_cancelled_prepare(cancel):
    async def scenario():
        loop = asyncio.get_running_loop()
        entered, release = asyncio.Event(), threading.Event()
        backends = []

        class Backend:
            def detect(self, frame, *, categories=None):
                pytest.fail("Stopped detector cannot run")

        def build(manifest):
            loop.call_soon_threadsafe(entered.set)
            assert release.wait(5)
            backend = Backend()
            backends.append(weakref.ref(backend))
            return backend

        runtime = VisionDetectRuntime(
            {"model_id": "fake.detector"},
            PipelineRuntimeDependencies(vision_model_registry=_build_registry(), detector_backend_factory=build),
        )
        context = _ThreadContext()
        task = asyncio.create_task(runtime.prepare(context))
        try:
            await asyncio.wait_for(entered.wait(), 5)
            if cancel:
                task.cancel()
            else:
                await runtime.shutdown()
        finally:
            release.set()
        done, _ = await asyncio.wait({task}, timeout=5)
        assert task in done
        assert backends[0]() is None  # Even before a caller retrieves the cancellation.
        if cancel:
            with pytest.raises(asyncio.CancelledError):
                await task
        else:
            await task
        assert runtime._backend is None
        await runtime.shutdown()
        await runtime.prepare(context)
        assert len(backends) == 1

    asyncio.run(scenario())


@pytest.mark.parametrize("cancel", [False, True])
def test_detector_shutdown_releases_backend_after_worker_returns(cancel):
    async def scenario():
        loop = asyncio.get_running_loop()
        entered, released, release_worker = asyncio.Event(), asyncio.Event(), threading.Event()
        loads = []

        class Backend:
            def detect(self, frame, *, categories=None):
                loop.call_soon_threadsafe(entered.set)
                assert release_worker.wait(5)
                return []

        def build(manifest):
            loads.append(manifest.model_id)
            return Backend()

        runtime = VisionDetectRuntime(
            {"model_id": "fake.detector"},
            PipelineRuntimeDependencies(vision_model_registry=_build_registry(), detector_backend_factory=build),
        )
        context = _ThreadContext()
        await asyncio.gather(runtime.prepare(context), runtime.prepare(context))
        assert loads == ["fake.detector"]
        reference = weakref.ref(runtime._backend, lambda _: loop.call_soon_threadsafe(released.set))
        packet = Packet.create(stream_id="test", artifacts={"main": Artifact("main", object(), mime_type="image/raw")})
        task = asyncio.create_task(runtime.process_packet(packet, context))
        try:
            await asyncio.wait_for(entered.wait(), 5)
            await runtime.shutdown()
            assert runtime._backend is None
            if cancel:
                task.cancel()
                with pytest.raises(asyncio.CancelledError):
                    await task
            assert reference() is not None
        finally:
            release_worker.set()
        if not cancel:
            assert await task == []
        await asyncio.wait_for(released.wait(), 5)
        assert reference() is None

    asyncio.run(scenario())


def test_detector_override_uses_public_signature_and_does_not_retry_errors():
    from toposync_ext_vision.processing.runtime_backends import OnnxRuntimeDetectorBackend

    calls, metrics = [], []

    class Backend(OnnxRuntimeDetectorBackend):
        def __init__(self, manifest):
            pass

        def detect(self, frame, *, categories=None):
            calls.append(categories)
            if len(calls) > 1:
                raise TypeError("inside detector")
            return []

    class Context(_Context):
        def observe_telemetry_numeric(self, metric, value, *, now_s):
            metrics.append(metric)

    async def scenario():
        runtime = VisionDetectRuntime(
            {"model_id": "fake.detector", "categories": ["person"], "emit_mode": "filter"},
            PipelineRuntimeDependencies(vision_model_registry=_build_registry(), detector_backend_factory=Backend),
        )
        packet = Packet.create(stream_id="test", artifacts={"main": Artifact("main", object(), mime_type="image/raw")})
        assert await runtime.process_packet(packet, Context()) == []
        with pytest.raises(TypeError, match="inside detector"):
            await runtime.process_packet(packet, Context())
        assert calls == [{"person"}, {"person"}]
        assert metrics == ["vision.detect.wait_ms"]

    asyncio.run(scenario())


def test_detector_wait_measures_shared_model_and_worker_delay_once_per_call(monkeypatch):
    import logging
    import time
    from types import SimpleNamespace

    from toposync.runtime.pipelines.execution import NodeExecutionContext, NodeRuntimeMetrics
    from toposync.runtime.pipelines.execution_scheduler import ExecutionScheduler
    from toposync.runtime.pipelines.telemetry import PipelineTelemetryStore
    from toposync_ext_vision.processing.tasks import detection

    async def scenario():
        loop = asyncio.get_running_loop()
        scheduler = ExecutionScheduler(thread_pool_max_workers=2)
        store = PipelineTelemetryStore()
        entered, release = asyncio.Event(), threading.Event()
        clock = 1_000_000_000
        monkeypatch.setattr(detection, "time", SimpleNamespace(
            perf_counter_ns=lambda: clock, monotonic=time.monotonic, time=time.time,
        ))
        submit = loop.run_in_executor

        def dispatch(executor, function, *args):
            nonlocal clock
            clock += 3_000_000  # Worker dispatch after acquiring the model slot.
            return submit(executor, function, *args)

        monkeypatch.setattr(loop, "run_in_executor", dispatch)

        class Backend:
            def detect(self, frame, *, categories=None):
                nonlocal clock
                if frame == "first":
                    loop.call_soon_threadsafe(entered.set)
                    assert release.wait(5)
                clock += 40_000_000
                return []

        async def camera(name):
            runtime = VisionDetectRuntime(
                {"model_id": "fake.detector", "emit_mode": "filter", "inference_interval_seconds": 60},
                PipelineRuntimeDependencies(vision_model_registry=_build_registry(),
                                            detector_backend_factory=lambda manifest: Backend()),
            )
            context = NodeExecutionContext(
                node_id="detect", operator_id="vision.detect", execution_mode="thread_pool",
                max_concurrency=1, scheduler=scheduler, pipeline_name=name, inputs={}, outputs={},
                cancel_event=asyncio.Event(), metrics=NodeRuntimeMetrics(), logger=logging.getLogger(__name__),
                telemetry_store=store,
            )
            packet = Packet.create(stream_id=name, artifacts={"main": Artifact("main", name, mime_type="image/raw")})
            await runtime.prepare(context)

            async def process():
                await runtime.process_packet(packet, context)
                await runtime.process_packet(packet, context)  # Skipped by the interval.

            return process

        first_camera, second_camera = await camera("first"), await camera("second")
        first = asyncio.create_task(first_camera())
        try:
            await asyncio.wait_for(entered.wait(), 5)
            loop.call_soon(release.set)  # The second camera yields when it requests the occupied slot.
            await second_camera()
            await first
        finally:
            release.set()
            await scheduler.shutdown()

        for name, expected in (("first", 3), ("second", 43)):
            wait = store.snapshot_numeric_metric(name, "detect", "vision.detect.wait_ms")
            assert wait is not None and (wait["total_count"], wait["total_avg"]) == (1, expected)
            assert store.snapshot_numeric_metric(name, "detect", "vision.detect.preparation_ms") is None
            assert store.snapshot_numeric_metric(name, "detect", "vision.detect.inference_ms") is None

    asyncio.run(scenario())


def test_vision_detect_annotate_mode_writes_contract_payload() -> None:
    async def scenario() -> None:
        class _Backend:
            backend_id = "fake"

            def detect(self, frame, *, categories=None):  # noqa: ANN001
                _ = frame, categories
                return [
                    DetectionObject(
                        label="Person",
                        label_id=0,
                        score=0.93,
                        bbox01=(0.1, 0.2, 0.4, 0.8),
                        model_id="",
                        metadata={"source": "fake"},
                    )
                ]

        deps = PipelineRuntimeDependencies(
            detector_backend_factory=lambda manifest: _Backend(),
            vision_model_registry=_build_registry(),
        )
        runtime = VisionDetectRuntime({"model_id": "fake.detector", "emit_mode": "annotate"}, deps)
        packet = Packet.create(
            stream_id="camera:test",
            payload={"frame_width": 200, "frame_height": 100},
            artifacts={
                "main": Artifact(name="main", data=object(), mime_type="image/raw"),
                "aux": Artifact(name="aux", data=object(), mime_type="image/raw"),
            },
        )

        out_packets = await runtime.process_packet(packet, _Context())
        assert len(out_packets) == 1
        out = out_packets[0]
        assert out.payload.get("vision", {}).get("task") == "detection"
        assert out.payload.get("vision", {}).get("model_id") == "fake.detector"
        assert out.payload.get("vision", {}).get("runtime") == "fake"
        detections = out.payload.get("vision", {}).get("detections")
        assert isinstance(detections, list)
        assert detections[0]["label"] == "person"
        assert detections[0]["score"] == 0.93
        assert detections[0]["bbox01"] == [0.1, 0.2, 0.4, 0.8]
        assert out.payload.get("event_id") is None
        assert out.payload.get("tracking_id") is None

    asyncio.run(scenario())


def test_vision_detect_respects_frame_crop_geometry() -> None:
    async def scenario() -> None:
        class _Backend:
            backend_id = "fake"

            def detect(self, frame, *, categories=None):  # noqa: ANN001
                _ = frame, categories
                return [
                    DetectionObject(
                        label="person",
                        label_id=0,
                        score=0.9,
                        bbox01=(0.2, 0.25, 0.8, 0.75),
                        model_id="fake.detector",
                    )
                ]

        deps = PipelineRuntimeDependencies(
            detector_backend_factory=lambda manifest: _Backend(),
            vision_model_registry=_build_registry(),
        )
        runtime = VisionDetectRuntime({"model_id": "fake.detector", "emit_mode": "annotate"}, deps)
        packet = Packet.create(
            stream_id="camera:test",
            payload={
                "frame_crop": {
                    "bbox01": [0.25, 0.1, 0.75, 0.9],
                    "output_artifact_name": "main",
                }
            },
            artifacts={"main": Artifact(name="main", data=object(), mime_type="image/raw")},
        )

        out_packets = await runtime.process_packet(packet, _Context())
        assert len(out_packets) == 1
        out = out_packets[0]
        detections = out.payload.get("vision", {}).get("detections")
        assert isinstance(detections, list)
        assert detections[0]["bbox01"] == [0.35, 0.30000000000000004, 0.65, 0.7000000000000001]

    asyncio.run(scenario())


def test_vision_detect_events_mode_emits_open_close_per_detection() -> None:
    async def scenario() -> None:
        class _Backend:
            backend_id = "fake"

            def detect(self, frame, *, categories=None):  # noqa: ANN001
                _ = frame, categories
                return [
                    DetectionObject(
                        label="person",
                        label_id=0,
                        score=0.88,
                        bbox01=(0.1, 0.2, 0.3, 0.4),
                        model_id="fake.detector",
                    )
                ]

        deps = PipelineRuntimeDependencies(
            detector_backend_factory=lambda manifest: _Backend(),
            vision_model_registry=_build_registry(),
        )
        runtime = VisionDetectRuntime({"model_id": "fake.detector", "emit_mode": "events"}, deps)
        packet = Packet.create(
            stream_id="camera:test",
            payload={"frame_width": 200, "frame_height": 100},
            artifacts={"main": Artifact(name="main", data=object(), mime_type="image/raw")},
        )

        out_packets = await runtime.process_packet(packet, _Context())
        assert len(out_packets) == 2
        opened, closed = out_packets
        assert opened.lifecycle == Lifecycle.OPEN
        assert closed.lifecycle == Lifecycle.CLOSE
        assert opened.stream_id == closed.stream_id
        assert opened.stream_id.startswith("det:camera:test:")
        assert closed.parent_packet_id == opened.packet_id
        assert opened.payload.get("event_id")
        assert opened.payload.get("event_id") == closed.payload.get("event_id")
        assert opened.payload.get("correlation_id")
        assert opened.payload.get("correlation_id") == closed.payload.get("correlation_id")
        assert opened.payload.get("tracking_id") is None
        assert opened.payload.get("subject", {}).get("category") == "person"
        assert opened.payload.get("subject", {}).get("confidence") == 0.88
        assert opened.payload.get("subject", {}).get("bbox01") == [0.1, 0.2, 0.3, 0.4]
        assert closed.payload.get("subject", {}).get("lifecycle") == "close"

    asyncio.run(scenario())


def test_vision_detect_events_mode_emits_independent_pairs_for_multiple_detections() -> None:
    async def scenario() -> None:
        class _Backend:
            backend_id = "fake"

            def detect(self, frame, *, categories=None):  # noqa: ANN001
                _ = frame, categories
                return [
                    DetectionObject(
                        label="person",
                        label_id=0,
                        score=0.88,
                        bbox01=(0.1, 0.2, 0.3, 0.4),
                        model_id="fake.detector",
                    ),
                    DetectionObject(
                        label="car",
                        label_id=2,
                        score=0.77,
                        bbox01=(0.5, 0.2, 0.8, 0.7),
                        model_id="fake.detector",
                    ),
                ]

        deps = PipelineRuntimeDependencies(
            detector_backend_factory=lambda manifest: _Backend(),
            vision_model_registry=_build_registry(),
        )
        runtime = VisionDetectRuntime({"model_id": "fake.detector", "emit_mode": "events"}, deps)
        packet = Packet.create(
            stream_id="camera:test",
            payload={"frame_width": 200, "frame_height": 100},
            artifacts={"main": Artifact(name="main", data=object(), mime_type="image/raw")},
        )

        out_packets = await runtime.process_packet(packet, _Context())
        assert [p.lifecycle for p in out_packets] == [
            Lifecycle.OPEN,
            Lifecycle.CLOSE,
            Lifecycle.OPEN,
            Lifecycle.CLOSE,
        ]
        first_open, first_close, second_open, second_close = out_packets
        assert first_open.stream_id == first_close.stream_id
        assert second_open.stream_id == second_close.stream_id
        assert first_open.stream_id != second_open.stream_id
        assert first_open.payload.get("event_id") != second_open.payload.get("event_id")
        assert first_open.payload.get("subject", {}).get("category") == "person"
        assert second_open.payload.get("subject", {}).get("category") == "car"

    asyncio.run(scenario())


def test_vision_detect_filter_mode_emits_packet_when_detections_exist() -> None:
    async def scenario() -> None:
        class _Backend:
            backend_id = "fake"

            def detect(self, frame, *, categories=None):  # noqa: ANN001
                _ = frame, categories
                return [
                    DetectionObject(
                        label="person",
                        label_id=0,
                        score=0.88,
                        bbox01=(0.1, 0.2, 0.3, 0.4),
                        model_id="fake.detector",
                    )
                ]

        deps = PipelineRuntimeDependencies(
            detector_backend_factory=lambda manifest: _Backend(),
            vision_model_registry=_build_registry(),
        )
        runtime = VisionDetectRuntime({"model_id": "fake.detector", "emit_mode": "filter"}, deps)
        packet = Packet.create(
            stream_id="camera:test",
            payload={"frame_width": 200, "frame_height": 100},
            artifacts={"main": Artifact(name="main", data=object(), mime_type="image/raw")},
        )

        out_packets = await runtime.process_packet(packet, _Context())
        assert len(out_packets) == 1
        out = out_packets[0]
        assert out.stream_id == "camera:test"
        assert out.lifecycle == Lifecycle.UPDATE
        assert out.payload.get("event_id") is None
        detections = out.payload.get("vision", {}).get("detections")
        assert isinstance(detections, list)
        assert detections[0]["label"] == "person"
        assert detections[0]["score"] == 0.88
        assert detections[0]["bbox01"] == [0.1, 0.2, 0.3, 0.4]

        close = Packet.create(stream_id=packet.stream_id, lifecycle=Lifecycle.CLOSE)
        assert await runtime.process_packet(close, _Context()) == [close]
        assert await runtime.process_packet(close, _Context()) == []
        assert not runtime._forwarded_filter_streams

    asyncio.run(scenario())


def test_vision_detect_filter_mode_drops_packets_without_detections() -> None:
    async def scenario() -> None:
        class _Backend:
            backend_id = "fake"

            def detect(self, frame, *, categories=None):  # noqa: ANN001
                _ = frame, categories
                return []

        deps = PipelineRuntimeDependencies(
            detector_backend_factory=lambda manifest: _Backend(),
            vision_model_registry=_build_registry(),
        )
        runtime = VisionDetectRuntime({"model_id": "fake.detector", "emit_mode": "filter"}, deps)
        packet = Packet.create(
            stream_id="camera:test",
            payload={"frame_width": 200, "frame_height": 100},
            artifacts={"main": Artifact(name="main", data=object(), mime_type="image/raw")},
        )

        out_packets = await runtime.process_packet(packet, _Context())
        assert out_packets == []
        close = Packet.create(stream_id=packet.stream_id, lifecycle=Lifecycle.CLOSE)
        assert await runtime.process_packet(close, _Context()) == []

    asyncio.run(scenario())


def test_vision_detect_events_mode_closes_core_notification(tmp_path: Path) -> None:
    async def scenario() -> None:
        class _Backend:
            backend_id = "fake"

            def detect(self, frame, *, categories=None):  # noqa: ANN001
                _ = frame, categories
                return [
                    DetectionObject(
                        label="person",
                        label_id=0,
                        score=0.91,
                        bbox01=(0.1, 0.2, 0.3, 0.4),
                        model_id="fake.detector",
                    )
                ]

        notifications = NotificationsRuntime(data_dir=tmp_path / "data")
        deps = PipelineRuntimeDependencies(
            detector_backend_factory=lambda manifest: _Backend(),
            notifications_upsert=notifications.upsert,
            vision_model_registry=_build_registry(),
        )
        detect = VisionDetectRuntime({"model_id": "fake.detector", "emit_mode": "events"}, deps)
        notify = NotifyRuntime(
            {
                "notification_type": "pipelines.event",
                "title": "{{subject.category}} detected",
                "update_interval_seconds": 0.0,
            },
            deps,
        )
        packet = Packet.create(
            stream_id="camera:test",
            payload={"frame_width": 200, "frame_height": 100, "camera_id": "camera-main"},
            artifacts={"main": Artifact(name="main", data=object(), mime_type="image/raw")},
        )

        out_packets = await detect.process_packet(packet, _Context())
        for out in out_packets:
            await notify.process_packet(out, _NotifyContext())

        source_close = Packet.create(stream_id=packet.stream_id, lifecycle=Lifecycle.CLOSE)
        for out in await detect.process_packet(source_close, _Context()):
            await notify.process_packet(out, _NotifyContext())

        items, _cursor = await notifications.list(limit=20)
        assert len(items) == 1
        notif = items[0]
        assert notif["title"] == "person detected"
        payload = notif.get("payload")
        assert isinstance(payload, dict)
        assert payload.get("status") == "closed"
        assert payload.get("lifecycle") == "close"
        assert payload.get("event_id") == out_packets[0].payload.get("event_id")

    asyncio.run(scenario())


def test_core_notify_creates_new_record_when_logical_event_reopens(tmp_path: Path) -> None:
    async def scenario() -> None:
        notifications = NotificationsRuntime(data_dir=tmp_path / "data")
        deps = PipelineRuntimeDependencies(notifications_upsert=notifications.upsert)
        notify = NotifyRuntime(
            {
                "notification_type": "pipelines.tracking",
                "title": "{{subject.category}}",
                "update_interval_seconds": 0.0,
            },
            deps,
        )

        for started_ts in (10.0, 30.0):
            common_payload = {
                "camera_id": "camera-main",
                "subject": {
                    "type": "event",
                    "id": "track-reused",
                    "category": "person",
                },
                "tracking_id": "track-reused",
                "event_id": "track-reused",
            }
            await notify.process_packet(
                Packet.create(
                    stream_id="obj:camera-main:track-reused",
                    lifecycle=Lifecycle.OPEN,
                    payload={**common_payload, "frame_ts": started_ts},
                ),
                _NotifyContext(),
            )
            await notify.process_packet(
                Packet.create(
                    stream_id="obj:camera-main:track-reused",
                    lifecycle=Lifecycle.CLOSE,
                    payload={**common_payload, "frame_ts": started_ts + 2.0},
                ),
                _NotifyContext(),
            )

        items, _cursor = await notifications.list(limit=20)
        assert len(items) == 2
        payloads = [item.get("payload") for item in items]
        assert all(isinstance(payload, dict) for payload in payloads)
        assert {payload.get("status") for payload in payloads if isinstance(payload, dict)} == {
            "closed"
        }
        starts = sorted(
            float(payload.get("event", {}).get("started_ts"))
            for payload in payloads
            if isinstance(payload, dict) and isinstance(payload.get("event"), dict)
        )
        assert starts == [10.0, 30.0]

    asyncio.run(scenario())


def test_core_notify_uses_upstream_priority_annotation(tmp_path: Path) -> None:
    async def scenario() -> None:
        notifications = NotificationsRuntime(data_dir=tmp_path / "data")
        deps = PipelineRuntimeDependencies(notifications_upsert=notifications.upsert)
        notify = NotifyRuntime(
            {
                "notification_type": "pipelines.tracking",
                "title": "{{subject.category}}",
                "priority": "low",
                "update_interval_seconds": 0.0,
            },
            deps,
        )

        await notify.process_packet(
            Packet.create(
                stream_id="obj:camera-main:track-priority",
                lifecycle=Lifecycle.OPEN,
                payload={
                    "frame_ts": 10.0,
                    "priority": "high",
                    "subject": {
                        "type": "event",
                        "id": "track-priority",
                        "category": "person",
                    },
                },
            ),
            _NotifyContext(),
        )

        items, _cursor = await notifications.list(limit=20)
        assert len(items) == 1
        assert items[0]["priority"] == "high"
        payload = items[0].get("payload")
        assert isinstance(payload, dict)
        assert payload.get("priority") == "high"

    asyncio.run(scenario())


def test_core_notify_accumulates_stored_images_for_one_tracking_lifecycle(tmp_path: Path) -> None:
    async def scenario() -> None:
        notifications = NotificationsRuntime(data_dir=tmp_path / "data")
        deps = PipelineRuntimeDependencies(notifications_upsert=notifications.upsert)
        notify = NotifyRuntime(
            {
                "notification_type": "pipelines.tracking",
                "title": "{{subject.category}}",
                "update_interval_seconds": 60.0,
            },
            deps,
        )
        common_payload = {
            "camera_id": "camera-main",
            "subject": {
                "type": "event",
                "id": "track-1",
                "category": "person",
            },
            "tracking_id": "track-1",
            "event_id": "track-1",
        }

        await notify.process_packet(
            Packet.create(
                stream_id="obj:camera-main:track-1",
                lifecycle=Lifecycle.OPEN,
                payload={
                    **common_payload,
                    "frame_ts": 10.0,
                    "stored_images": {
                        "main": [
                            {"rel_path": "first.jpg", "stored_ts_ms": 10_000, "confidence": 0.7}
                        ]
                    },
                },
            ),
            _NotifyContext(),
        )
        await notify.process_packet(
            Packet.create(
                stream_id="obj:camera-main:track-1",
                lifecycle=Lifecycle.UPDATE,
                payload={
                    **common_payload,
                    "frame_ts": 11.0,
                    "stored_images": {
                        "main": [
                            {"rel_path": "second.jpg", "stored_ts_ms": 11_000, "confidence": 0.9}
                        ]
                    },
                },
            ),
            _NotifyContext(),
        )
        await notify.process_packet(
            Packet.create(
                stream_id="obj:camera-main:track-1",
                lifecycle=Lifecycle.CLOSE,
                payload={
                    **common_payload,
                    "frame_ts": 12.0,
                    "stationary_event": {"confirmed": True, "reason": "merged_moving_gap"},
                },
            ),
            _NotifyContext(),
        )

        items, _cursor = await notifications.list(limit=20)
        assert len(items) == 1
        payload = items[0].get("payload")
        assert isinstance(payload, dict)
        assert payload.get("status") == "closed"
        stored_images = payload.get("stored_images")
        assert isinstance(stored_images, dict)
        assert [item.get("rel_path") for item in stored_images.get("main", [])] == [
            "first.jpg",
            "second.jpg",
        ]
        data = payload.get("data")
        assert isinstance(data, dict)
        assert data.get("stationary_event") == {"confirmed": True, "reason": "merged_moving_gap"}

    asyncio.run(scenario())


def test_core_notify_accumulates_group_event_trail_from_world_envelope(
    tmp_path: Path,
) -> None:
    async def scenario() -> None:
        notifications = NotificationsRuntime(data_dir=tmp_path / "data")
        q = notifications.broadcaster.subscribe()
        deps = PipelineRuntimeDependencies(notifications_upsert=notifications.upsert)
        notify = NotifyRuntime(
            {
                "notification_type": "pipelines.tracking",
                "title": "group",
                "dedupe_key_template": "{{subject.id}}",
                "update_interval_seconds": 0.0,
            },
            deps,
        )

        def payload_for(lifecycle: Lifecycle, x: float, z: float) -> dict[str, object]:
            lifecycle_value = lifecycle.value
            return {
                "frame_ts": 100.0 + x,
                "camera_id": "camera-main",
                "mapping": {"composition_id": "composition-main"},
                "world": {"x": 99.0, "z": 99.0},
                "world_envelope": {
                    "center": {"x": x, "z": z},
                    "radius_meters": 0.4,
                    "member_count": 2,
                },
                "subject": {
                    "type": "group_event",
                    "id": "grp:camera:test:1",
                    "lifecycle": lifecycle_value,
                    "world_envelope": {
                        "center": {"x": x, "z": z},
                        "radius_meters": 0.4,
                        "member_count": 2,
                    },
                },
            }

        await notify.process_packet(
            Packet.create(
                stream_id="group:camera:test:1",
                lifecycle=Lifecycle.OPEN,
                payload=payload_for(Lifecycle.OPEN, 1.0, 2.0),
            ),
            _NotifyContext(),
        )
        await notify.process_packet(
            Packet.create(
                stream_id="group:camera:test:1",
                lifecycle=Lifecycle.UPDATE,
                payload=payload_for(Lifecycle.UPDATE, 3.0, 4.0),
            ),
            _NotifyContext(),
        )

        items, _cursor = await notifications.list(limit=20)
        assert len(items) == 1
        payload = items[0].get("payload")
        assert isinstance(payload, dict)
        assert payload.get("status") == "open"
        trail = payload.get("trail")
        assert isinstance(trail, list)
        assert [(item.get("x"), item.get("z")) for item in trail] == [(1.0, 2.0), (3.0, 4.0)]
        assert {item.get("composition_id") for item in trail} == {"composition-main"}

        events: list[dict[str, object]] = []
        while True:
            try:
                events.append(q.get_nowait())
            except asyncio.QueueEmpty:
                break
        notifications.broadcaster.unsubscribe(q)
        ops = [str(event.get("op") or "") for event in events]
        assert ops == ["insert", "update"]

    asyncio.run(scenario())


def test_core_notify_normalizes_default_group_presence_description_by_lifecycle(
    tmp_path: Path,
) -> None:
    async def scenario() -> None:
        notifications = NotificationsRuntime(data_dir=tmp_path / "data")
        deps = PipelineRuntimeDependencies(notifications_upsert=notifications.upsert)
        notify = NotifyRuntime(
            {
                "notification_type": "pipelines.tracking",
                "title": "{{camera_name}}: Presence",
                "description": "Presence in progress - {{camera_name}}",
                "dedupe_key_template": "{{subject.id}}",
                "update_interval_seconds": 0.0,
            },
            deps,
        )
        common_payload = {
            "camera_id": "camera-main",
            "camera_name": "Front camera",
            "subject": {
                "type": "group_event",
                "id": "grp:camera-main:1",
            },
        }

        await notify.process_packet(
            Packet.create(
                stream_id="group:camera-main:1",
                lifecycle=Lifecycle.OPEN,
                payload={**common_payload, "frame_ts": 10.0},
            ),
            _NotifyContext(),
        )
        items, _cursor = await notifications.list(limit=20)
        assert len(items) == 1
        assert items[0]["description"] == "Presence in progress - Front camera"

        await notify.process_packet(
            Packet.create(
                stream_id="group:camera-main:1",
                lifecycle=Lifecycle.CLOSE,
                payload={**common_payload, "frame_ts": 12.0},
            ),
            _NotifyContext(),
        )

        items, _cursor = await notifications.list(limit=20)
        assert len(items) == 1
        assert items[0]["description"] == "Presence ended - Front camera"
        payload = items[0].get("payload")
        assert isinstance(payload, dict)
        assert payload.get("status") == "closed"
        assert payload.get("lifecycle") == "close"

    asyncio.run(scenario())


def test_detection_projects_footpoint_and_retains_its_capture_identity():
    import numpy as np
    import pytest
    from toposync.runtime.pipelines.image_geometry import image_geometry
    evidence = {'capture_instance': 'camera', 'generation': 1, 'sequence': 4}
    geometry = image_geometry(801, 451, evidence)
    # Known same-sized mirror cannot be guessed from dimensions.
    geometry['to_source'] = [[-1, 0, 800], [0, 1, 0], [0, 0, 1]]
    packet = Packet.create(stream_id='camera', payload={'capture_evidence': evidence}, artifacts={
        'main': Artifact(name='main', data=np.zeros((451, 801, 3), np.uint8), metadata={'image_geometry': geometry})})
    registry = _build_registry()
    runtime = VisionDetectRuntime({'model_id': 'fake.detector'}, PipelineRuntimeDependencies(vision_model_registry=registry))
    detected = runtime._normalize_detections([DetectionObject(label='person', label_id=0, model_id='fake.detector', score=.95, bbox01=(.1, .2, .3, .8))], packet=packet,
        manifest=registry.resolve_detector_manifest('fake.detector'), selected_artifact_name='main')[0]
    assert detected.bbox01 == pytest.approx((.7, .2, .9, .8))
    assert detected.metadata['source_anchor']['uv'] == pytest.approx([.8, .8])
    assert detected.metadata['source_anchor']['capture_evidence'] == evidence
    assert runtime._serialize_contract_detection(detected)['metadata']['source_anchor'] == detected.metadata['source_anchor']


def test_analysis_observer_excludes_skipped_and_private_frames():
    from toposync.runtime.services import ServiceRegistry

    async def scenario():
        calls = []
        services = ServiceRegistry()
        detailed = []
        services.register("vision.analysis.observer.objects.test", lambda **result: detailed.append(result))
        services.register("vision.analysis.observer.test", lambda **result: calls.append(result))

        class Backend:
            backend_id = "fake"

            def detect(self, frame, **kwargs):
                return []

        runtime = VisionDetectRuntime(
            {"model_id": "fake.detector", "inference_interval_seconds": 60},
            PipelineRuntimeDependencies(services=services, vision_model_registry=_build_registry(),
                                        detector_backend_factory=lambda manifest: Backend()),
        )
        for private in (False, False, True):
            packet = Packet.create(stream_id=str(private), artifacts={
                "main": Artifact("main", object(), private=private, mime_type="image/raw")})
            await runtime.process_packet(packet, _Context())
        assert [call["detection_count"] for call in calls] == [0]
        assert "objects" not in calls[0]
        assert [call["objects"] for call in detailed] == [()]

    asyncio.run(scenario())


def test_detection_refines_one_region_without_changing_source_geometry_or_object_count():
    import numpy as np
    from toposync.runtime.pipelines.image_geometry import image_geometry

    async def scenario():
        calls, inspected, waits = [], [], []
        evidence = {"capture_instance": "camera", "generation": 1, "sequence": 42}
        frame = np.zeros((101, 201, 3), np.uint8)
        geometry = image_geometry(201, 101, evidence)
        frame[10:90, 25:175] = 1
        packet = Packet.create(
            stream_id="camera",
            payload={"capture_evidence": evidence, "frame_ts": 2.0, "image_region": {
                "bbox_px": [25, 10, 175, 90], "artifact_name": "main",
                "image_geometry": geometry, "capture_evidence": evidence, "frame_ts": 2.0,
            }},
            artifacts={"main": Artifact(name="main", data=frame, metadata={"image_geometry": geometry})},
        )

        def person(box, score):
            return DetectionObject("person", 0, score, box, "fake.detector")

        class Context(_Context):
            def observe_telemetry_numeric(self, metric, value, *, now_s):
                if metric == "vision.detect.wait_ms":
                    waits.append(value)
                    raise RuntimeError("telemetry unavailable")

            def inspect(self, event, packet, **kwargs):
                if event == "analyzed":
                    inspected.append([item.score for item in kwargs["detections"]])

            async def run_blocking(self, func, /, *args, concurrency_key=None, **kwargs):
                if func.__name__ != "_build_backend":
                    assert concurrency_key == "vision.detect:fake:fake.detector"
                return func(*args, **kwargs)

        class Backend:
            def detect(self, image, *, categories):
                calls.append(image.shape[:2])
                assert image.min() == 1
                if len(calls) == 1:
                    return [
                        person((.64, .12, .70, .30), .35), person((.76, .12, .82, .30), .31),
                        person((.10, .72, .16, .90), .43), person((.86, .12, .90, .30), .87),
                    ]
                assert categories == {"person"}
                return [
                    person((.40, .20, .50, .50), .71), person((.60, .20, .70, .50), .79),
                    person((.20, .40, .25, .65), .95),
                ]

        dependencies = PipelineRuntimeDependencies(
            detector_backend_factory=lambda manifest: Backend(), vision_model_registry=_build_registry(),
        )
        settings = {"model_id": "fake.detector", "emit_mode": "annotate", "use_image_region": True,
                    "confidence_threshold": .25, "max_objects_per_frame": 3}
        baseline, = await VisionDetectRuntime(settings, dependencies).process_packet(packet, Context())
        assert calls == [(80, 150)]
        assert len(waits) == 1
        calls.clear()
        waits.clear()
        runtime = VisionDetectRuntime({**settings, "refine_below_confidence": .5}, dependencies)
        output, = await runtime.process_packet(packet, Context())
        assert calls == [(80, 150), (48, 90)]
        assert len(waits) == 2
        assert inspected == [[.35, .31, .43, .87]] * 2
        assert output.artifacts["main"].data is frame and output.payload["capture_evidence"] == evidence
        first, second, third = output.payload["vision"]["detections"]
        assert [d["score"] for d in (first, second, third)] == [.87, .79, .71]
        original = baseline.payload["vision"]["detections"][-1]
        assert third["bbox01"] == original["bbox01"]
        assert third["metadata"]["source_shape"] == original["metadata"]["source_shape"]
        assert third["metadata"]["source_anchor"]["capture_evidence"] == evidence
        assert third["metadata"]["initial_score"] == .35
        assert "initial_score" not in first["metadata"]

    asyncio.run(scenario())


@pytest.mark.parametrize("case", [
    "ambiguous_source", "ambiguous_detail", "different_label", "outside",
    "low_confidence", "clipped", "overlap_below_minimum", "already_strong",
])
def test_detection_refinement_rejects_unreliable_matches(case):
    from toposync_ext_vision.processing.tasks.detection_refinement import confirm_scores

    original = DetectionObject("person", 0, .32, (.12, .12, .30, .30), "fake.detector")
    detail = DetectionObject("person", 0, .8, (.2, .2, .5, .5), "fake.detector")
    detections, details = [original], [detail]
    if case == "ambiguous_source":
        detections.append(DetectionObject("person", 0, .85, original.bbox01, "fake.detector"))
    elif case == "ambiguous_detail":
        details.append(DetectionObject("person", 0, .9, detail.bbox01, "fake.detector"))
    elif case == "different_label":
        detail.label = "car"
    elif case == "outside":
        detail.bbox01 = (.6, .6, .8, .8)
    elif case == "low_confidence":
        detail.score = .48
    elif case == "clipped":
        original.bbox01 = (.12, .12, .59, .30)
        detail.bbox01 = (.2, .2, 1., .5)
    elif case == "overlap_below_minimum":
        detail.bbox01 = (.3, .2, .6, .5)
    elif case == "already_strong":
        original.score = .6
    before = [item.score for item in detections]
    result = confirm_scores(detections, details, (0., 0., .6, .6), threshold=.5, iou_threshold=.6)
    assert [item.score for item in result] == before
    assert all(not item.metadata for item in result)


def test_detection_refinement_never_rechecks_rejected_or_out_of_scope_objects():
    import numpy as np

    class Backend:
        calls = 0

        def detect(self, frame, *, categories=None):
            self.calls += 1
            return [
                DetectionObject("car", 1, .35, (.2, .2, .3, .3), "fake.detector"),
                DetectionObject("person", 0, .20, (.1, .1, .2, .2), "fake.detector"),
                DetectionObject("person", 0, .50, (.7, .7, .8, .8), "fake.detector"),
            ]

    backend = Backend()
    runtime = VisionDetectRuntime(
        dict(model_id="fake.detector", categories=["person"], confidence_threshold=.25,
             refine_below_confidence=.50, emit_mode="annotate"),
        PipelineRuntimeDependencies(
            detector_backend_factory=lambda manifest: backend, vision_model_registry=_build_registry(),
        ),
    )
    packet = Packet.create(
        stream_id="camera", artifacts={"main": Artifact("main", np.zeros((50, 50, 3), np.uint8))},
    )
    output, = asyncio.run(runtime.process_packet(packet, _Context()))
    assert backend.calls == 1
    retained, = output.payload["vision"]["detections"]
    assert retained["score"] == .50 and retained["label"] == "person"


@pytest.mark.parametrize("confirm", [False, True])
def test_required_detail_keeps_strong_people_and_lower_scored_vehicles_without_extra_passes(confirm):
    import numpy as np

    calls = []

    class Context(_Context):
        async def run_blocking(self, func, /, *args, concurrency_key=None, **kwargs):
            return func(*args, **kwargs)

    class Backend:
        def detect(self, frame, *, categories=None):
            calls.append(categories)
            if len(calls) == 1:
                return [
                    DetectionObject("person", 0, .57, (.12, .12, .30, .30), "fake.detector"),
                    DetectionObject("person", 0, .78, (.64, .65, .70, .80), "fake.detector"),
                    DetectionObject("person", 0, .38, (.84, .65, .90, .80), "fake.detector"),
                    DetectionObject("car", 1, .48, (.75, .61, .95, .95), "fake.detector"),
                ]
            assert categories == {"person"}
            assert frame.shape[:2] == (60, 60)
            return [DetectionObject("person", 0, .8 if confirm else .16, (.2, .2, .5, .5), "fake.detector")]

    runtime = VisionDetectRuntime(
        dict(model_id="fake.detector", categories=["person", "car"], confidence_threshold=.25,
             refine_below_confidence=.65, require_refinement_for=[" Person ", "person"], emit_mode="annotate"),
        PipelineRuntimeDependencies(detector_backend_factory=lambda manifest: Backend(),
                                    vision_model_registry=_build_registry()),
    )
    packet = Packet.create(stream_id="camera", artifacts={"main": Artifact("main", np.zeros((100, 100, 3), np.uint8))})
    output, = asyncio.run(runtime.process_packet(packet, Context()))
    assert len(calls) == 2
    detections = output.payload["vision"]["detections"]
    expected = [("person", .78), ("car", .48)]
    if confirm:
        expected.insert(0, ("person", .80))
        assert detections[0]["metadata"]["initial_score"] == .57
    assert [(d["label"], d["score"]) for d in detections] == expected
