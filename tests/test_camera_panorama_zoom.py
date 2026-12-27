from __future__ import annotations

import asyncio
from dataclasses import replace
from unittest.mock import Mock

import numpy as np
import pytest

from toposync_ext_cameras import panorama_zoom
from toposync_ext_cameras.capture_service import CameraCaptureFrame, CameraCaptureLease, CameraCaptureService
from toposync_ext_cameras.panorama_capture import PanoramaCaptureError
from toposync_ext_cameras.panorama_zoom import ZoomObserver
from toposync_ext_cameras.processing.frame_grabber import CaptureFrameSample

pytestmark = pytest.mark.anyio


def _image(view: int, index: int = 0) -> np.ndarray:
    image = np.full((24, 32, 3), view, dtype=np.uint8)
    image[-1, -1] = index
    return image


def _sample(index: int, *, view=2, generation=1, received=None) -> CameraCaptureFrame:
    received = received if received is not None else 20 + index / 10
    sample = CaptureFrameSample(
        frame=_image(view, index), published_at=1000 + received, source_received_monotonic=received,
        generation=generation, sequence=index, capture_instance="private-decoder", host_observation_time=True)
    return CameraCaptureFrame(
        lease_id="private-lease", frame=sample.frame, frame_ts=sample.published_at, width=32, height=24,
        fresh=True, resolved={"source_id": "detail", "camera_id": "front", "role": "zoom"},
        capture_evidence=sample.evidence(), host_observation_time=True)


@pytest.fixture
def clock(monkeypatch):
    clock = Mock()
    clock.monotonic.return_value = 20.0
    clock.time.side_effect = lambda: 1000 + clock.monotonic()
    monkeypatch.setattr(panorama_zoom, "time", clock)
    monkeypatch.setattr(panorama_zoom, "_SAMPLE_INTERVAL_SECONDS", 0)
    return clock


@pytest.fixture
def capture():
    service = Mock(spec=CameraCaptureService)
    service.open.return_value = Mock(spec=CameraCaptureLease, lease_id="private-lease")
    return service


def _observer(capture, references=None):
    return ZoomObserver(capture, None, camera_id="front", source_id="detail", owner_id="trial",
                        references=references, width=32, height=24, fps=5)


@pytest.fixture
def matched_views(monkeypatch):
    def compare(first, second):
        # View 3 matches both endpoints, 4 models an obstruction.
        same_view = first[0, 0, 0] == second[0, 0, 0] or second[0, 0, 0] == 3
        return {"verified": bool(same_view), "overlap": .95, "displacement": 4}

    monkeypatch.setattr(panorama_zoom, "_match", compare)


@pytest.fixture
def approved(matched_views, capture):
    return _observer(capture, {"home": _image(1), "arrival": _image(2)})


async def test_small_return_shift_cannot_hide_accumulated_drift_from_first_guard(clock, capture, monkeypatch):
    def compare(first, second):
        shift = abs(int(first[0, 0, 0]) - int(second[0, 0, 0]))
        return {"verified": True, "overlap": .99, "displacement": shift}

    monkeypatch.setattr(panorama_zoom, "_match", compare)
    observer = _observer(capture, {"home": _image(1)})
    capture.get_latest.side_effect = [_sample(1, view=9), _sample(2, view=90), _sample(3, view=17)]
    await observer.open()
    clock.monotonic.return_value = 20.15
    assert (await observer.photo("home", stopped_at=20)).frame is not None
    observer.begin_outbound()
    await asyncio.sleep(0)
    capture.get_latest.assert_awaited_once()
    clock.monotonic.return_value = 20.25
    sector = await observer.photo("arrival", stopped_at=20.17)
    assert sector.frame is not None and sector.candidate is None
    clock.monotonic.return_value = 20.35
    result = await observer.photo("return", stopped_at=20.27)
    assert result.frame is None and result.details["reason"] == "zoom_view_unconfirmed"
    await observer.close()


