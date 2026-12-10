from __future__ import annotations

import asyncio
import time
from dataclasses import dataclass
from typing import Any

import pytest

from toposync.runtime.pipelines.execution import PipelineRuntimeDependencies
from toposync_ext_cameras.capture_service import (
    CameraCaptureRequest,
    CameraCaptureService,
    CameraCaptureTransientError,
)


@dataclass(frozen=True, slots=True)
class _Resolved:
    rtsp_url: str = "rtsp://camera.local/main"
    fps: float = 5.0
    camera_id: str = "front"
    camera_name: str = "Front"
    source_id: str = "main"
    source_name: str = "Main"
    view_id: str = "front-view"
    role: str = "main"
    clock_domain: str = "device:front"
    transport: str = "rtsp"
    used_ingest: bool = False
    ingest_mode: str = "direct"
    centralizer_server_id: str = ""
    ingest_path: str = ""
    ingest_warnings: tuple[str, ...] = ()
    ingest_blocking_errors: tuple[str, ...] = ()


@dataclass(frozen=True, slots=True)
class _Metrics:
    backend: str = "opencv"
    target_fps: float = 5.0
    opened: bool = True
    frames_captured: int = 1
    decode_failures: int = 0
    restarts: int = 0
    last_frame_ts: float = 100.0
    fps: float = 5.0
    last_error: str | None = None


class _Frame:
    shape = (24, 32, 3)


class _Grabber:
    def __init__(self, *, frame_ts: float | None = None, opened: bool = True) -> None:
        self.frame: Any | None = _Frame()
        self.frame_ts = time.time() if frame_ts is None else frame_ts
        self.opened = opened

    def get_latest(self) -> tuple[Any | None, float]:
        return self.frame, self.frame_ts

    def metrics_snapshot(self) -> _Metrics:
        return _Metrics(last_frame_ts=self.frame_ts, opened=self.opened)


class _Hub:
    def __init__(self, *, grabber: _Grabber | None = None) -> None:
        self.acquire_calls: list[dict[str, Any]] = []
        self.release_calls: list[str] = []
        self.fail_next = False
        self.grabber = grabber or _Grabber()

    async def acquire(self, **kwargs: Any) -> _Grabber:
        self.acquire_calls.append(dict(kwargs))
        if self.fail_next:
            self.fail_next = False
            raise RuntimeError("open failed")
        return self.grabber

    async def release(self, *, key: str, grabber: Any) -> None:
        assert grabber is self.grabber
        self.release_calls.append(key)


class _Record:
    def __init__(self, payload: dict[str, Any]) -> None:
        self._payload = payload

    def as_dict(self) -> dict[str, Any]:
        return dict(self._payload)


class _HealthStore:
    def __init__(self) -> None:
        self.frames: list[dict[str, Any]] = []
        self.ticks: list[dict[str, Any]] = []
        self.shutdowns: list[str] = []

    def record_frame(self, **kwargs: Any) -> _Record:
        self.frames.append(dict(kwargs))
        return _Record({"status": "healthy", "source_id": kwargs["source_id"], **kwargs})

    def record_tick(self, **kwargs: Any) -> _Record:
        self.ticks.append(dict(kwargs))
        return _Record({"status": kwargs.get("status"), "source_id": kwargs["source_id"], **kwargs})

    def mark_shutdown(self, *, source_id: str) -> None:
        self.shutdowns.append(source_id)


