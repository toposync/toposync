import asyncio
from dataclasses import replace

import pytest

from test_camera_area_occurrences import AREA, observation
from toposync.runtime.pipelines.runtime import Lifecycle
from toposync_ext_cameras.area_events import AreaOccurrenceRuntime
from toposync_ext_cameras.pipelines.frame_occurrence import FrameOccurrenceRuntime
from toposync_ext_cameras.pipelines.region_occurrence import RegionOccurrenceRuntime


def run(runtime, *packets):
    async def replay():
        return [value for packet in packets for value in await runtime.process_packet(packet, None)]
    return asyncio.run(replay())


def sample(timestamp, **kwargs):
    packet = observation(timestamp, **kwargs)
    packet.payload["subject"]["bbox01"] = [.1, .1, .5, .5]
    packet.payload["region_observation"] = {"geometry_key": "fixed", "classification": "inside"}
    return packet


@pytest.mark.parametrize(("runtime", "options", "descriptor"), [
    (FrameOccurrenceRuntime, {}, "frame_occurrence"),
    (RegionOccurrenceRuntime, {}, "region_occurrence"),
    (AreaOccurrenceRuntime, {"area": AREA}, "area_occurrence"),
])
def test_gap_interrupts_a_confirmed_visit_only_once(runtime, options, descriptor):
    detector = runtime({**options, "visit_continuity_seconds": 30, "categories": ["cat"]})
    first, lost, resumed = run(detector, sample(0), sample(1), sample(8))
    assert [p.lifecycle for p in (first, lost, resumed)] == [Lifecycle.OPEN, Lifecycle.UPDATE, Lifecycle.UPDATE]
    assert len({p.stream_id for p in (first, lost, resumed)}) == 1
    assert lost.payload[descriptor]["last_evidence_at"] == 1
    assert not lost.artifacts
    assert lost.payload["subject"]["observation_state"] == "interrupted"
    assert resumed.payload[descriptor]["observation_state"] == "observing"
    assert resumed.payload[descriptor]["duration_seconds"] is None
    assert resumed.payload[descriptor]["gap"] is True
    assert [p.payload["subject"]["visit_update_sequence"] for p in (first, lost, resumed)] == [1, 2, 3]


def test_confirmed_exit_always_starts_another_visit_even_with_same_track():
    detector = AreaOccurrenceRuntime({"area": AREA, "visit_continuity_seconds": 30, "mode": "entry"})
    a, b, c, d = run(detector, sample(0, x=3), sample(1), sample(2), sample(3, x=3),
                     sample(4), sample(5), sample(6, x=3))
    assert [p.lifecycle for p in (a, b, c, d)] == [Lifecycle.OPEN, Lifecycle.CLOSE] * 2
    assert a.stream_id == b.stream_id != c.stream_id == d.stream_id
    assert c.payload["area_occurrence"]["visits"]["count"] == 2
    assert not a.payload["subject"]["initial_inventory"]


def test_candidate_needs_continuous_confirmation_and_inconclusive_timeout_is_terminal(monkeypatch):
    clock = [0.0]
    monkeypatch.setattr("toposync_ext_cameras.area_events.time", type("Clock", (), {"monotonic": lambda: clock[0]}))
    detector = AreaOccurrenceRuntime({"area": AREA, "visit_continuity_seconds": 30})
    assert not run(detector, sample(0), sample(7))
    [first] = run(detector, sample(8))
    clock[0] = 6
    [interrupted] = asyncio.run(detector.on_idle(None))
    assert interrupted.lifecycle == Lifecycle.UPDATE
    assert not asyncio.run(detector.on_idle(None))
    clock[0] = 31
    [closed] = asyncio.run(detector.on_idle(None))
    assert closed.lifecycle == Lifecycle.CLOSE and closed.stream_id == first.stream_id
    assert closed.payload["area_occurrence"]["status"] == "inconclusive"
    assert closed.payload["area_occurrence"]["last_evidence_at"] == 8
    assert not asyncio.run(detector.on_idle(None))


