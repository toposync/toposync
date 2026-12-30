from __future__ import annotations

import asyncio
from dataclasses import replace
from types import SimpleNamespace

import numpy as np
import pytest

from toposync.runtime.pipelines import Artifact, Lifecycle, Packet
from toposync_ext_vision.processing.tasks import best_frame
from toposync_ext_vision.processing.tasks.best_frame import BestFrameRuntime


class Replay:
    def __init__(self):
        self.now = 100.0
        self.reasons = []
        self.series = {}

    def frame(
        self,
        seconds,
        sequence,
        score=0.5,
        *,
        source="A",
        lifecycle=Lifecycle.UPDATE,
        event=None,
        instance="capture",
        generation=1,
        priority=0,
    ):
        self.now = 100 + seconds
        capture = dict(
            capture_instance=instance,
            generation=generation,
            sequence=sequence,
            published_at=self.now,
        )
        payload = dict(
            frame_ts=self.now,
            media={"ts": self.now},
            camera_id=source,
            source_stream_id=source,
            capture_evidence=capture,
        )
        if event:
            payload.update(
                event_id=event,
                subject={
                    "id": event,
                    "type": "event",
                    "bbox01": [0, 0, 1, 1],
                    "lifecycle_epoch": "epoch",
                    "lifecycle_sequence": int(event),
                    "confidence": 0.87,
                },
            )
        pixels = np.full((32, 48, 3), sequence % 256, dtype=np.uint8)
        return Packet.create(
            stream_id=event or source,
            lifecycle=lifecycle,
            payload=payload,
            metadata={"quality": score, "priority": priority},
            artifacts={"main": Artifact("main", pixels)},
        )

    async def run_blocking(self, function, *args):
        return function(*args)

    def inspect(self, state, packet, *, reason=None, **kwargs):
        self.reasons.append((state, packet.packet_id, reason))

    def observe_telemetry_numeric(self, key, value, *, now_s):
        self.series.setdefault(key, []).append(value)

    def submit(self, runtime, *args, **kwargs):
        return asyncio.run(runtime.process_packet(self.frame(*args, **kwargs), self))

    def idle(self, runtime, seconds):
        self.now = 100 + seconds
        return asyncio.run(runtime.on_idle(self))


@pytest.fixture()
def replay(monkeypatch):
    replay = Replay()
    monkeypatch.setattr(
        best_frame, "time", SimpleNamespace(monotonic=lambda: replay.now, time=lambda: replay.now)
    )

    def evaluate(packet, config, previous_gray):
        artifact = packet.artifacts.get(config.input_artifact_name)
        score = packet.metadata["quality"] if artifact and not artifact.private else None
        return best_frame.QualityResult(
            quality=score,
            region="full",
            components={},
            gray=None,
            priority=packet.metadata["priority"],
            reason="image_unavailable" if score is None else "ok",
        )

    monkeypatch.setattr(best_frame, "evaluate_frame", evaluate)
    return replay


def test_first_inference_counts_against_cadence_and_idle_releases_the_original_frame(replay):
    runtime = BestFrameRuntime({"maximum_age_ms": 1500})
    first = replay.submit(runtime, 0, 1)[0]
    assert first.payload["best_frame"]["reason"] == "first"
    assert replay.submit(runtime, 0.1, 2, 0.4) == []
    best = replay.frame(0.2, 3, 0.9)
    assert asyncio.run(runtime.process_packet(best, replay)) == []
    best.artifacts["main"].data[:] = 0  # reusable decoder buffer
    assert replay.submit(runtime, 0.5, 4, 0.7) == []
    assert replay.idle(runtime, 0.99) == []
    assert runtime.read_timeout_s == pytest.approx(0.01)
    (winner,) = replay.idle(runtime, 1.0)
    assert winner.packet_id == best.packet_id and winner.payload["frame_ts"] == 100.2
    assert winner.payload["capture_evidence"] == best.payload["capture_evidence"]
    assert np.all(winner.artifacts["main"].data == 3)
    detail = winner.payload["best_frame"]
    assert detail["quality"] == 0.9 and detail["candidates"] == 3
    assert detail["wait_ms"] == pytest.approx(800)
    assert detail["age_ms"] == pytest.approx(800) and detail["age_basis"] == "source_publication"
    assert replay.idle(runtime, 3.0) == []
    assert replay.series["best_frame.selected_quality"] == [0.5, 0.9]
    assert sum(replay.series["best_frame.selected"]) == 2


