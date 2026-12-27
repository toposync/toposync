"""A reoriented wide camera can offer a guard trial, never authorize one."""

import asyncio
import time
from types import SimpleNamespace
from unittest.mock import AsyncMock

import cv2
import numpy as np
import pytest

from toposync_ext_cameras import optical_guards
from toposync_ext_cameras.optical_guards import ObservedView

from test_camera_parking_optical import Scene, frame, vehicle


@pytest.fixture
def clock(monkeypatch):
    elapsed = SimpleNamespace(wall=0., monotonic=0.)
    monkeypatch.setattr(time, "time", lambda: 10000. + elapsed.wall)
    monkeypatch.setattr(optical_guards, "time", SimpleNamespace(
        time=time.time, monotonic=lambda: 500. + elapsed.monotonic))
    return elapsed


def test_live_guard_reuse_requires_current_stationary_frames_and_same_source(clock):
    view = sample(clock, None, 0)
    frame = dict(received_monotonic=501., capture_evidence=dict(capture_instance="camera", generation=1, sequence=2))
    reference = {"artifact_id": "one"}
    assert not view.confirms(reference, view.ray, 2, frame)
    view = sample(clock, view, 1)
    assert view.confirms(reference, view.ray, 2, frame)
    assert not view.confirms(reference, view.ray, 3, frame)
    assert not view.confirms(reference, [0., 1., 0.], 2, frame)
    assert not view.confirms({}, view.ray, 2, frame)
    for change in [dict(capture_instance="another"), dict(sequence=1), dict(generation=2)]:
        assert not view.confirms(reference, view.ray, 2, dict(frame, capture_evidence=frame["capture_evidence"] | change))
    clock.wall += 2
    assert not view.confirms(reference, view.ray, 2, frame)


def test_guard_proposal_uses_real_localization_and_two_minutes_of_distinct_fresh_samples(tmp_path, clock):
    async def scenario():
        scene = Scene(tmp_path)
        store = scene.service.parking
        regions = scene.runtime.regions
        options = dict(camera_id="one", source_id="wide", reference=regions[0].reference.model_dump(),
                       guard_ray=(0., 1., 0.))
        assert not store.temporary_guard(**options)

        async def observe(t, *, motion="stable"):
            clock.wall = clock.monotonic = t
            packet = frame(t, scene.image, vehicle())
            packet.payload["pan_tilt_zoom_state"]["motion_state"] = motion
            return await store.localize(packet=packet, geometry=packet.artifacts["main"].metadata["image_geometry"],
                                        regions=regions, continuity_id="pipeline")

        first = await observe(0)
        assert store.temporary_guard(**options) == {
            "status": "settling", "seconds": 0., "origin": "unknown", "ray": None, "epoch": None}
        # Keep the same independently supported test orientation as the first
        # real solve and advance only the input sample identities and clocks.
        scene.service.localize = AsyncMock(side_effect=lambda *args: {**first, "capture_evidence": args[-2]})
        for tick in range(1, 120):
            await observe(tick)
        clock.wall = clock.monotonic = 120
        assert store.temporary_guard(**options)["seconds"] == 119
        await observe(120)
        proposal = store.temporary_guard(**options)
        assert proposal["status"] == "ready" and proposal["origin"] == "unknown"
        assert proposal["seconds"] == 120 and proposal["epoch"] == 2
        assert proposal["ray"] == pytest.approx((1., 0., 0.), abs=1e-5)
        for other in ({"camera_id": "other"}, {"source_id": "other"}, {"guard_ray": proposal["ray"]},
                      {"guard_ray": [0, 0, 0]}, {"reference": {**options["reference"], "revision": 4}}):
            assert store.temporary_guard(**(options | other)) is None
        assert options["guard_ray"] == (0., 1., 0.)
        assert not store._observations
        clock.wall = clock.monotonic = 122
        assert store.temporary_guard(**options) is None
        await observe(122)
        assert store.temporary_guard(**options)["seconds"] == 0
        await observe(123, motion="settling")
        assert not store.temporary_guard(**options)
        await observe(124)
        assert store.temporary_guard(**options)["seconds"] == 0
        scene.service.localize = AsyncMock(return_value={"status": "unlocalized", "reason": "no_support"})
        with pytest.raises(ValueError, match="no_support"):
            await observe(125)
        assert store.temporary_guard(**options) is None
    asyncio.run(scenario())


def sample(clock, previous, t, *, instance="camera", generation=1, epoch=2, continuity_id="first",
           reference="one", angle=0., matches=32, monotonic=None, publication=None, sequence=None):
    clock.monotonic = t if monotonic is None else monotonic
    clock.wall = t
    return ObservedView.observe(previous, reference={"artifact_id": reference},
        continuity_id=continuity_id, timeout=1.25, located={
            "lens": {"width": 320, "height": 180, "fx": 270, "fy": 270, "cx": 160, "cy": 90},
            "rotation_matrix": cv2.Rodrigues(np.array([0., angle, 0.]))[0].tolist(),
            "motion_epoch": epoch, "analysis_width": 320, "validation_matches": matches,
            "validation_p95_pixels": 1., "inlier_fraction": .9,
            "capture_evidence": {"capture_instance": instance, "generation": generation,
                "sequence": sequence if sequence is not None else t + 1,
                "published_at": time.time() if publication is None else publication}})


@pytest.mark.parametrize("change", [
    {"instance": "other"}, {"generation": 2}, {"epoch": 3}, {"reference": "other"},
    {"continuity_id": "after_gap"}, {"angle": .02}, {"monotonic": 4.},
])
def test_new_evidence_window_cannot_retain_previous_seconds(clock, change):
    view = sample(clock, None, 0)
    view = sample(clock, view, 1)
    assert view.started != view.latest
    current = sample(clock, view, 2, **change)
    assert current.started == current.latest


def test_duplicate_capture_never_extends_freshness_and_partial_support_never_means_override(clock):
    view = sample(clock, None, 0)
    assert sample(clock, view, 1, sequence=1, publication=10000.) is view
    assert sample(clock, view, 1, matches=11) is None
    assert sample(clock, view, 2, publication=10000.) is None
    assert sample(clock, view, 2).started != view.started


def test_slow_drift_uses_a_fixed_anchor_and_both_clocks_must_span_the_full_interval(clock):
    view = sample(clock, None, 0)
    first = sample(clock, view, 1, angle=.005)
    assert first.started == view.started
    moved = sample(clock, first, 2, angle=.010)
    assert moved.started == moved.latest
    view = None
    for tick in range(121):
        view = sample(clock, view, tick, monotonic=tick * .9)
    result = view.temporary_guard({"artifact_id": "one"}, (0., 1., 0.))
    assert result["status"] == "settling" and result["seconds"] == pytest.approx(108)
    assert result["ray"] is None and result["epoch"] is None