@pytest.mark.parametrize("observed", [1, 4])
async def test_reopened_zoom_checks_the_departure_image_after_holding(clock, capture, matched_views, observed):
    observer = ZoomObserver(capture, None, camera_id="front", source_id="detail", owner_id="return",
                            return_reference=_image(1), width=32, height=24, fps=5)
    capture.get_latest.side_effect = [_sample(1, view=2), _sample(2, view=observed)]
    await observer.open()
    clock.monotonic.return_value = 20.15
    assert (await observer.photo("held", stopped_at=20)).frame is not None
    clock.monotonic.return_value = 20.25
    photo = await observer.photo("return", stopped_at=20.17)
    assert photo.details["departure_comparison"] == {
        "verified": observed == 1, "overlap": .95, "displacement_pixels": 4.,
        "tolerance_pixels": panorama_zoom.MAXIMUM_LIVE_CENTER_ERROR_PIXELS,
    }
    if observed == 1:
        assert photo.details["departure_view_confirmed"] and photo.frame is not None
    else:
        assert photo.details["reason"] == "zoom_view_unconfirmed" and photo.frame is None
    await observer.close()


async def test_first_trial_uses_shared_capture_and_only_post_stop_photos(clock, capture, matched_views):
    home = _sample(1, view=1)
    capture.get_latest.side_effect = [home, _sample(2), _sample(3), _sample(4, view=1)]
    observer = _observer(capture)
    await observer.open()
    await observer.open()
    request, dependencies = capture.open.call_args.args
    assert (request.camera_id, request.source_id, request.owner_id, request.fps) == ("front", "detail", "trial", 12)
    assert not request.rtsp_url and dependencies is None
    clock.monotonic.return_value = 20.15
    guard = await observer.photo("home", stopped_at=20)
    assert guard.details["status"] == "captured"
    assert guard.frame["capture_evidence"] == home.capture_evidence
    assert not np.shares_memory(guard.frame["image"], home.frame)
    observer.begin_outbound()
    await asyncio.sleep(0)
    capture.get_latest.assert_awaited_once()
    clock.monotonic.return_value = 20.35
    sector = await observer.photo("arrival", stopped_at=20.25)
    assert sector.candidate is None and sector.details["sequence"] == 3
    assert sector.details["observed_after_stop_seconds"] == pytest.approx(.05)
    assert sector.details["usable_seconds"] == pytest.approx(.2)
    assert sector.details["timing_basis"] == "local_observation"
    assert sector.details["subject_visibility_verified"] is False
    assert "private" not in repr(sector.details)
    clock.monotonic.return_value = 20.45
    returned = await observer.photo("return", stopped_at=20.35)
    assert returned.details["sequence"] == 4
    await observer.close()
    await observer.close()
    capture.open.assert_awaited_once()
    capture.release.assert_awaited_once_with("private-lease")


@pytest.mark.parametrize("case", [
    "source", "camera", "role", "lease", "released", "missing", "instance", "sequence", "generation",
    "dimensions", "shape", "published", "future", "unknown_clock", "physical", "contradiction", "read_error",
])
async def test_invalid_frame_cannot_certify_a_view(clock, capture, case):
    sample = _sample(1)
    if case in ("source", "camera", "role"):
        key = {"source": "source_id", "camera": "camera_id", "role": "role"}[case]
        sample.resolved[key] = "different"
    elif case == "lease":
        sample = replace(sample, lease_id="foreign")
    elif case == "released":
        sample = replace(sample, released=True)
    elif case == "missing":
        sample.capture_evidence.clear()
    elif case == "instance":
        sample.capture_evidence["capture_instance"] = ""
    elif case in ("sequence", "generation"):
        sample.capture_evidence[case] = True
    elif case == "dimensions":
        sample = replace(sample, frame=sample.frame[:, :-1], width=31)
    elif case == "shape":
        sample = replace(sample, frame=sample.frame[..., 0])
    elif case == "published":
        sample.capture_evidence["published_at"] += .01
    elif case == "future":
        sample.capture_evidence["received_monotonic"] = 20.5
    elif case == "unknown_clock":
        sample = replace(sample, host_observation_time=False)
    elif case == "physical":
        sample.capture_evidence.update(physical_timestamp_verified=True, captured_monotonic=20.2)
    elif case == "contradiction":
        sample.capture_evidence["captured_monotonic"] = 20.01
    elif case == "read_error":
        sample = RuntimeError("private credentials")

    observer = _observer(capture)
    await observer.open()
    capture.get_latest.side_effect = [sample]
    clock.monotonic.return_value = 20.2
    failed = await observer.photo("home", stopped_at=20)
    assert failed.frame is failed.candidate is None
    assert failed.details["status"] == "failed" and failed.details["reason"]
    assert "private" not in repr(failed.details)
    await observer.close()
    capture.release.assert_awaited_once()