def test_legacy_crop_change_does_not_release_candidate_from_other_view(replay):
    runtime = BestFrameRuntime({"emit_first": False, "maximum_age_ms": 1500})
    first = replay.frame(0, 1, 0.99)
    first.artifacts["main"].metadata["bbox01_total"] = [0, 0, 0.5, 1]
    assert not asyncio.run(runtime.process_packet(first, replay))
    second = replay.frame(1, 2, 0.1)
    second.artifacts["main"].metadata["bbox01_total"] = [0.5, 0, 1, 1]
    assert not asyncio.run(runtime.process_packet(second, replay))
    assert replay.idle(runtime, 2)[0].packet_id == second.packet_id


def test_equal_scores_prefer_newest_and_validated_motion_beats_hold(replay):
    runtime = BestFrameRuntime({"emit_first": False, "maximum_age_ms": 1500})
    assert not replay.submit(runtime, 0, 1, 0.99, priority=1)
    assert not replay.submit(runtime, 0.2, 2, 0.5, priority=2)
    assert not replay.submit(runtime, 0.5, 3, 0.5, priority=2)
    (previous,) = replay.submit(runtime, 1, 4, 0.95, priority=2)
    assert previous.payload["frame_ts"] == 100.5
    assert not replay.submit(runtime, 1.5, 5, 0.2)
    (following,) = replay.idle(runtime, 2)
    assert following.payload["frame_ts"] == 101
    assert following.payload["best_frame"]["candidates"] == 2


def test_busy_peer_flushes_due_source_without_mixing_their_images(replay):
    runtime = BestFrameRuntime({"strategy": "detections"})
    assert not replay.submit(runtime, 0, 1)
    assert not replay.submit(runtime, 0.3, 1, source="B")
    (old,) = replay.submit(runtime, 1.05, 2, 0.95, source="B")
    assert old.stream_id == "A"
    (new,) = replay.idle(runtime, 1.31)
    assert new.stream_id == "B" and new.payload["frame_ts"] == 101.05


@pytest.mark.parametrize("change", ["generation", "instance", "geometry", "moving", "epoch"])
def test_stream_invalidation_precedes_release_at_deadline(replay, change):
    runtime = BestFrameRuntime({"maximum_age_ms": 1500})
    assert replay.submit(runtime, 0, 1)
    assert not replay.submit(runtime, 0.1, 2, 0.98)
    packet = replay.frame(1, 3)
    if change in ("generation", "instance"):
        evidence = packet.payload["capture_evidence"]
        evidence.update(
            {
                change if change == "generation" else "capture_instance": 2
                if change == "generation"
                else "decoder-2"
            }
        )
    elif change == "geometry":
        packet.artifacts["main"].metadata["image_geometry"] = {"source_size": [640, 480]}
    else:
        packet.payload["pan_tilt_zoom_state"] = dict(
            geometry_safe=change != "moving",
            motion_state="moving" if change == "moving" else "stable",
            motion_epoch=2,
        )
    outputs = asyncio.run(runtime.process_packet(packet, replay))
    if change == "moving":
        assert not outputs
    else:
        assert [item.packet_id for item in outputs] == [packet.packet_id]
    assert not replay.idle(runtime, 2.1)


def test_late_frames_cannot_replace_the_winner_and_reconnect_does_not_reset_quota(replay):
    runtime = BestFrameRuntime({"maximum_age_ms": 1500})
    assert replay.submit(runtime, 0, 1)
    assert not replay.submit(runtime, 0.1, 2, generation=2)
    assert not replay.submit(runtime, 0.2, 2, 0.9, generation=2)
    assert not replay.submit(runtime, 0.3, 99, 1, generation=1)
    assert replay.idle(runtime, 1)[0].payload["frame_ts"] == 100.1