def _service(*, hub: _Hub | None = None, health: _HealthStore | None = None) -> CameraCaptureService:
    async def _resolve(config: Any, _dependencies: PipelineRuntimeDependencies) -> _Resolved:
        return _Resolved(
            camera_id=str(getattr(config, "camera_id", "") or "front"),
            source_id=str(getattr(config, "source_id", "") or "main"),
        )

    return CameraCaptureService(
        config_factory=lambda request: request,
        resolve_source=_resolve,
        hub=hub or _Hub(),
        hub_key_builder=lambda *, camera_id, source_id, rtsp_url, backend: f"{camera_id}:{source_id}:{backend}",
        health_store=health or _HealthStore(),
        source_health_id_factory=lambda **kwargs: f"{kwargs['pipeline_name']}:{kwargs['node_id']}:{kwargs['camera_id']}:{kwargs['camera_source_id']}",
        exception_detail=lambda exc: str(exc),
        start_failure_backoff_s=0.0,
    )


def test_capture_identity_is_atomic_and_distinguishes_decoder_instances(monkeypatch) -> None:
    from toposync_ext_cameras.processing.frame_grabber import _LatestFrameBuffer

    monkeypatch.setattr(time, "time", lambda: 100.5)

    first, second = _LatestFrameBuffer(), _LatestFrameBuffer()
    first.set(_Frame(), 100.0, source_received_at=99.9, source_received_monotonic=12.0)
    second.set(_Frame(), 100.0, source_received_at=99.9, source_received_monotonic=12.0)
    sample = first.get_sample()
    assert sample.evidence()["capture_instance"] != second.get_sample().evidence()["capture_instance"]
    first.clear()
    first.set(_Frame(), 101.0, source_received_at=100.9, source_received_monotonic=13.0)
    assert first.get_sample().capture_instance == sample.capture_instance
    assert first.get_sample().generation != sample.generation

    async def run():
        grabber = _Grabber(frame_ts=100.0)
        grabber.get_latest_sample = lambda: sample
        grabber.get_latest = lambda: pytest.fail("Atomic frames must not be read separately")
        service = _service(hub=_Hub(grabber=grabber))
        lease = await service.open(CameraCaptureRequest(owner_id="test", camera_id="front", source_id="main"), PipelineRuntimeDependencies())
        result = await service.get_latest(lease.lease_id)
        assert result.frame is sample.frame
        assert result.host_observation_time
        assert result.capture_evidence == sample.evidence()
        assert not result.capture_evidence["physical_timestamp_verified"]
        assert result.capture_evidence["captured_monotonic"] is None
        await service.release(lease.lease_id)

    asyncio.run(run())


def test_camera_capture_service_reuses_owner_lease_and_releases_hub() -> None:
    asyncio.run(_run_reuses_owner_lease_and_releases_hub())


def test_direct_transport_does_not_reuse_another_owners_relay_reader() -> None:
    from toposync_ext_cameras.pipelines.operators import _camera_hub_key
    from toposync_ext_cameras.processing.camera_hub import CameraHub

    class Reader(_Grabber):
        def __init__(self, url: str, **kwargs: Any) -> None:
            super().__init__()
            self.url = url
            self.stopped = False

        def start(self):
            return self

        def stop(self) -> None:
            self.stopped = True

    async def run() -> None:
        async def resolve(request: CameraCaptureRequest, _dependencies: Any) -> _Resolved:
            return _Resolved(rtsp_url=request.rtsp_url)

        hub = CameraHub(frame_grabber_factory=Reader)
        service = CameraCaptureService(
            config_factory=lambda request: request,
            resolve_source=resolve,
            hub=hub,
            hub_key_builder=_camera_hub_key,
            health_store=_HealthStore(),
            source_health_id_factory=lambda **kwargs: kwargs["camera_source_id"],
            exception_detail=str,
        )
        dependencies = PipelineRuntimeDependencies()
        relay_url = "rtsp://relay-user:relay-secret@relay/main"
        direct_url = "rtsp://camera-user:camera-secret@camera/main"
        leases = []
        try:
            for owner, url in (("preview", relay_url), ("panorama", direct_url), ("another-preview", relay_url)):
                leases.append(await service.open(CameraCaptureRequest(
                    owner_id=owner, camera_id="front", source_id="main", rtsp_url=url,
                ), dependencies))
            relay, direct, shared = leases
            assert direct.grabber is not relay.grabber
            assert direct.grabber.url == direct_url
            assert shared.grabber.get_latest()[0] is relay.grabber.get_latest()[0]
            assert all("secret" not in lease.hub_key and "@" not in lease.hub_key for lease in leases)
            await service.release(direct.lease_id)
            assert direct.grabber.stopped
            assert not relay.grabber.stopped
        finally:
            for lease in leases:
                await service.release(lease.lease_id)

    asyncio.run(run())


