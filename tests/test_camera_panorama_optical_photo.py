from __future__ import annotations

import asyncio
import json
import time
from dataclasses import replace
from unittest.mock import AsyncMock, Mock

import cv2
import numpy as np
import pytest

from toposync.runtime.pipelines.execution import PipelineRuntimeDependencies
from toposync.runtime.services import ServiceRegistry
from toposync_ext_cameras import panorama_optical_photo, panorama_zoom
from toposync_ext_cameras.capture_service import CameraCaptureFrame, CameraCaptureService
from toposync_ext_cameras.panorama_optical_photo import verify_optical_photo
from toposync_ext_cameras.panorama_zoom import ZoomObserver, ZoomPhoto
from toposync_ext_cameras.processing.frame_grabber import CaptureFrameSample
from toposync_ext_vision.automatic import register_automatic_capabilities
from toposync_ext_vision.pipelines import DetectionObject, ModelRegistry
from toposync_ext_vision.registry import ModelManifest

pytestmark = pytest.mark.anyio

_BOX = (.25, .25, .75, .75)


def _detection(box=_BOX, *, label="person", score=.95):
    return DetectionObject(label, 0, score, box, "configured.detector")


def _sample(image, index, *, received, generation=1):
    frame = CaptureFrameSample(frame=image, published_at=received + 1000, source_received_monotonic=received,
                               generation=generation, sequence=index, capture_instance="secret-decoder",
                               host_observation_time=True)
    return CameraCaptureFrame(
        lease_id="secret-lease", frame=frame.frame, frame_ts=frame.published_at, width=480, height=320,
        fresh=True, resolved={"source_id": "detail", "camera_id": "front", "role": "zoom"},
        capture_evidence=frame.evidence(), host_observation_time=True)


def _stopped(image, index):
    capture = _sample(image, index, received=20 + index / 10)
    return dict(image=image, capture_evidence=capture.capture_evidence,
                received_monotonic=capture.capture_evidence["received_monotonic"], observed_at=capture.frame_ts)


@pytest.fixture
def images():
    first = np.random.default_rng(19).integers(0, 256, (320, 480, 3), dtype=np.uint8)
    second = first.copy()
    second[0, 0] = 0
    return first, second


@pytest.fixture
def backend():
    detector = Mock(backend_id="configured.backend")
    detector.detect.return_value = [_detection()]
    return detector


@pytest.fixture
def settings(images, backend):
    services = ServiceRegistry()
    register_automatic_capabilities(services)
    services.register("vision.analysis.observer.private", AsyncMock())
    manifest = ModelManifest(model_id="configured.detector", display_name="Configured", task="detection",
                             runtime="fake", artifact_format="fake", artifact_path="fake://detector")
    dependencies = PipelineRuntimeDependencies(
        services=services, vision_model_registry=ModelRegistry([manifest]),
        detector_backend_factory=Mock(return_value=backend))
    observer = ZoomObserver(Mock(spec=CameraCaptureService), dependencies, camera_id="front",
                            source_id="detail", owner_id="test", width=480, height=320)
    return dict(
        observer=observer, model_id=manifest.model_id, confidence=.6, subject="person",
        original_image=cv2.resize(images[0], (240, 160), interpolation=cv2.INTER_AREA), original_bbox01=_BOX,
        photo=ZoomPhoto(
            dict(status="captured", generation=1, sequence=1, source_id="detail", subject_visibility_verified=False),
            _stopped(images[0], 1), comparison=_stopped(images[1], 2)),
        view=dict(center_pixels=[240, 160], corners_pixels=[[120, 80], [360, 80], [360, 240], [120, 240]],
                  center_safe=True, error_pixels=3., scale=[2., 2.], safe_fraction=1., safe_margin_pixels=77.),
        home=dict(fraction=.5, safe_margin_pixels=-100.), deadline=time.monotonic() + 5)


@pytest.mark.parametrize("stay", [False, True])
async def test_real_detector_runtime_is_isolated_and_checks_both_images(settings, backend, stay):
    if stay:
        settings["home"] = None
    result = await verify_optical_photo(**settings)
    assert result.details["reason"] == ""
    assert result.details["subject_visibility_verified"] is True
    assert result.details["source_bbox01"] == list(_BOX)
    assert result.details["subject_scale"] == [2, 2]
    assert result.details["comparison_sequence"] == 2
    assert result.details["comparison_gap_seconds"] == pytest.approx(.1)
    assert result.details["subject_offset_pixels"] == result.details["subject_center_error_pixels"] == [0, 0]
    assert result.frame is settings["photo"].frame
    assert result.frame["observed_at"] == result.frame["capture_evidence"]["published_at"]
    assert result.details["validated_at"] > result.frame["observed_at"]
    assert "secret" not in json.dumps(result.details, allow_nan=False)
    dependencies = settings["observer"].dependencies
    dependencies.detector_backend_factory.assert_called_once()
    assert dependencies.detector_backend_factory.call_args.args[0].model_id == "configured.detector"
    assert backend.detect.call_count == 2
    for call, frame in zip(backend.detect.call_args_list, (result.frame, result.comparison)):
        assert call.args[0] is frame["image"] and call.kwargs == {"categories": {"person"}}
    dependencies.services._services["vision.analysis.observer.private"].assert_not_awaited()