def test_unknown_and_expired_freshness_have_distinct_fallbacks(replay):
    runtime = BestFrameRuntime({"maximum_age_ms": 500})
    packet = replay.frame(0, 1)
    del packet.payload["capture_evidence"]
    (unknown,) = asyncio.run(runtime.process_packet(packet, replay))
    assert unknown.payload["best_frame"]["reason"] == "freshness_unknown"
    assert unknown.payload["best_frame"]["age_ms"] is None
    assert not asyncio.run(runtime.process_packet(packet, replay))
    assert not replay.submit(runtime, 0.2, 2)
    assert not replay.idle(runtime, 1)
    assert "outside_window" in [event[2] for event in replay.reasons]
    future = replay.frame(1.1, 3)
    future.payload["capture_evidence"]["published_at"] = 999
    assert not asyncio.run(runtime.process_packet(future, replay))
    assert replay.submit(runtime, 1.2, 4)


def test_close_never_forces_an_early_frame_or_defers_the_terminal(replay):
    runtime = BestFrameRuntime({"emit_first": False, "maximum_age_ms": 1500})
    replay.submit(runtime, 0, 1)
    (close,) = replay.submit(runtime, 0.5, 2, lifecycle=Lifecycle.CLOSE)
    assert close.lifecycle == Lifecycle.CLOSE
    assert not replay.idle(runtime, 1)
    replay.submit(runtime, 1.1, 1, generation=2)
    results = replay.submit(runtime, 2.1, 2, lifecycle=Lifecycle.CLOSE)
    assert [p.lifecycle for p in results] == [Lifecycle.UPDATE, Lifecycle.CLOSE]
    assert not replay.idle(runtime, 4)


def test_passage_improvements_follow_subject_not_tracklet_and_do_not_mutate_siblings(replay):
    runtime = BestFrameRuntime({"strategy": "passage"})
    chosen = []
    for index, score in enumerate([0.50, 0.53, 0.80, 0.70], 1):
        frame = replay.frame(
            index,
            index,
            score,
            event="1",
            lifecycle=Lifecycle.OPEN if index == 1 else Lifecycle.UPDATE,
        )
        frame.payload["tracklet_id"] = "fragment-" + str(index)
        frame.payload["stored_images"] = {
            "main": [{"rel_path": "old"}],
            "other": [{"rel_path": "ok"}],
        }
        frame = frame.with_artifact(Artifact("other", b"other")).with_artifact(
            replace(
                frame.artifacts["main"], reference="old", metadata={"stored_ts_ms": 1, "width": 48}
            )
        )
        (result,) = asyncio.run(runtime.process_packet(frame, replay))
        assert result.payload["subject"]["confidence"] == 0.87
        assert result.payload["stored_images"] == {"other": [{"rel_path": "ok"}]}
        assert result.artifacts["other"] == frame.artifacts["other"]
        assert result.packet_id == frame.packet_id and result.lifecycle == frame.lifecycle
        assert result.payload["best_frame"]["selected"] == ("main" in result.artifacts)
        if "main" in result.artifacts:
            chosen.append(index)
            assert result.artifacts["main"].reference is None
            assert result.artifacts["main"].metadata == {"width": 48}
        assert (
            frame.artifacts["main"].reference == "old" and "main" in frame.payload["stored_images"]
        )
        assert "best_frame" not in frame.payload
        (peer,) = replay.submit(runtime, index, index, 0.1, event="2", lifecycle=frame.lifecycle)
        assert ("main" in peer.artifacts) == (index == 1)
    assert chosen == [1, 3]
    (close,) = replay.submit(runtime, 5, 5, 1, event="1", lifecycle=Lifecycle.CLOSE)
    assert "main" not in close.artifacts and close.lifecycle == Lifecycle.CLOSE
    for life in (Lifecycle.OPEN, Lifecycle.UPDATE):
        (result,) = replay.submit(runtime, 6, 6, 1, event="1", lifecycle=life)
        assert "main" not in result.artifacts


def test_passage_abstains_after_clock_reset_and_after_state_loss(replay):
    runtime = BestFrameRuntime({"strategy": "passage"})
    assert replay.submit(runtime, 0, 1, event="1", lifecycle=Lifecycle.OPEN)[0].artifacts
    assert not replay.submit(runtime, -0.1, 2, 0.99, event="1")[0].artifacts
    assert not replay.submit(runtime, 1, 3, 1, event="1")[0].artifacts
    assert not replay.submit(runtime, 1.1, 4, 1, event="2")[0].artifacts
    assert replay.submit(runtime, 2, 5, event="2", lifecycle=Lifecycle.OPEN)[0].artifacts
    assert not replay.submit(runtime, 2000, 6, 1, event="2")[0].artifacts