async def _run_reuses_owner_lease_and_releases_hub() -> None:
    hub = _Hub()
    health = _HealthStore()
    service = _service(hub=hub, health=health)
    request = CameraCaptureRequest(owner_id="owner", camera_id="front", source_id="main", pipeline_name="p", node_id="n")

    first = await service.open(request, PipelineRuntimeDependencies())
    second = await service.open(request, PipelineRuntimeDependencies())
    frame = await service.get_latest(first.lease_id)
    await service.release(first.lease_id)

    assert second.lease_id == first.lease_id
    assert len(hub.acquire_calls) == 1
    assert hub.release_calls == ["front:main:auto"]
    assert health.shutdowns == ["p:n:front:main"]
    assert frame.frame is not None
    assert not frame.host_observation_time
    assert frame.width == 32
    assert frame.height == 24
    assert frame.fresh is True
    assert health.frames


def test_camera_capture_service_release_owner_releases_all_owner_leases() -> None:
    asyncio.run(_run_release_owner_releases_all_owner_leases())


async def _run_release_owner_releases_all_owner_leases() -> None:
    hub = _Hub()
    service = _service(hub=hub)

    await service.open(CameraCaptureRequest(owner_id="owner", camera_id="front"), PipelineRuntimeDependencies())
    await service.open(CameraCaptureRequest(owner_id="owner", camera_id="garage"), PipelineRuntimeDependencies())
    await service.open(CameraCaptureRequest(owner_id="other", camera_id="kitchen"), PipelineRuntimeDependencies())
    await service.release_owner("owner")

    assert len(hub.release_calls) == 2


def test_camera_capture_service_uses_failover_backend_after_open_failure() -> None:
    asyncio.run(_run_uses_failover_backend_after_open_failure())


async def _run_uses_failover_backend_after_open_failure() -> None:
    hub = _Hub()
    hub.fail_next = True
    service = _service(hub=hub)
    request = CameraCaptureRequest(owner_id="owner", camera_id="front", backend="auto")

    with pytest.raises(CameraCaptureTransientError):
        await service.open(request, PipelineRuntimeDependencies())

    lease = await service.open(request, PipelineRuntimeDependencies())

    assert lease.backend == "ffmpeg"
    assert hub.acquire_calls[0]["backend"] == "auto"
    assert hub.acquire_calls[1]["backend"] == "ffmpeg"


def test_camera_capture_service_releases_stale_cached_frame_for_reacquire() -> None:
    asyncio.run(_run_releases_stale_cached_frame_for_reacquire())


async def _run_releases_stale_cached_frame_for_reacquire() -> None:
    grabber = _Grabber(frame_ts=time.time() - 60.0, opened=False)
    hub = _Hub(grabber=grabber)
    health = _HealthStore()
    service = _service(hub=hub, health=health)
    request = CameraCaptureRequest(
        owner_id="owner",
        camera_id="front",
        source_id="main",
        pipeline_name="p",
        node_id="n",
    )

    lease = await service.open(request, PipelineRuntimeDependencies())
    frame = await service.get_latest(lease.lease_id, min_frame_ts=grabber.frame_ts)

    assert frame.released is True
    assert frame.fresh is False
    assert frame.frame is None
    assert hub.release_calls == ["front:main:auto"]
    assert health.ticks[-1]["status"] == "stale"
    assert health.shutdowns == ["p:n:front:main"]