@pytest.mark.parametrize(("case", "reason"), [
    ("unavailable", "zoom_detector_unavailable"), ("model", "zoom_detector_failed"),
    ("runtime", "zoom_detector_failed"), ("foreign_model", "zoom_detector_failed"),
    ("deadline", "zoom_photo_deadline"),
    ("frozen", "zoom_frame_frozen"), ("missing", "zoom_comparison_unavailable"),
    ("gap", "zoom_frame_unverified"), ("generation", "zoom_frame_unverified"),
    ("foreign", "zoom_frame_unverified"), ("drift", "zoom_view_unconfirmed"),
    ("target", "zoom_subject_unconfirmed"), ("weak", "zoom_subject_unconfirmed"),
    ("outside", "zoom_subject_unconfirmed"), ("second", "zoom_subject_unconfirmed"),
    ("ambiguous", "zoom_subject_ambiguous"), ("changed", "zoom_subject_changed"),
    ("focus", "zoom_focus_unverified"), ("crop", "route_person_cropped"),
    ("coverage", "route_coverage_gain_insufficient"), ("scale", "route_scale_gain_insufficient"),
    ("bad_margin", "invalid_framing_observation"), ("bad_origin", "zoom_subject_box_invalid"),
    ("home", "route_home_already_covers"), ("home_crop", "zoom_home_cropped"),
])
async def test_unproved_photo_keeps_the_original_and_never_claims_a_subject(settings, backend, case, reason, monkeypatch):
    photo, view = settings["photo"], settings["view"]
    if case not in ("drift", "frozen"):
        monkeypatch.setattr(panorama_optical_photo, "_same_view", lambda *_: True)
    if case == "unavailable":
        settings["observer"].dependencies.services = ServiceRegistry()
    elif case == "model":
        settings["model_id"] = "missing"
    elif case == "runtime":
        backend.detect.side_effect = RuntimeError("secret endpoint")
    elif case == "foreign_model":
        backend.detect.return_value = [replace(_detection(), model_id="other.detector")]
    elif case == "deadline":
        settings["deadline"] = time.monotonic() - 1
    elif case == "frozen":
        photo.comparison["image"] = photo.frame["image"].copy()
    elif case == "missing":
        settings["photo"] = replace(photo, comparison=None, candidate=photo.comparison)
    elif case == "gap":
        photo.comparison["received_monotonic"] += .5
        photo.comparison["capture_evidence"]["received_monotonic"] += .5
    elif case == "generation":
        photo.comparison["capture_evidence"]["generation"] += 1
    elif case == "foreign":
        photo.comparison["capture_evidence"]["capture_instance"] = "foreign"
    elif case == "drift":
        photo.comparison["image"] = np.roll(photo.comparison["image"], 95, axis=1)
    elif case == "target":
        backend.detect.return_value = [_detection(label="car")]
    elif case == "weak":
        backend.detect.return_value = [_detection(score=.4)]
    elif case == "outside":
        backend.detect.return_value = [_detection((.05, .05, .2, .2))]
    elif case == "second":
        backend.detect.side_effect = [[_detection()], []]
    elif case == "ambiguous":
        backend.detect.side_effect = [[_detection()], [_detection(), _detection((.4, .25, .8, .75), score=.61)]]
    elif case == "changed":
        backend.detect.side_effect = [[_detection((.1, .25, .6, .75))], [_detection((.4, .25, .9, .75))]]
    elif case == "focus":
        for frame in (photo.frame, photo.comparison):
            frame["image"][80:240, 120:360] = 120
    elif case == "crop":
        backend.detect.return_value = [_detection((.25, .005, .75, .75))]
    elif case == "coverage":
        settings["home"]["fraction"] = .9
    elif case == "scale":
        backend.detect.return_value = [_detection((.36, .25, .64, .75))]
    elif case == "bad_margin":
        view["error_pixels"] = float("nan")
    elif case == "bad_origin":
        settings["original_bbox01"] = [0, .4, .6, .1]
    elif case == "home":
        settings["home"]["safe_margin_pixels"] = 10
    elif case == "home_crop":
        settings["home"] = None
        view["safe_margin_pixels"] = -1
    result = await verify_optical_photo(**settings)
    assert result.details["reason"] == reason
    assert result.frame is photo.frame and not result.details["subject_visibility_verified"]
    assert "source_bbox01" not in result.details
    assert "secret" not in json.dumps(result.details, allow_nan=False)