def test_unavailable_first_photo_controls_and_unqualified_pose_preserve_events(replay):
    runtime = BestFrameRuntime({"strategy": "passage"})
    first = replay.frame(0, 1, event="1", lifecycle=Lifecycle.OPEN)
    first = first.with_artifact(replace(first.artifacts["main"], private=True))
    assert not asyncio.run(runtime.process_packet(first, replay))[0].artifacts
    assert replay.submit(runtime, 1, 2, event="1")[0].artifacts
    for index, reason in enumerate(("control", "ptz_unknown"), 3):
        packet = replay.frame(index, index, 0.99, event="1")
        if reason == "control":
            packet.payload["entity_activity"] = {"reason": "origins_changed"}
        else:
            packet.metadata["ptz_view_requires_qualification"] = True
        (result,) = asyncio.run(runtime.process_packet(packet, replay))
        assert not result.artifacts and result.payload["best_frame"]["reason"] == reason


def test_score_only_does_not_suppress_or_replace_any_inputs(replay):
    runtime = BestFrameRuntime({"policy": "score_only"})
    for index, lifecycle in enumerate(Lifecycle, 1):
        packet = replay.frame(index, index, lifecycle=lifecycle)
        if lifecycle == Lifecycle.UPDATE:
            packet.artifacts.clear()
        (result,) = asyncio.run(runtime.process_packet(packet, replay))
        assert result.artifacts is packet.artifacts and result.lifecycle == lifecycle
        assert result.payload["best_frame"]["selected"] is None
    assert not replay.idle(runtime, 10)


def test_no_oversized_snapshot_or_quota_reset_under_capacity_pressure(monkeypatch, replay):
    monkeypatch.setattr(best_frame, "_MAX_RETAINED_BYTES", 5000)
    monkeypatch.setattr(best_frame, "_MAX_SOURCES", 1)
    runtime = BestFrameRuntime({"maximum_age_ms": 1500})
    assert replay.submit(runtime, 0, 1)
    assert not replay.submit(runtime, 0.1, 1, source="B")
    assert not replay.submit(runtime, 0.2, 2)
    large = replay.frame(0.3, 3, 1).with_artifact(Artifact("secondary", b"x" * 4096))
    assert not asyncio.run(runtime.process_packet(large, replay))
    assert runtime._retained_bytes() <= 5000
    assert replay.idle(runtime, 1)[0].payload["frame_ts"] == 100.2
    assert "capacity" in [event[2] for event in replay.reasons]
    asyncio.run(runtime.shutdown())
    assert runtime._retained_bytes() == 0


def test_shutdown_during_evaluation_does_not_repopulate_the_buffer(replay):
    runtime = BestFrameRuntime({"emit_first": False, "maximum_age_ms": 1500})

    async def cancel(function, *args):
        await runtime.shutdown()
        return function(*args)

    replay.run_blocking = cancel
    assert not replay.submit(runtime, 0, 1)
    assert not replay.idle(runtime, 1.1)
    assert not runtime._windows


def test_deferred_inspection_tracks_the_released_input_both_on_idle_and_on_arrival(replay):
    runtime = BestFrameRuntime({"emit_first": False, "maximum_age_ms": 1500})
    first, second = replay.frame(0, 1), replay.frame(1, 2)
    reads = iter([(0, first), (1, second), (2, None)])
    emitted = []

    async def read(*, port, timeout_s):
        seconds, packet = next(reads)
        replay.now = 100 + seconds
        replay.inspection_filter_reason = None
        return packet

    async def emit(packet, *, port):
        emitted.append(packet.packet_id)

    replay.flow_limiter = None
    replay.is_cancelled = lambda: len(emitted) == 2
    replay.metrics = SimpleNamespace(
        record_completion=lambda: None, record_latency=lambda value: None
    )
    replay.read, replay.emit = read, emit
    asyncio.run(runtime.run(replay))
    passed = [packet_id for state, packet_id, _ in replay.reasons if state == "passed"]
    assert passed == emitted == [first.packet_id, second.packet_id]
    assert not any(state == "filtered" for state, *_ in replay.reasons)


