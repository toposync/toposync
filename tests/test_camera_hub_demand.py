from __future__ import annotations

import asyncio
import threading

import pytest

from toposync_ext_cameras.processing.camera_hub import CameraHub


class Reader:
    def __init__(self, _url: str, *, target_fps: float, backend: str) -> None:
        self.target_fps = target_fps
        self.backend = backend
        self.stopped = False

    def start(self):
        return self

    def stop(self):
        self.stopped = True

    def metrics_snapshot(self):
        return {"target_fps": self.target_fps, "opened": not self.stopped}


async def acquire(hub, fps):
    return await hub.acquire(
        key="camera:front", rtsp_url="rtsp://example", target_fps=fps, backend="ffmpeg"
    )


def test_still_requests_share_the_analysis_reader_without_raising_its_rate():
    async def scenario():
        hub = CameraHub(frame_grabber_factory=Reader)
        analysis = await acquire(hub, 4)
        original = analysis.reader

        async def snapshot():
            return await hub.acquire(key="camera:front", rtsp_url="rtsp://example", target_fps=25,
                                     backend="ffmpeg", prefer_existing_rate=True)

        still = await snapshot()
        assert still.reader is analysis.reader is original
        assert still.requested_fps == analysis.target_fps == 4
        assert not original.stopped
        video = await acquire(hub, 15)
        assert original.stopped and still.target_fps == 15
        await hub.release(key="camera:front", grabber=video)
        assert still.target_fps == analysis.target_fps == 4
        await hub.release(key="camera:front", grabber=still)
        await hub.release(key="camera:front", grabber=analysis)
        standalone = await snapshot()
        assert standalone.target_fps == 25
        await hub.release(key="camera:front", grabber=standalone)
        assert await hub.snapshot() == []
    asyncio.run(scenario())


def test_session_consumer_avoids_decoder_restarts_between_navigation_moves():
    async def scenario():
        readers = []

        def factory(*args, **kwargs):
            reader = Reader(*args, **kwargs)
            readers.append(reader)
            return reader

        hub = CameraHub(frame_grabber_factory=factory)
        analysis = await acquire(hub, 5)
        session = await acquire(hub, 12)
        for _ in range(3):
            navigation = await acquire(hub, 12)
            await hub.release(key="camera:front", grabber=navigation)
            assert analysis.target_fps == session.target_fps == 12
            assert len(readers) == 2
            assert not readers[-1].stopped
        await hub.release(key="camera:front", grabber=session)
        assert analysis.target_fps == 5
        assert len(readers) == 3
        await hub.release(key="camera:front", grabber=analysis)
        assert await hub.snapshot() == []
        assert all(reader.stopped for reader in readers)

    asyncio.run(scenario())


def test_last_high_frequency_consumer_leaving_restores_analysis_and_release_is_idempotent():
    async def scenario():
        readers = []

        def factory(*args, **kwargs):
            reader = Reader(*args, **kwargs)
            readers.append(reader)
            return reader

        hub = CameraHub(frame_grabber_factory=factory)
        analysis = await acquire(hub, 5)
        first = await acquire(hub, 25)
        second = await acquire(hub, 25)
        await hub.release(key="camera:front", grabber=first)
        assert analysis.target_fps == 25
        await hub.release(key="camera:front", grabber=first)
        assert (await hub.snapshot())[0]["refcount"] == 2
        await hub.release(key="camera:front", grabber=second)
        assert analysis.target_fps == 5
        assert analysis.metrics_snapshot() == {"target_fps": 5, "opened": True}
        assert len(readers) == 3
        assert all(reader.stopped for reader in readers[:-1])
        assert (await hub.snapshot())[0]["refcount"] == 1
        await hub.release(key="camera:front", grabber=analysis)
        assert await hub.snapshot() == []
        assert all(reader.stopped for reader in readers)

    asyncio.run(scenario())