def test_camera_capture_service_keeps_recent_cached_frame_during_polling() -> None:
    asyncio.run(_run_keeps_recent_cached_frame_during_polling())


@pytest.mark.parametrize("clock_moves_backwards", [False, True])
def test_camera_capture_service_keeps_last_frame_time_when_decoder_clears_buffer(
    monkeypatch: pytest.MonkeyPatch, clock_moves_backwards: bool,
) -> None:
    clock = {"wall": 2000.0, "monotonic": 1000.0}
    monkeypatch.setattr(time, "time", lambda: clock["wall"])
    monkeypatch.setattr(time, "monotonic", lambda: clock["monotonic"])

    def advance(seconds: float) -> None:
        clock["wall"] += seconds
        clock["monotonic"] += seconds

    async def scenario() -> None:
        grabber = _Grabber(frame_ts=clock["wall"])
        hub = _Hub(grabber=grabber)
        service = _service(hub=hub)
        request = CameraCaptureRequest(owner_id="owner", camera_id="front", backend="ffmpeg")
        lease = await service.open(request, PipelineRuntimeDependencies())

        advance(30)
        grabber.frame_ts = clock["wall"]
        assert (await service.get_latest(lease.lease_id)).fresh

        if clock_moves_backwards:
            clock["wall"] -= 20
            clock["monotonic"] += 1
            grabber.frame_ts = clock["wall"]
            assert (await service.get_latest(lease.lease_id)).fresh

        # A decoder restart clears pixels and its timestamp, but the outage
        # starts at the last frame, not when this long-lived lease was opened.
        grabber.frame = None
        grabber.frame_ts = 0.0
        grabber.opened = False
        advance(2)
        missing = await service.get_latest(lease.lease_id)
        assert missing.frame is None
        assert not missing.fresh
        assert not missing.released
        advance(12.9)
        assert not (await service.get_latest(lease.lease_id)).released
        advance(0.2)
        assert (await service.get_latest(lease.lease_id)).released

        # A new lease has its own startup window; previous frame history must
        # not make it stale as soon as the reacquisition cooldown expires.
        replacement = await service.open(request, PipelineRuntimeDependencies())
        advance(6)
        assert not (await service.get_latest(replacement.lease_id)).released
        advance(9.1)
        assert (await service.get_latest(replacement.lease_id)).released
        assert len(hub.release_calls) == 2

    asyncio.run(scenario())


@pytest.mark.parametrize("configured_backend", ["auto", "opencv", "ffmpeg"])
def test_camera_capture_service_disables_ffmpeg_override_after_hard_open_error(
    monkeypatch: pytest.MonkeyPatch, configured_backend: str,
) -> None:
    clock = {"monotonic": 1000.0, "wall": 2000.0}
    monkeypatch.setattr(time, "monotonic", lambda: clock["monotonic"])
    monkeypatch.setattr(time, "time", lambda: clock["wall"])

    class FailedGrabber(_Grabber):
        backend = "ffmpeg" if configured_backend == "ffmpeg" else "opencv"
        last_error = None

        def metrics_snapshot(self) -> _Metrics:
            return _Metrics(backend=self.backend, last_frame_ts=self.frame_ts,
                            opened=False, last_error=self.last_error)

    async def scenario() -> None:
        grabber = FailedGrabber(frame_ts=clock["wall"] - 60)
        hub = _Hub(grabber=grabber)
        service = _service(hub=hub)
        request = CameraCaptureRequest(
            owner_id="owner", camera_id="front", source_id="main", backend=configured_backend,
        )
        first = await service.open(request, PipelineRuntimeDependencies())
        assert (await service.get_latest(first.lease_id)).released

        grabber.backend = "ffmpeg"
        grabber.last_error = "Error opening input files: Server returned 404 Not Found"
        failing = await service.open(request, PipelineRuntimeDependencies())
        assert failing.backend == "ffmpeg"
        # An error does not bypass the existing reacquisition cooldown.
        assert not (await service.get_latest(failing.lease_id)).released
        assert hub.release_calls == [f"front:main:{configured_backend}"]

        clock["monotonic"] += 6
        clock["wall"] += 6
        assert (await service.get_latest(failing.lease_id)).released
        state = service._open_states[failing.lease_key]
        assert state.backend_override is None
        assert state.backend_override_until_monotonic == 0.0
        assert hub.release_calls == [f"front:main:{configured_backend}", "front:main:ffmpeg"]
        # Reading the released lease cannot schedule another attempt.
        assert (await service.get_latest(failing.lease_id)).frame is None
        assert len(hub.acquire_calls) == 2

        recovered = await service.open(request, PipelineRuntimeDependencies())
        assert recovered.backend == configured_backend
        assert [call["backend"] for call in hub.acquire_calls] == [
            configured_backend, "ffmpeg", configured_backend,
        ]
        # A second stale observation also preserves the backend failover cooldown.
        grabber.backend = "ffmpeg" if configured_backend == "ffmpeg" else "opencv"
        clock["monotonic"] += 6
        clock["wall"] += 6
        assert (await service.get_latest(recovered.lease_id)).released
        assert (await service.open(request, PipelineRuntimeDependencies())).backend == configured_backend
        await service.release_owner("owner")

    asyncio.run(scenario())


