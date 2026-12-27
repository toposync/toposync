"""Capture-bound replays with real tracker, velocity and stationary operators."""

import asyncio
import time
from dataclasses import replace

import numpy as np
import pytest

from toposync.runtime.pipelines.image_geometry import image_geometry
from toposync.runtime.pipelines.operators_core import StationaryEventRuntime
from toposync.runtime.pipelines.runtime import Artifact, Lifecycle, Packet
from toposync_ext_cameras.pipelines.postprocess import VelocityEstimationRuntime
from toposync_ext_vision.processing.tasks.tracking import VisionTrackRuntime


class Context:
    async def run_blocking(self, function, *args, concurrency_key, **kwargs):
        return function(*args, **kwargs)


def frame(index, timestamp, x, *, generation=1, left=0.2):
    evidence = dict(
        capture_instance="fixture", generation=generation, sequence=index, published_at=time.time()
    )
    detection = dict(
        label="person",
        score=0.94,
        bbox01=[left, 0.1, left + 0.12, 0.7],
        label_id=1,
        model_id="test",
        world_anchor={"x": x, "z": 2.0},
        metadata={
            "world_projection": dict(status="estimated", support_radius_m=0.05, extrapolated=False)
        },
    )
    return Packet.create(
        stream_id="main",
        payload={
            "source": {"device_id": "camera", "source_id": "main"},
            "camera_id": "camera",
            "media": {"ts": timestamp},
            "frame_ts": timestamp + 100,
            "capture_evidence": evidence,
            "vision": {"detections": [detection]},
            "mapping": dict(
                status="mapped", composition_id="map", calibrated_view_id="view", map_revision="1"
            ),
        },
        artifacts={
            "main": Artifact(
                "main",
                np.zeros((240, 320, 3), np.uint8),
                metadata={"image_geometry": image_geometry(320, 240, evidence)},
            )
        },
    )


def tracker(**options):
    return VisionTrackRuntime(
        {"default_interval_seconds": 0, "motion_reference": "world", **options}, None
    )


async def run(positions, *, rate=4, mutate=None, config=None):
    track = tracker()
    velocity = VelocityEstimationRuntime({"stopped_speed_threshold": 1 / 3.6})
    event = StationaryEventRuntime(
        {
            "evidence_source": "track_motion",
            "require_arrival": True,
            "merge_moving_gap_seconds": 15,
            **(config or {}),
        }
    )
    history, events = [], []
    for i, x in enumerate(positions):
        packet = frame(i + 1, i / rate, x)
        [tracked] = await track.process_packet(packet, Context())
        [measured] = await velocity.process_packet(tracked, None)
        history.append(measured)
        if mutate and mutate(i, measured):
            continue
        events.extend(await event.process_packet(measured, None))
    return history, events


def arrivals():
    return [i / 4 for i in range(9)] + [2.0] * 12


def opened(events):
    return [p for p in events if p.lifecycle == Lifecycle.OPEN]


def test_first_interval_and_single_dwell_with_media_time():
    history, events = asyncio.run(run(arrivals()))
    motion = [p.payload["track_motion"] for p in history]
    assert motion[9]["state"] == "possible_stop"
    assert motion[10]["state"] == "stopped"
    assert motion[10]["acceleration_mps2"] > 0
    assert history[9].payload["velocity"]["moving"]
    [first] = opened(events)
    assert first.payload["media"]["ts"] == 3.25
    assert first.payload["stationary_event"]["candidate_since"] == 2
    assert first.payload["stationary_event"]["stationary_seconds"] == 1.25


@pytest.mark.parametrize("rate", [2, 4, 8, 25])
@pytest.mark.parametrize("speed", [0.05, 0.15, 1])
def test_continuous_progress_never_opens(speed, rate):
    history, events = asyncio.run(run([i * speed / rate for i in range(8 * rate)], rate=rate))
    assert history[-1].payload["track_motion"]["state"] == "moving"
    assert not events


def test_pause_reversal_and_noise_without_arrival():
    for positions in (
        [0.0] * 10 + [0.30] + [0.0] * 12,
        [0.0] * 20,
        [*range(8), *range(8, 0, -1)],
        arrivals()[:11] + [2 + i * 0.25 for i in range(1, 8)],
    ):
        assert not asyncio.run(run(positions))[1]