def test_failed_reduction_preserves_active_reader_without_repeated_attempts():
    async def scenario():
        readers = []

        class FailingReader(Reader):
            def start(self):
                if len(readers) == 3:
                    raise RuntimeError("replacement failed")
                return self

        def factory(*args, **kwargs):
            reader = FailingReader(*args, **kwargs)
            readers.append(reader)
            return reader

        hub = CameraHub(frame_grabber_factory=factory)
        analysis = await acquire(hub, 5)
        player = await acquire(hub, 25)
        await hub.release(key="camera:front", grabber=player)
        assert analysis.metrics_snapshot() == {"target_fps": 25, "opened": True}
        assert readers[-1].stopped
        await hub.release(key="camera:front", grabber=player)
        assert len(readers) == 3
        await hub.release(key="camera:front", grabber=analysis)
        assert all(reader.stopped for reader in readers)
        assert await hub.snapshot() == []

    asyncio.run(scenario())


def test_new_high_demand_during_reduction_keeps_sufficient_capture():
    async def scenario():
        readers = []
        started, finish = threading.Event(), threading.Event()

        class BlockingReader(Reader):
            def start(self):
                if len(readers) == 3:
                    started.set()
                    assert finish.wait(2)
                return self

        def factory(*args, **kwargs):
            reader = BlockingReader(*args, **kwargs)
            readers.append(reader)
            return reader

        hub = CameraHub(frame_grabber_factory=factory)
        analysis = await acquire(hub, 5)
        player = await acquire(hub, 25)
        releasing = asyncio.create_task(hub.release(key="camera:front", grabber=player))
        try:
            assert await asyncio.to_thread(started.wait, 2)
            new_player = await acquire(hub, 25)
        finally:
            finish.set()
        await releasing
        assert analysis.target_fps == new_player.target_fps == 25
        assert readers[2].stopped
        assert not readers[1].stopped
        await hub.release(key="camera:front", grabber=new_player)
        assert analysis.target_fps == 5
        await hub.release(key="camera:front", grabber=analysis)
        assert all(reader.stopped for reader in readers)

    asyncio.run(scenario())


def test_final_consumer_leaving_during_reduction_releases_both_readers():
    async def scenario():
        readers = []
        started, finish = threading.Event(), threading.Event()

        class BlockingReader(Reader):
            def start(self):
                if len(readers) == 3:
                    started.set()
                    assert finish.wait(2)
                return self

        def factory(*args, **kwargs):
            reader = BlockingReader(*args, **kwargs)
            readers.append(reader)
            return reader

        hub = CameraHub(frame_grabber_factory=factory)
        analysis = await acquire(hub, 5)
        player = await acquire(hub, 25)
        releasing = asyncio.create_task(hub.release(key="camera:front", grabber=player))
        try:
            assert await asyncio.to_thread(started.wait, 2)
            await hub.release(key="camera:front", grabber=analysis)
        finally:
            finish.set()
        await releasing
        assert await hub.snapshot() == []
        assert all(reader.stopped for reader in readers)

    asyncio.run(scenario())


def test_canceled_reduction_releases_candidate_and_allows_future_acquisition():
    async def scenario():
        readers = []
        started, finish = threading.Event(), threading.Event()

        class BlockingReader(Reader):
            def start(self):
                if len(readers) == 3:
                    started.set()
                    assert finish.wait(2)
                return self

        def factory(*args, **kwargs):
            reader = BlockingReader(*args, **kwargs)
            readers.append(reader)
            return reader

        hub = CameraHub(frame_grabber_factory=factory)
        analysis = await acquire(hub, 5)
        player = await acquire(hub, 25)
        releasing = asyncio.create_task(hub.release(key="camera:front", grabber=player))
        try:
            assert await asyncio.to_thread(started.wait, 2)
            releasing.cancel()
            try:
                await releasing
            except asyncio.CancelledError:
                pass
            else:
                raise AssertionError("Release cancellation was swallowed")
        finally:
            finish.set()
        assert readers[2].stopped
        assert analysis.metrics_snapshot()["opened"]
        higher = await asyncio.wait_for(acquire(hub, 30), 1)
        assert higher.target_fps == analysis.target_fps == 30
        await hub.release(key="camera:front", grabber=analysis)
        await hub.release(key="camera:front", grabber=higher)
        assert await hub.snapshot() == []
        assert all(reader.stopped for reader in readers)

    asyncio.run(scenario())