async def _run_keeps_recent_cached_frame_during_polling() -> None:
    grabber = _Grabber(opened=False)
    hub = _Hub(grabber=grabber)
    service = _service(hub=hub)
    request = CameraCaptureRequest(owner_id="owner", camera_id="front", source_id="main")

    lease = await service.open(request, PipelineRuntimeDependencies())
    frame = await service.get_latest(lease.lease_id, min_frame_ts=grabber.frame_ts)

    assert frame.released is False
    assert frame.fresh is False
    assert frame.frame is grabber.frame
    assert hub.release_calls == []


@pytest.mark.parametrize("has_frame", [False, True])
def test_capture_observation_includes_open_first_frame_and_release_cost(monkeypatch, has_frame):
    from types import SimpleNamespace
    from unittest.mock import AsyncMock
    from toposync_ext_cameras.capture_service import CameraCaptureFrame

    clock = [100.0]
    monkeypatch.setattr(time, "monotonic", lambda: clock[0])
    async def delay(seconds):
        clock[0] += seconds
    monkeypatch.setattr(asyncio, "sleep", delay)

    async def run():
        service = _service()
        async def open_capture(*args):
            await delay(.3)
            return SimpleNamespace(lease_id="lease", resolved=_Resolved())
        async def latest(*args, **kwargs):
            await delay(.1)
            return CameraCaptureFrame(lease_id="lease", frame=_Frame() if has_frame else None,
                frame_ts=2000, width=32, height=24, capture_evidence={
                    "capture_instance": "reader", "generation": 1, "sequence": 1})
        service.open = AsyncMock(side_effect=open_capture)
        service.get_latest = AsyncMock(side_effect=latest)
        async def release_capture(_):
            await delay(.2)
        service.release = AsyncMock(side_effect=release_capture)
        # Civil clock jumps do not belong in duration arithmetic.
        monkeypatch.setattr(time, "time", lambda: 2000 - clock[0])
        result = await service.observe(CameraCaptureRequest(owner_id="observer"),
            PipelineRuntimeDependencies(), duration_s=.5, sample_interval_s=.1)
        assert result["open_elapsed_seconds"] == pytest.approx(.3)
        assert result["first_frame_elapsed_seconds"] == (pytest.approx(.4) if has_frame else None)
        assert result["release_elapsed_seconds"] == pytest.approx(.2)
        assert result["request_elapsed_seconds"] == pytest.approx(
            result["open_elapsed_seconds"] + result["observation_elapsed_seconds"] + result["release_elapsed_seconds"])
        assert result["duration_seconds"] == pytest.approx(
            result["observation_elapsed_seconds"] + result["release_elapsed_seconds"])
        assert result["timing_clock"] == "process_monotonic"
        service.release.assert_awaited_once_with("lease")
    asyncio.run(run())