def test_unknown_ptz_forwards_only_current_fresh_visual_and_never_keeps_old_pose(replay):
    runtime = BestFrameRuntime({"emit_first": False, "maximum_age_ms": 1500})
    assert not replay.submit(runtime, 0, 1, 0.99)
    for sequence, seconds, published, expected in [
        (2, 2, 100.1, "candidate_expired"),
        (3, 2.1, 102.1, "ptz_unknown"),
        (4, 2.2, 102.2, "throttled"),
    ]:
        packet = replay.frame(seconds, sequence)
        packet.metadata["ptz_view_requires_qualification"] = True
        packet.payload["capture_evidence"]["published_at"] = published
        output = asyncio.run(runtime.process_packet(packet, replay))
        if expected == "ptz_unknown":
            assert len(output) == 1 and output[0].packet_id == packet.packet_id
            assert output[0].payload["best_frame"]["reason"] == expected
            assert output[0].payload["best_frame"]["quality"] is None
        else:
            assert not output
            if expected == "candidate_expired":
                assert replay.reasons[-1][-1] == expected
    assert not replay.idle(runtime, 4)


def test_slow_evaluation_rechecks_pending_and_current_age_before_emitting(replay):
    runtime = BestFrameRuntime({"emit_first": False, "maximum_age_ms": 1500})
    assert not replay.submit(runtime, 0, 1)
    assert not replay.submit(runtime, 0.1, 2, 0.8)

    async def slow(function, *args):
        replay.now += 2
        return function(*args)

    replay.run_blocking = slow
    assert not replay.submit(runtime, 1, 3)
    assert not replay.idle(runtime, 4)
    assert [reason for _, _, reason in replay.reasons].count("candidate_expired") == 2


def test_missing_image_at_open_does_not_bind_an_unknown_clock_domain(replay):
    runtime = BestFrameRuntime({"strategy": "passage"})
    packet = replay.frame(0, 1, lifecycle=Lifecycle.OPEN, event="1")
    packet.artifacts.clear()
    packet.payload.pop("capture_evidence")
    assert not asyncio.run(runtime.process_packet(packet, replay))[0].artifacts
    assert replay.submit(runtime, 0.1, 2, event="1")[0].artifacts
    assert not replay.submit(runtime, 0.2, 3, 1, event="1", generation=2)[0].artifacts
    assert not replay.submit(runtime, 0.3, 4, 1, event="1")[0].artifacts


def test_terminal_without_source_details_releases_pending_memory(replay):
    runtime = BestFrameRuntime({"emit_first": False, "maximum_age_ms": 1500})
    assert not replay.submit(runtime, 0, 1)
    replay.now += 0.5
    close = Packet.create(stream_id="A", lifecycle=Lifecycle.CLOSE)
    (terminal,) = asyncio.run(runtime.process_packet(close, replay))
    assert terminal.lifecycle == Lifecycle.CLOSE
    assert not replay.idle(runtime, 1)
    assert runtime._retained_bytes() == 0


def test_subimage_and_buffer_views_are_retained_independently_within_byte_budget(
    monkeypatch, replay
):
    monkeypatch.setattr(best_frame, "_MAX_RETAINED_BYTES", 512)
    runtime = BestFrameRuntime({"emit_first": False, "maximum_age_ms": 1500})
    pixels = np.full((1024, 1024), 142, dtype=np.uint8)
    auxiliary = bytearray(b"data")
    packet = replay.frame(0, 1).with_artifact(Artifact("main", pixels[:16, :16]))
    packet = packet.with_artifact(Artifact("aux", memoryview(auxiliary)))
    assert not asyncio.run(runtime.process_packet(packet, replay))
    assert runtime._retained_bytes() == 260
    pixels[:] = 0
    auxiliary[:] = b"lost"
    (output,) = replay.idle(runtime, 1)
    assert output.artifacts["main"].data.base is None
    assert np.all(output.artifacts["main"].data == 142)
    assert bytes(output.artifacts["aux"].data) == b"data"