def test_closed_segment_can_be_replaced_only_by_unique_stable_evidence():
    detector = FrameOccurrenceRuntime({"visit_continuity_seconds": 30, "categories": ["cat"]})
    end = replace(sample(2), lifecycle=Lifecycle.CLOSE, metadata={"vision_track_end_reason": "idle_timeout"})
    first, positive, lost = run(detector, sample(0), sample(1), sample(2), end)
    assert lost.lifecycle == Lifecycle.UPDATE
    new = sample(14, subject="new")
    new.payload.update(frame_tracks=["new"], tracklet_id="new")
    again = sample(15, subject="new")
    again.payload.update(frame_tracks=["new"], tracklet_id="new")
    assert not run(detector, new)
    [resumed] = run(detector, again)
    assert resumed.lifecycle == Lifecycle.UPDATE
    assert resumed.stream_id == positive.stream_id == first.stream_id
    assert resumed.payload["subject"]["gap"]
    assert not run(detector, end, sample(16))


@pytest.mark.parametrize(("same_view", "competing", "recover"), [
    (True, False, True), (True, True, False), (False, False, False),
])
def test_reconnection_requires_an_unambiguous_view_and_no_second_arrival(same_view, competing, recover):
    detector = FrameOccurrenceRuntime({"visit_continuity_seconds": 30, "categories": ["cat"]})

    def capture(t, previous=False):
        track = "old" if previous else "new"
        p = sample(t, subject=track, generation=0 if previous else 1)
        p.payload.pop("region_observation")
        p.payload.update(tracklet_id=track, frame_tracks=[track, "other"] if competing else [track])
        if same_view:
            p.payload["mapping"] = {"status": "mapped", "composition_id": "floor",
                                    "map_revision": "1", "calibrated_view_id": "fixed"}
        return p

    end = replace(capture(2, True), lifecycle=Lifecycle.CLOSE, metadata={"vision_track_end_reason": "capture_changed"})
    first, _, lost = run(detector, capture(0, True), capture(1, True), capture(2, True), end)
    assert lost.payload["subject"]["observation_state"] == "interrupted"
    next_observation, following = run(detector, capture(6), capture(7), capture(8))
    assert (next_observation.stream_id == first.stream_id) is recover
    assert next_observation.lifecycle == (Lifecycle.UPDATE if recover else Lifecycle.OPEN)
    assert following.stream_id == next_observation.stream_id
    assert following.payload["subject"].get("continuity_uncertain", False) is not recover


def test_separate_occupants_of_the_same_class_do_not_silence_one_another():
    detector = FrameOccurrenceRuntime({"visit_continuity_seconds": 30, "categories": ["cat"]})
    first, _ = run(detector, sample(0), sample(1), sample(2))
    missing = replace(sample(2), lifecycle=Lifecycle.CLOSE, metadata={"vision_track_end_reason": "idle_timeout"})
    second = [sample(t, subject="other") for t in (9, 10)]
    for packet in second:
        packet.payload["subject"]["bbox01"] = [.65, .1, .85, .7]
    lost, new = run(detector, missing, *second)
    assert lost.lifecycle == Lifecycle.UPDATE and new.lifecycle == Lifecycle.OPEN
    assert first.stream_id != new.stream_id
    assert not new.payload["subject"].get("continuity_uncertain")


def test_throttled_update_reports_the_last_real_positive_before_suspension():
    detector = FrameOccurrenceRuntime({"visit_continuity_seconds": 30, "categories": ["cat"],
                                       "minimum_duration_seconds": 0, "update_interval_seconds": 10})
    first, last, interrupted, resumed = run(detector, sample(0), sample(2), sample(9))
    assert last.payload["subject"]["observation_state"] == "observing"
    assert interrupted.payload["subject"]["observation_state"] == "interrupted"
    assert last.payload["frame_ts"] == interrupted.payload["frame_ts"] == 2
    assert len({event.packet_id for event in (first, last, interrupted, resumed)}) == 4
    assert resumed.stream_id == first.stream_id


def test_twenty_five_hours_of_regular_confirmations_do_not_restart_the_visit():
    detector = FrameOccurrenceRuntime({"visit_continuity_seconds": 60, "evidence_timeout_seconds": 60,
                                       "categories": ["cat"], "minimum_duration_seconds": 0})

    async def replay():
        [opening] = await detector.process_packet(sample(0), None)
        for second in range(30, 90_001, 30):
            [event] = await detector.process_packet(sample(second), None)
            assert event.lifecycle == Lifecycle.UPDATE and event.stream_id == opening.stream_id
            assert event.payload["frame_occurrence"]["duration_seconds"] == second
        assert len(detector.states) == 1
        assert not next(iter(detector.states.values())).last_packet.artifacts

    asyncio.run(replay())