@pytest.mark.parametrize(
    "adjustment", [[2.2] * 8, [2.3] + [2.0] * 8, [2.8] + [2.0] * 8, [1.97, 2.03] * 6]
)
def test_adjustment_does_not_duplicate_or_end_stop(adjustment):
    _, events = asyncio.run(run(arrivals() + adjustment))
    assert len(opened(events)) == 1
    assert all(p.lifecycle != Lifecycle.CLOSE for p in events)
    assert events[-1].payload["media"]["ts"] == (len(arrivals() + adjustment) - 1) / 4


def test_new_stop_within_merge_time_same_visit():
    _, events = asyncio.run(run(arrivals() + [2 + i / 4 for i in range(1, 13)] + [5.0] * 10))
    assert [p.lifecycle for p in events if p.lifecycle != Lifecycle.UPDATE] == [
        Lifecycle.OPEN,
        Lifecycle.CLOSE,
        Lifecycle.OPEN,
    ]
    assert len({p.payload["subject"]["id"] for p in events}) == 1
    assert [p.payload["stationary_event"]["lifecycle_sequence"] for p in opened(events)] == [1, 2]


@pytest.mark.parametrize(
    "bad", ["reference", "sequence", "subject_id", "tracklet_id", "observed_at"]
)
def test_invalid_summary_cannot_open(bad):
    def mutate(i, p):
        p.payload["track_motion"][bad] = "wrong"

    assert not asyncio.run(run(arrivals(), mutate=mutate))[1]


def test_area_clamps_elapsed_and_filtered_gap_resets():
    def mutate(i, p):
        if i < 12:
            return True
        p.payload["entered"] = 3.0

    _, events = asyncio.run(
        run(arrivals(), mutate=mutate, config={"observation_started_field": "payload.entered"})
    )
    assert opened(events)[0].payload["media"]["ts"] == 4.25
    assert not asyncio.run(run(arrivals()[:15], mutate=lambda i, p: i == 11))[1]


def test_image_geometry_suppressed_publication_and_camera_motion():
    async def check():
        track = tracker(motion_reference="image", default_interval_seconds=1)
        for i in range(5):
            packet = frame(i + 1, i / 4, 0)
            packet.payload.pop("mapping")
            if i == 4:
                packet.metadata["ptz_geometry_safe"] = False
            results = await track.process_packet(packet, Context())
            if i == 2:
                assert not results
                [summary] = track._event_assembler.frame_motion.values()
                assert summary["state"] == "stopped" and summary["reference"] == "image"
            if results:
                assert results[0].payload["track_motion"]["state"] == "unknown"
                assert "speed_mps" not in results[0].payload["track_motion"]
        assert not await track.process_packet(packet, Context())
        [end] = await track.process_packet(replace(packet, lifecycle=Lifecycle.CLOSE), Context())
        assert "track_motion" not in end.payload

    asyncio.run(check())


@pytest.mark.parametrize("backend", ["byte_world", "simple_iou_kalman", "norfair"])
def test_three_trackers_bind_raw_detections_and_discard_missing_measurements(backend):
    if backend == "norfair":
        pytest.importorskip("norfair")

    async def check():
        runtime = tracker(tracker_id=backend)
        for i in range(6):
            packet = frame(i + 1, i / 4, 0)
            [out] = await runtime.process_packet(packet, Context())
            assert "_motion_sample" not in str(out.payload)
        assert out.payload["track_motion"]["state"] == "stopped"
        packet = frame(7, 1.5, 0)
        packet.payload["vision"]["detections"] = []
        await runtime.process_packet(packet, Context())
        [out] = await runtime.process_packet(frame(8, 1.75, 0), Context())
        assert out.payload["track_motion"]["state"] == "unknown"

    asyncio.run(check())


def test_two_intervals_near_anchor_preserve_confirmed_stop():
    _, events = asyncio.run(run(arrivals() + [2.10, 2.20] + [2.2] * 7))
    assert len(opened(events)) == 1
    assert events[-1].lifecycle == Lifecycle.UPDATE
    assert all(p.lifecycle != Lifecycle.CLOSE for p in events)


def test_area_bound_and_excessive_uncertainty():
    def mutate(i, p):
        p.payload["track_motion"]["support_radius_m"] = 0.45

    assert not asyncio.run(run(arrivals(), mutate=mutate))[1]