@pytest.mark.parametrize("changed", [
    {"capture_instance": "foreign"}, {"sequence": 1}, {"generation": 0}, {"received_monotonic": 20.1},
])
async def test_zoom_identity_and_time_must_progress_between_stages(clock, capture, changed, matched_views):
    observer = _observer(capture)
    await observer.open()
    second = _sample(2)
    second.capture_evidence.update(changed)
    capture.get_latest.side_effect = [_sample(1, view=1), second, _sample(3, view=1)]
    clock.monotonic.return_value = 20.12
    assert (await observer.photo("home", stopped_at=20)).frame is not None
    observer.begin_outbound()
    clock.monotonic.return_value = 20.22
    failed = await observer.photo("arrival", stopped_at=20.15)
    assert failed.details["reason"] == "zoom_frame_unverified"
    clock.monotonic.return_value = 20.32
    assert (await observer.photo("return", stopped_at=20.25)).frame is not None
    await observer.close()


async def test_verified_exposure_before_stop_is_rejected_even_if_observed_later(clock, capture):
    observer = _observer(capture)
    await observer.open()
    stale = _sample(1)
    stale.capture_evidence.update(physical_timestamp_verified=True, captured_monotonic=19)
    capture.get_latest.side_effect = [stale, replace(stale, fresh=False), _sample(2)]
    clock.monotonic.return_value = 20.25
    photo = await observer.photo("home", stopped_at=20)
    assert photo.details["sequence"] == 2
    await observer.close()


@pytest.mark.parametrize("stopped_at", [float("nan"), False, 0., 20., 21.])
async def test_arrival_needs_a_local_stop_after_the_start_of_this_trip(clock, capture, approved, stopped_at):
    await approved.open()
    approved.begin_outbound()
    clock.monotonic.return_value = 20.5
    photo = await approved.photo("arrival", stopped_at=stopped_at)
    assert photo.details["reason"] == "zoom_frame_unverified"
    assert photo.frame is None
    await approved.close()


async def test_failure_of_provisional_reader_does_not_block_valid_stopped_photos(clock, capture, approved):
    await approved.open()
    capture.get_latest.side_effect = [RuntimeError("private transport"), _sample(2), _sample(3, view=1)]
    approved.begin_outbound()
    await asyncio.sleep(0)
    clock.monotonic.return_value = 20.25
    photo = await approved.photo("arrival", stopped_at=20.15)
    assert photo.details["status"] == "captured"
    assert photo.candidate is None and "private" not in repr(photo.details)
    clock.monotonic.return_value = 20.35
    returned = await approved.photo("return", stopped_at=20.25)
    assert returned.details["sequence"] == 3
    await approved.close()


@pytest.mark.parametrize("case", ["valid", "generation", "comparison", "late", "obstruction", "ambiguous", "error"])
async def test_provisional_photo_requires_a_new_matching_stopped_view(clock, capture, approved, monkeypatch, case):
    observer = approved
    await observer.open()
    capture.get_latest.side_effect = [_sample(index) for index in range(1, 6)]
    observer.begin_outbound()
    clock.monotonic.return_value = 20.51
    await asyncio.wait_for(asyncio.shield(observer._observation), timeout=1)
    if case in ("comparison", "error"):
        compare = panorama_zoom._same_view

        def disagree(first, second):
            if first[-1, -1, 0] == 5:
                if case == "error":
                    raise RuntimeError("comparison")
                return False
            return compare(first, second)

        monkeypatch.setattr(panorama_zoom, "_same_view", disagree)
    stopped_at = 20.45 if case == "late" else 20.55
    capture.get_latest.side_effect = [_sample(6, generation=2 if case == "generation" else 1,
                                              view={"obstruction": 4, "ambiguous": 3}.get(case, 2))]
    clock.monotonic.return_value = 20.7
    photo = await observer.photo("arrival", stopped_at=stopped_at)
    if case in ("obstruction", "ambiguous"):
        assert photo.frame is photo.candidate is None
        assert photo.details["reason"] == "zoom_view_unconfirmed"
    else:
        assert photo.details["sequence"] == 6
        assert photo.details["candidate_confirmed"] is (case == "valid")
        assert photo.details["usable_seconds"] == pytest.approx(.7)
        if case == "valid":
            assert photo.candidate["capture_evidence"]["sequence"] == 5
            assert photo.details["candidate_seconds"] == pytest.approx(.5)
        else:
            assert photo.candidate is None
    await observer.close()