def test_reader_finishing_native_open_after_timeout_is_closed():
    async def scenario():
        finish, stopped_after_finish = threading.Event(), threading.Event()

        class LateReader(Reader):
            opened = False

            def start(self):
                assert finish.wait(2)
                self.opened = True
                return self

            def stop(self):
                if self.opened:
                    self.opened = False
                    stopped_after_finish.set()

        hub = CameraHub(frame_grabber_factory=LateReader, start_timeout_s=0.02)
        try:
            await acquire(hub, 5)
        except TimeoutError:
            pass
        else:
            raise AssertionError("Slow native open did not time out")
        finally:
            finish.set()
        assert await asyncio.to_thread(stopped_after_finish.wait, 1)
        assert await hub.snapshot() == []

    asyncio.run(scenario())


@pytest.mark.parametrize("replace_reader", [False, True])
def test_upgrade_canceled_during_old_reader_cleanup_does_not_leak_new_consumer(replace_reader):
    async def scenario():
        readers = []
        stopping, finish = threading.Event(), threading.Event()

        class BlockingStopReader(Reader):
            def stop(self):
                if self is readers[0]:
                    stopping.set()
                    assert finish.wait(2)
                super().stop()

        def factory(*args, **kwargs):
            reader = BlockingStopReader(*args, **kwargs)
            readers.append(reader)
            return reader

        hub = CameraHub(frame_grabber_factory=factory)
        analysis = await acquire(hub, 5)
        acquiring = asyncio.create_task(
            hub.acquire(key="camera:front", rtsp_url="rtsp://example", target_fps=5,
                        backend="ffmpeg", replace_reader=analysis.reader)
            if replace_reader else acquire(hub, 25)
        )
        try:
            assert await asyncio.to_thread(stopping.wait, 2)
            acquiring.cancel()
            try:
                await acquiring
            except asyncio.CancelledError:
                pass
            else:
                raise AssertionError("Acquisition cancellation was swallowed")
            assert analysis.target_fps == 5
            assert (await hub.snapshot())[0]["refcount"] == 1
        finally:
            finish.set()
        await hub.release(key="camera:front", grabber=analysis)
        assert await hub.snapshot() == []
        assert all(reader.stopped for reader in readers[1:])

    asyncio.run(scenario())