def test_projection_and_epoch_reset_and_absent_detections():
    async def check():
        runtime = tracker()
        for i in range(5):
            [out] = await runtime.process_packet(frame(i + 1, i / 4, 0), Context())
        assert out.payload["track_motion"]["state"] == "stopped"
        for i, field in enumerate(["map_revision", "extrapolated", "missing", "ptz"], 6):
            packet = frame(i, i / 4, 0)
            if field == "map_revision":
                packet.payload["mapping"][field] = "2"
            if field == "extrapolated":
                packet.payload["vision"]["detections"][0]["metadata"]["world_projection"][field] = (
                    True
                )
            if field == "missing":
                packet.payload.pop("mapping")
            if field == "ptz":
                packet.metadata["ptz_geometry_safe"] = False
            [out] = await runtime.process_packet(packet, Context())
            assert out.payload["track_motion"]["state"] == "unknown"

    asyncio.run(check())


def test_off_does_not_forward_injected_summary():
    async def check():
        runtime = tracker(motion_reference="off")
        packet = frame(1, 1, 0)
        packet.payload["track_motion"] = {"state": "stopped"}
        [out] = await runtime.process_packet(packet, Context())
        assert "track_motion" not in out.payload

    asyncio.run(check())


def test_distance_requires_corroboration_and_arrival():
    assert not asyncio.run(run([0.0] * 8 + [0.8] + [0.0] * 12))[1]
    assert not asyncio.run(run([0.0] * 24))[1]
    assert len(opened(asyncio.run(run([0.0] * 8 + [0.8] * 12))[1])) == 1


def test_interruption_ends_once_without_creating_new_arrival():
    def mutate(i, p):
        if i == 15:
            p.payload.pop("track_motion")

    _, events = asyncio.run(run(arrivals() + [2.0] * 10, mutate=mutate))
    assert [p.lifecycle for p in events if p.lifecycle != Lifecycle.UPDATE] == [
        Lifecycle.OPEN,
        Lifecycle.CLOSE,
    ]


def test_unconfirmed_image_never_opens_metric_event():
    async def check():
        track = tracker(motion_reference="image")
        event = StationaryEventRuntime(
            {"evidence_source": "track_motion", "min_stationary_seconds": 0}
        )
        for i in range(10):
            [p] = await track.process_packet(frame(i + 1, i / 4, 0), Context())
            assert not await event.process_packet(p, Context())
        assert p.payload["track_motion"]["state"] == "stopped"

    asyncio.run(check())


def test_metric_motion_diagnostics():
    from toposync.runtime.pipelines.operators_core import _stationary_diagnostics

    for reference in ["off", "image", "world"]:
        upstream = {
            "upstream_nodes": [
                {
                    "operator_id": "vision.track",
                    "normalized_config": {"motion_reference": reference},
                }
            ]
        }
        assert bool(_stationary_diagnostics({"evidence_source": "track_motion"}, upstream)) == (
            reference != "world"
        )
        assert not _stationary_diagnostics({}, upstream)


def test_inspection_projects_only_current_public_motion_fields():
    from toposync_ext_vision.processing.inspection import InspectionTrackSamples
    from test_inspection_tracks import packet, track

    summary = {
        "reference": "world",
        "state": "moving",
        "speed_mps": 0.72,
        "acceleration_mps2": 0.34,
        "subject_id": "do-not-export",
    }
    visuals = InspectionTrackSamples().project(
        packet(), "main", [track()], {"track:1": "one"}, motion={"track:1": summary}, now=100.0
    )
    assert visuals[0]["properties"] == {"speed_mps": 0.72, "acceleration_mps2": 0.34}
    assert visuals[0]["state"] == "track_moving"
    assert "do-not-export" not in str(visuals)


@pytest.mark.parametrize("rate", [2, 3, 4, 8, 25])
@pytest.mark.parametrize("phase", [-1, 1])
def test_slow_walk_and_stationary_control_with_same_jitter(rate, phase):
    approach = [i / rate for i in range(2 * rate + 1)]
    for speed in (0.05, 0.0):
        tail = [2 + speed * i / rate + phase * (-1) ** i * 0.012 for i in range(1, 6 * rate + 1)]
        packets, events = asyncio.run(run(approach + tail, rate=rate))
        if speed:
            assert not events
            assert packets[-1].payload["track_motion"]["state"] == "moving"
        else:
            assert len(opened(events)) == 1
            assert packets[-1].payload["track_motion"]["state"] == "stopped"