async def test_partial_car_requires_sixty_percent_and_preserves_label(settings, backend):
    settings.update(subject="car", home={"safe_margin_pixels": -100, "fraction": .3})
    settings["view"].update(center_pixels=[40, 160], corners_pixels=[[-80, 80], [160, 80], [160, 240], [-80, 240]],
                            safe_margin_pixels=-83., safe_fraction=.62)
    backend.detect.return_value = [_detection((0, .25, 1/3, .75), label="car")]
    result = await verify_optical_photo(**settings)
    assert result.details["reason"] == ""
    assert result.details["partial_car"] and result.details["subject_visibility_verified"]
    settings["view"]["safe_fraction"] = .59
    result = await verify_optical_photo(**settings)
    assert result.details["reason"] == "route_car_cropped"
    assert backend.detect.call_count == 2


@pytest.mark.parametrize(("return_shift", "generation", "reason"), [
    (2, 1, ""), (23, 1, "zoom_view_unconfirmed"), (2, 2, "zoom_frame_unverified")])
async def test_free_point_compares_the_stopped_view_to_this_trip_and_cannot_promote_movement(
        settings, monkeypatch, images, return_shift, generation, reason):
    observer = settings["observer"]
    clock = Mock()
    clock.monotonic.return_value = 20.
    clock.time.side_effect = lambda: clock.monotonic() + 1000
    monkeypatch.setattr(panorama_zoom, "time", clock)
    monkeypatch.setattr(panorama_zoom, "_SAMPLE_INTERVAL_SECONDS", 0)

    def match(first, last):
        return dict(verified=True, overlap=.95,
                    displacement=abs(int(first[0, 0, 0]) - int(last[0, 0, 0])))

    monkeypatch.setattr(panorama_zoom, "_match", match)
    samples = []
    for index, shift in enumerate([0, 1, 30, 48, 68, 68, 68, 68, 68, 68, 68, return_shift], 1):
        image = images[0].copy()
        image[0, 0], image[-1, -1] = shift, index
        samples.append(_sample(image, index, received=20 + index / 10, generation=generation if index == 12 else 1))

    async def latest(*args, **kwargs):
        frame = samples.pop(0)
        clock.monotonic.return_value = frame.capture_evidence["received_monotonic"] + .01
        return frame

    observer.service.open.return_value = Mock(lease_id="secret-lease")
    observer.service.get_latest.side_effect = latest
    await observer.open()
    try:
        home = await observer.photo("home", stopped_at=19.9)
        observer.begin_outbound(point=True)
        await asyncio.wait_for(observer._observation, 1.)
        clock.monotonic.return_value = 20.99
        captured = await observer.photo("arrival", stopped_at=20.95, collect_pair=True)
        assert captured.details["first_displacement_seconds"] == pytest.approx(.19)
        assert captured.details["first_potential_seconds"] == pytest.approx(.39)
        assert captured.details["candidate_seconds"] == pytest.approx(.79)
        assert not captured.details["candidate_confirmed"] and captured.candidate is None
        assert captured.details["subject_visibility_verified"] is False
        assert captured.frame["capture_evidence"]["sequence"] == 10
        assert captured.comparison["capture_evidence"]["sequence"] == 11
        result = await verify_optical_photo(**{**settings, "photo": captured})
        assert result.details["subject_visibility_verified"] and result.frame is captured.frame
        assert home.frame["image"][0, 0, 0] == 0
        returned = await observer.photo("return", stopped_at=21.1)
        assert returned.details["reason"] == reason
        assert bool(returned.details.get("departure_view_confirmed")) == (not reason)
    finally:
        await observer.close()
    observer.service.release.assert_awaited_once_with("secret-lease")


async def test_missing_confirmation_keeps_the_guard_and_discards_transport_error(settings, monkeypatch, images):
    observer = settings["observer"]
    observer.service.open.return_value = Mock(lease_id="secret-lease")
    observer.service.get_latest.side_effect = [_sample(images[0], 1, received=20.1), RuntimeError("secret")]
    monkeypatch.setattr(panorama_zoom, "time", Mock(monotonic=lambda: 20.2, time=lambda: 1020.2))
    await observer.open()
    try:
        captured = await observer.photo("home", stopped_at=20., collect_pair=True)
        assert captured.frame is not None and captured.comparison is None
        result = await verify_optical_photo(**{**settings, "photo": captured, "home": None})
        assert not result.details["subject_visibility_verified"]
        assert result.details["reason"] == "zoom_capture_failed"
        assert "secret" not in repr(result.details)
    finally:
        await observer.close()


async def test_budget_exhausted_during_inference_does_not_attach_a_late_image(settings, monkeypatch):
    monkeypatch.setattr(panorama_optical_photo, "_same_view", lambda *_: True)
    started, cancelled = asyncio.Event(), asyncio.Event()

    async def delayed(**kwargs):
        started.set()
        try:
            await asyncio.Future()
        finally:
            cancelled.set()

    services = ServiceRegistry()
    services.register(panorama_optical_photo.DETECTOR_SERVICE, delayed)
    settings["observer"].dependencies.services = services
    settings["deadline"] = time.monotonic() + .2
    result = await verify_optical_photo(**settings)
    assert started.is_set() and cancelled.is_set()
    assert not result.details["subject_visibility_verified"] and result.details["reason"] == "zoom_photo_deadline"
    assert "source_bbox01" not in result.details