@pytest.mark.parametrize('source_fps', [5., 12., 25., 60.])
def test_attention_and_panorama_share_source_rate_without_observer(source_fps):
    from types import SimpleNamespace
    from unittest.mock import AsyncMock
    from toposync_ext_cameras.capture_service import CameraCaptureRequest
    from toposync_ext_cameras.panorama_capture import PanoramaCamera
    from toposync_ext_ptz_attention.controller import PtzAttentionController

    async def scenario():
        readers, leases = [], {}
        def factory(*args, **kwargs):
            reader = Reader(*args, **kwargs)
            reader.capture_instance = f'reader-{len(readers)}'
            readers.append(reader)
            return reader
        hub = CameraHub(frame_grabber_factory=factory)
        async def open_capture(request, dependencies=None):
            handle = await acquire(hub, request.fps or source_fps)
            lease = SimpleNamespace(lease_id=str(len(readers)) + ':' + request.owner_id,
                owner_id=request.owner_id, grabber=handle)
            leases[lease.lease_id] = lease
            return lease
        async def release(identifier):
            lease = leases.pop(identifier)
            await hub.release(key='camera:front', grabber=lease.grabber)
        async def call(service, **kwargs):
            if service == 'cameras.capture.resolve':
                assert kwargs['camera_id'] == 'camera' and kwargs['source_id'] == 'source'
                return {'camera_id': 'camera', 'source_id': 'source', 'fps': source_fps}
            if service == 'cameras.capture.open':
                return await open_capture(CameraCaptureRequest(**kwargs))
            if service == 'cameras.capture.release_owner':
                for identifier, lease in list(leases.items()):
                    if lease.owner_id == kwargs['owner_id']:
                        await release(identifier)
                return {'ok': True}
            raise AssertionError(service)
        analysis = await open_capture(CameraCaptureRequest(owner_id='analysis', fps=5))
        controller = object.__new__(PtzAttentionController)
        controller.services = SimpleNamespace(call=call)
        profile = SimpleNamespace(id='profile', camera_id='camera', source_id='source')
        await controller._open_session_capture(profile, 'attention')
        navigation = PanoramaCamera(camera_id='camera', source_id='source', owner_id='navigation',
            services=None, capture_service=SimpleNamespace(open=open_capture, release=release),
            dependencies=None, resolve_onvif=AsyncMock())
        navigation.discover = AsyncMock()
        navigation._source = {'video': {'fps': source_fps}}
        captures = []
        for _ in range(3):
            await navigation._open_frames()
            captures.append(navigation._capture_lease.grabber.capture_instance)
            assert navigation._capture_lease.grabber.target_fps == max(12., source_fps)
            await release(navigation._capture_lease.lease_id)
            navigation._capture_lease = None
        await controller._release_session_capture(SimpleNamespace(capture_open_task=None, capture_owner_id='attention'))
        await release(analysis.lease_id)
        assert not leases and not await hub.snapshot() and all(reader.stopped for reader in readers)
        assert len(set(captures)) == 1, 'Closing a navigation must not replace the session reader'
    asyncio.run(scenario())


@pytest.mark.parametrize('value,expected', [(None, 12.), (True, 12.), ('25', 12.), (float('nan'), 12.),
    (float('inf'), 12.), (-5., 12.), (0., 12.), (5., 12.), (12., 12.), (25., 25.), (60., 60.), (90., 60.)])
def test_navigation_capture_demand_is_bounded_and_source_dependent(value, expected):
    from toposync_ext_cameras.capture_service import navigation_capture_fps
    assert navigation_capture_fps(value) == expected


@pytest.mark.parametrize("fail", [False, True])
def test_shared_reader_recovery_preserves_consumers_and_deduplicates(fail):
    async def scenario():
        readers = []
        class RecoveringReader(Reader):
            def start(self):
                if fail and len(readers) == 2:
                    raise RuntimeError("replacement failed")
                return self
        def factory(*args, **kwargs):
            reader = RecoveringReader(*args, **kwargs)
            readers.append(reader)
            return reader
        hub = CameraHub(frame_grabber_factory=factory)
        first = await acquire(hub, 4)
        second = await acquire(hub, 4)
        observed = first.reader
        async def recover():
            return await hub.acquire(key="camera:front", rtsp_url="rtsp://example",
                                     target_fps=4, backend="ffmpeg", replace_reader=observed)
        if fail:
            with pytest.raises(RuntimeError, match="replacement failed"):
                await recover()
            assert first.reader is second.reader is observed
            assert not observed.stopped
            assert readers[1].stopped
        else:
            replacements = await asyncio.gather(recover(), recover())
            assert len(readers) == 2
            assert first.reader is second.reader is readers[1]
            assert observed.stopped
            for handle in replacements:
                await hub.release(key="camera:front", grabber=handle)
            assert not first.reader.stopped
        await hub.release(key="camera:front", grabber=first)
        await hub.release(key="camera:front", grabber=second)
        assert all(r.stopped for r in readers)
    asyncio.run(scenario())