def test_ordered_jitter_and_local_return_do_not_establish_arrival():
    for movement in ([-0.01, 0, 0.01], [0.1, 0.2, 0.1]):
        positions = [0.0] * 8 + movement + [0.0] * 12
        packets, events = asyncio.run(run(positions))
        assert not events
        assert packets[-1].payload["track_motion"]["state"] == "stopped"
    assert opened(asyncio.run(run([0.0] * 12, config={"require_arrival": False}))[1])


def test_short_arrival_requires_qualified_progress():
    points = [0, 0.10, 0.20] + [0.20] * 10
    assert len(opened(asyncio.run(run(points))[1])) == 1

    def remove_arrival(i, packet):
        packet.payload["track_motion"].pop("arrival_progress_at", None)

    assert not asyncio.run(run(points, mutate=remove_arrival))[1]


def test_speed_after_resuming_excludes_previous_rest():
    history, events = asyncio.run(run(arrivals() + [2.25, 2.50]))
    motion = history[-1].payload["track_motion"]
    assert motion["state"] == "moving"
    assert motion["speed_mps"] == pytest.approx(1.0)
    assert events[-1].lifecycle == Lifecycle.CLOSE


def test_gradual_local_adjustment_preserves_occurrence_and_excludes_moving_time():
    positions = arrivals() + [2.04, 2.08, 2.12, 2.16, 2.20] + [2.20] * 12
    _, events = asyncio.run(run(positions))
    assert len(opened(events)) == 1
    assert all(event.lifecycle != Lifecycle.CLOSE for event in events)
    assert events[-1].lifecycle == Lifecycle.UPDATE
    assert events[-1].payload["stationary_event"]["stationary_seconds"] <= 6.0


def test_image_drift_accumulates_across_short_intervals():
    async def replay():
        runtime = tracker(motion_reference="image")
        for i in range(33):
            packet = frame(i + 1, i / 4, 0, left=0.2 + i * 2 / 319)
            [out] = await runtime.process_packet(packet, Context())
            motion = out.payload["track_motion"]
            assert "speed_mps" not in motion
            if i >= 12:
                assert motion["state"] == "moving"

    asyncio.run(replay())


@pytest.mark.parametrize("destination", [[2.25, 2.5], [2 - i / 4 for i in range(1, 9)]])
def test_second_arrival_can_end_on_exit_or_return_to_initial_position(destination):
    _, events = asyncio.run(run(arrivals() + destination + [destination[-1]] * 10))
    assert [p.lifecycle for p in events if p.lifecycle != Lifecycle.UPDATE] == [
        Lifecycle.OPEN,
        Lifecycle.CLOSE,
        Lifecycle.OPEN,
    ]


@pytest.mark.parametrize("rate", [2, 4, 8, 25])
def test_noisy_slow_walk_then_real_stop(rate):
    walk = [0.05 * i / rate + (-1) ** i * 0.03 for i in range(8 * rate + 1)]
    history, events = asyncio.run(run(walk + [0.4] * (rate * 4), rate=rate))
    [start] = opened(events)
    assert start.payload["media"]["ts"] >= 9.25
    assert history[8 * rate].payload["track_motion"]["state"] == "moving"
    assert history[8 * rate + round(rate * 1.5)].payload["track_motion"]["state"] == "stopped"


def test_slow_noisy_progress_cannot_confirm_during_an_ambiguous_interval():
    # Short-window motion shrinks below the jitter envelope midway through a walk.
    walk = [0, 0.5, 1, 1.5, 2, 2.043, 2.069, 2.074, 2.086, 2.095]
    history, events = asyncio.run(run(walk, rate=2))
    assert not events
    assert history[-1].payload["track_motion"]["reason"] == "uncertain_drift"


@pytest.mark.parametrize("rate", [2, 4, 8, 25])
def test_first_quiet_interval_after_clear_approach(rate):
    positions = [i / rate for i in range(2 * rate + 1)] + [2.0] * (2 * rate)
    history, events = asyncio.run(run(positions, rate=rate))
    assert history[2 * rate + 1].payload["track_motion"]["state"] == "possible_stop"
    [start] = opened(events)
    assert 1.25 <= start.payload["media"]["ts"] - 2 < 1.25 + 1 / rate


def test_explicit_zero_merge_still_closes_after_configured_motion_time():
    _, events = asyncio.run(
        run(arrivals() + [2.04, 2.08, 2.12, 2.16, 2.20], config={"merge_moving_gap_seconds": 0})
    )
    assert events[-1].lifecycle == Lifecycle.CLOSE
    assert events[-1].payload["stationary_event"]["reason"] == "moving"