def test_capture_observation_api_uses_requested_cadence_without_changing_source(tmp_path, monkeypatch):
    import json
    from fastapi.testclient import TestClient
    from source_panorama_browser_fixture import fixture_config
    from toposync.app import create_app
    import toposync_ext_cameras.plugin as plugin

    requests = []
    service = _service()

    async def observe(request, dependencies, **options):
        requests.append(request)
        return {"requested_fps": request.fps}

    service.observe = observe
    monkeypatch.setattr(plugin, "get_global_camera_capture_service", lambda: service)
    configuration = fixture_config()
    camera = configuration["settings"]["extensions"]["com.toposync.cameras"]["devices"][0]
    configuration_path = tmp_path / "config.json"
    configuration_path.write_text(json.dumps(configuration))
    monkeypatch.setenv("TOPOSYNC_DATA_DIR", str(tmp_path))
    monkeypatch.setenv("TOPOSYNC_AUTH_MODE", "bypass")
    with TestClient(create_app()) as client:
        saved = configuration_path.read_bytes()
        path = f"/api/cameras/cameras/{camera['id']}/sources/{camera['sources'][0]['id']}/capture-observation"
        for body, expected in [({}, None), ({"fps": 12}, 12)]:
            response = client.post(path, json=body)
            assert response.status_code == 200, response.text
            assert response.json()["requested_fps"] == expected
        for value in [0, 61, "NaN", "Infinity"]:
            assert client.post(path, json={"fps": value}).status_code == 422
        assert len(requests) == 2
        assert all(request.camera_id == camera["id"] and request.source_id == camera["sources"][0]["id"] for request in requests)
        assert configuration_path.read_bytes() == saved


def test_camera_capture_service_observe_reports_sequence_without_frames() -> None:
    from toposync_ext_cameras.processing.frame_grabber import CaptureFrameSample

    class AdvancingGrabber(_Grabber):
        def __init__(self) -> None:
            super().__init__()
            self.sequence = 0

        def get_latest_sample(self) -> CaptureFrameSample:
            self.sequence += 1
            now = time.time()
            self.frame_ts = now
            return CaptureFrameSample(
                frame=_Frame(),
                published_at=now,
                source_received_at=now,
                source_received_monotonic=time.monotonic(),
                generation=1,
                sequence=self.sequence,
                capture_instance="continuous-test",
            )

    async def run() -> None:
        hub = _Hub(grabber=AdvancingGrabber())
        service = _service(hub=hub)
        observed = await service.observe(
            CameraCaptureRequest(owner_id="observer", camera_id="front", source_id="main"),
            PipelineRuntimeDependencies(),
            duration_s=0.5,
            sample_interval_s=0.02,
        )
        assert observed["images_persisted"] is False
        assert observed["distinct_frame_count"] >= 2
        assert {sample["capture_instance"] for sample in observed["samples"]} == {"continuous-test"}
        assert all("frame" not in sample for sample in observed["samples"])
        assert hub.release_calls == ["front:main:auto"]

    asyncio.run(run())