@pytest.mark.parametrize("case", ["guard", "ambiguous", "obstruction", "generation", "gap", "frozen", "fast", "slow"])
async def test_window_restarts_after_discontinuity(clock, capture, approved, case):
    observer = approved
    await observer.open()
    samples = [_sample(index) for index in range(1, 11)]
    if case in ("guard", "ambiguous", "obstruction"):
        samples[4] = _sample(5, view={"guard": 1, "ambiguous": 3, "obstruction": 4}[case])
    elif case == "generation":
        for sample in samples[4:]:
            sample.capture_evidence["generation"] = 2
    elif case == "gap":
        samples[4:] = [_sample(index, received=20.3 + index / 10) for index in range(5, 11)]
    elif case == "frozen":
        samples[4] = replace(samples[4], frame=samples[2].frame.copy())
    elif case == "fast":
        samples[:5] = [_sample(index, received=20 + .06 * index) for index in range(1, 6)]
    elif case == "slow":
        samples = [_sample(index, received=20 + .32 * min(index, 5) + .1 * max(index - 5, 0))
                   for index in range(1, 11)]

    async def latest(*args, **kwargs):
        sample = samples.pop(0)
        clock.monotonic.return_value = sample.capture_evidence["received_monotonic"] + .01
        return sample

    capture.get_latest.side_effect = latest
    observer.begin_outbound()
    candidate = await asyncio.wait_for(observer._observation, timeout=1)
    sequence = candidate["capture_evidence"]["sequence"]
    assert sequence == {"generation": 9, "gap": 9, "frozen": 9, "fast": 6, "slow": 6}.get(case, 10)
    await observer.close()


async def test_open_failure_redacts_transport_errors(capture):
    capture.open.side_effect = RuntimeError("private credentials")
    observer = _observer(capture)
    with pytest.raises(PanoramaCaptureError, match="^zoom_source_unavailable$"):
        await observer.open()
    capture.release.assert_not_called()


async def test_cancellation_drains_observation_and_releases_lease(capture, approved):
    started, cancelled = asyncio.Event(), asyncio.Event()

    async def blocked(*args, **kwargs):
        started.set()
        try:
            await asyncio.Future()
        finally:
            cancelled.set()

    async def trial():
        await approved.open()
        try:
            approved.begin_outbound()
            await asyncio.Future()
        finally:
            await approved.close()

    capture.get_latest.side_effect = blocked
    task = asyncio.create_task(trial())
    await asyncio.wait_for(started.wait(), timeout=1)
    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task
    assert cancelled.is_set()
    capture.release.assert_awaited_once_with("private-lease")


def test_distributed_matching_rejects_a_different_endpoint():
    generator = np.random.default_rng(9)
    first, second = generator.integers(0, 256, (2, 270, 480, 3), dtype=np.uint8)
    assert panorama_zoom._same_view(first, first.copy())
    assert not panorama_zoom._same_view(first, second)


@pytest.mark.parametrize("error,accepted", [(11.08, True), (12., True), (12.01, False), (23.11, False)])
async def test_return_keeps_measured_error_even_when_rejected(monkeypatch, clock, capture, error, accepted):
    observer = ZoomObserver(capture, None, camera_id="front", source_id="detail", owner_id="return",
                            return_reference=_image(1), width=32, height=24, fps=5)
    capture.get_latest.side_effect = [_sample(1, view=1)]
    await observer.open()
    try:
        monkeypatch.setattr(panorama_zoom, "_match", lambda *_: dict(verified=True, overlap=.95, displacement=error))
        clock.monotonic.return_value = 20.15
        photo = await observer.photo("return", stopped_at=20)
        assert photo.details["departure_comparison"]["displacement_pixels"] == error
        assert (photo.frame is not None) is accepted
        if not accepted:
            assert photo.details["reason"] == "zoom_view_unconfirmed"
    finally:
        await observer.close()


async def test_return_can_target_guard_independently_of_zoom_departure(capture, matched_views):
    observer = _observer(capture)
    observer._departure = _image(1)
    observer.return_reference = _image(2)
    assert observer._at_position("return", _image(2))
    assert not observer._at_position("return", _image(1))
    assert not observer._at_position("arrival", _image(1))