def test_passage_capacity_and_telemetry_failure_do_not_break_existing_subjects(monkeypatch, replay):
    def unavailable(*args, **kwargs):
        raise RuntimeError("telemetry is unavailable")

    replay.observe_telemetry_numeric = unavailable
    monkeypatch.setattr(best_frame, "_MAX_EVENTS", 1)
    runtime = BestFrameRuntime({"strategy": "passage"})
    assert replay.submit(runtime, 0, 1, event="1", lifecycle=Lifecycle.OPEN)[0].artifacts
    (refused,) = replay.submit(runtime, 0.1, 1, event="2", lifecycle=Lifecycle.OPEN)
    assert refused.lifecycle == Lifecycle.OPEN
    assert refused.payload["best_frame"]["reason"] == "capacity"
    assert not refused.artifacts
    assert replay.submit(runtime, 0.2, 2, 0.55, event="1")[0].artifacts
    assert (
        replay.submit(runtime, 0.3, 3, event="1", lifecycle=Lifecycle.CLOSE)[0].lifecycle
        == Lifecycle.CLOSE
    )
    assert not replay.submit(runtime, 0.4, 2, 1, event="2")[0].artifacts
    assert replay.submit(runtime, 0.5, 1, event="3", lifecycle=Lifecycle.OPEN)[0].artifacts


def test_newer_picture_can_replace_a_higher_score_that_would_expire_before_release(replay):
    runtime = BestFrameRuntime({"emit_first": False, "maximum_age_ms": 500})
    assert not replay.submit(runtime, 0, 1, 0.99)
    assert not replay.submit(runtime, 0.7, 2, 0.7)
    assert not replay.submit(runtime, 0.8, 3, 0.1)
    (result,) = replay.idle(runtime, 1)
    assert result.payload["frame_ts"] == 100.7
    assert result.payload["best_frame"]["candidates"] == 3


def test_default_visual_skips_pixels_and_copies_that_would_expire(replay, monkeypatch):
    runtime = BestFrameRuntime({})
    assert runtime.config.maximum_age_ms == 400
    snapshots = []
    original = best_frame._snapshot

    def count(packet, budget):
        snapshots.append(packet.payload["frame_ts"])
        return original(packet, budget)

    monkeypatch.setattr(best_frame, "_snapshot", count)
    assert replay.submit(runtime, 0, 1)
    for i in range(1, 6):
        assert not replay.submit(runtime, i / 10, i + 1, 1)
    assert not snapshots and runtime._retained_bytes() == 0
    assert len(replay.series["best_frame.evaluation_ms"]) == 1
    assert not replay.submit(runtime, 0.7, 7, 0.7)
    assert not replay.submit(runtime, 0.8, 8, 0.6)
    (winner,) = replay.idle(runtime, 1)
    assert winner.payload["frame_ts"] == 100.7
    assert snapshots == [100.7]
    assert len(replay.series["best_frame.evaluation_ms"]) == 3
    assert [reason for _, _, reason in replay.reasons].count("outside_window") == 5


def test_delayed_first_slot_does_not_slide_forever_on_sparse_input(replay):
    runtime = BestFrameRuntime({"emit_first": False})
    assert not replay.submit(runtime, 0, 1)
    assert not replay.idle(runtime, 1)
    (winner,) = replay.submit(runtime, 1.1, 2)
    assert winner.payload["frame_ts"] == 101.1
    assert not replay.submit(runtime, 1.2, 3)
    assert replay.submit(runtime, 2.2, 4)


def test_deadline_tracks_real_packet_age_even_when_capture_is_recent(replay, monkeypatch):
    runtime = BestFrameRuntime({"maximum_age_ms": 1500})
    replay.downstream_max_packet_age_ms = 1000
    born = {}

    def age(packet, **kwargs):
        return (replay.now - born[packet.packet_id]) * 1000

    monkeypatch.setattr(Packet, "age_ms", age)

    def submit(seconds, sequence, score, elapsed):
        frame = replay.frame(seconds, sequence, score)
        born[frame.packet_id] = replay.now - elapsed
        return asyncio.run(runtime.process_packet(frame, replay))

    assert submit(0, 1, 0.1, 0)
    # Capture freshness alone would allow both candidates. The first
    # packet would reach the detector at 1,010 ms, even before queueing.
    assert not submit(0.1, 2, 1, 0.11)
    assert not submit(0.5, 3, 0.5, 0)
    (winner,) = replay.idle(runtime, 1.0)
    assert winner.payload["frame_ts"] == 100.5
    assert not submit(1.2, 4, 1, 0)
    assert not replay.idle(runtime, 2.3)
    assert replay.reasons[-1][-1] == "candidate_expired"
    assert not submit(2.4, 5, 1, 0.96)
    assert submit(2.5, 6, 0.5, 0)