@pytest.mark.parametrize("decoder_failure", [False, True])
def test_static_panorama_uses_shared_decoder_and_releases_its_lease(tmp_path, monkeypatch, decoder_failure):
    import json
    import numpy as np
    from fastapi.testclient import TestClient
    from source_panorama_browser_fixture import fixture_config
    from toposync_ext_cameras.processing.frame_grabber import _LatestFrameBuffer
    import toposync_ext_cameras.plugin as plugin
    from toposync.app import create_app

    buffer = _LatestFrameBuffer()
    hub = _Hub()
    hub.grabber.get_latest_sample = buffer.get_sample
    original_acquire = hub.acquire

    async def acquire(**arguments):
        grabber = await original_acquire(**arguments)
        buffer.set(np.full((24, 32, 3), 100, np.uint8), time.time(),
                   source_received_at=time.time(), source_received_monotonic=time.monotonic())
        return grabber

    hub.acquire = acquire
    service = _service(hub=hub)
    if decoder_failure:
        async def unavailable(*arguments, **keywords):
            raise RuntimeError("Synthetic decoder failure")
        service.get_latest = unavailable
    monkeypatch.setattr(plugin, "get_global_camera_capture_service", lambda: service)
    configuration = fixture_config()
    camera = configuration["settings"]["extensions"]["com.toposync.cameras"]["devices"][0]
    camera["control"] = {"type": "none"}
    camera["sources"][0]["origin"]["has_ptz"] = False
    (tmp_path / "config.json").write_text(json.dumps(configuration))
    monkeypatch.setenv("TOPOSYNC_DATA_DIR", str(tmp_path))
    monkeypatch.setenv("TOPOSYNC_AUTH_MODE", "bypass")
    app = create_app()
    with TestClient(app) as client:
        path = f"/api/cameras/cameras/{camera['id']}/sources/{camera['sources'][0]['id']}/panorama"
        response = client.post(path + "/jobs", json={"operation": "capture_static", "idempotency_key": "shared-decoder"})
        assert response.status_code == 200, response.text
        identifier = response.json()["job"]["id"]
        deadline = time.monotonic() + 5
        while time.monotonic() < deadline:
            job = client.get(f"/api/cameras/panorama-jobs/{identifier}").json()["job"]
            if job["status"] in {"ready", "failed"}:
                break
            time.sleep(.01)
        assert job["status"] == ("failed" if decoder_failure else "ready"), job
        active = client.get(path).json()["active"]
        assert active is None if decoder_failure else active["width"] == 32
        assert len(hub.acquire_calls) == len(hub.release_calls) == 1
        assert not service._leases


@pytest.mark.parametrize("fail_replacement", [False, True])
def test_capture_service_recovers_shared_reader_without_stale_consumer_restart(monkeypatch, fail_replacement):
    from toposync_ext_cameras.processing.camera_hub import CameraHub
    clock = [time.time()]
    monkeypatch.setattr(time, "time", lambda: clock[0])
    readers = []
    class Reader(_Grabber):
        def __init__(self, _url, *, target_fps, backend):
            super().__init__(frame_ts=clock[0])
            self.target_fps = target_fps
            self.stopped = False
            readers.append(self)
        def start(self):
            if fail_replacement and len(readers) == 2:
                raise RuntimeError("replacement failed")
            return self
        def stop(self):
            self.stopped = True
        def metrics_snapshot(self):
            return _Metrics(backend="ffmpeg", last_frame_ts=self.frame_ts)
    async def scenario():
        hub = CameraHub(frame_grabber_factory=Reader)
        service = _service(hub=hub)
        def request(owner):
            return CameraCaptureRequest(owner_id=owner, camera_id="front", source_id="main", backend="ffmpeg")
        first = await service.open(request("first"), PipelineRuntimeDependencies())
        second = await service.open(request("second"), PipelineRuntimeDependencies())
        assert len(readers) == 1
        clock[0] += 60
        frame = await service.get_latest(first.lease_id)
        assert frame.released
        if fail_replacement:
            assert second.grabber.reader is readers[0]
            assert readers[1].stopped
            assert not readers[0].stopped
        else:
            assert second.grabber.reader is readers[1]
            assert readers[0].stopped
            current = await service.get_latest(second.lease_id)
            assert current.fresh and not current.released
            assert len(readers) == 2
        await service.release(second.lease_id)
        assert all(r.stopped for r in readers)
    asyncio.run(scenario())
