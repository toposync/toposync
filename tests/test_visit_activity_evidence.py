"""Visit controls keep the last real capture even when a track or camera changes."""

import asyncio

import pytest

from test_activity_pipeline import dependencies, event, settings
from toposync.runtime.notifications import NotificationsRuntime
from toposync.runtime.notifications.occurrences import OccurrenceStore
from toposync.runtime.pipelines.occurrence_sink import RecordOccurrenceRuntime
from toposync.runtime.pipelines.runtime import Artifact, Lifecycle
from toposync_ext_vision.activity_evidence import ActivityEvidenceRuntime


def visit(sequence, stamp, *, camera="a", multiple=False, lifecycle=Lifecycle.UPDATE,
          interrupted=False, gap=False, reason="observed", active=None):
    raw = event(camera, stamp, lifecycle)
    payload = raw.payload
    fields = {
        "visit_update_sequence": sequence,
        "observation_state": "interrupted" if interrupted else "observing",
        "initial_inventory": True,
        "gap": interrupted or gap,
        "started_at": 1.0,
    }
    payload["subject"].update(**fields, lifecycle=lifecycle.value)
    if multiple:
        payload["entity_activity"].update(
            **fields, reason=reason, origins=[("a", "a"), ("b", "b")],
            active_origins=active if active is not None else [(camera, camera)],
        )
    else:
        payload.pop("association")
        payload.pop("entity_activity")
        payload["frame_occurrence"] = {**fields, "status": reason}
    return raw


def test_interruption_retains_last_capture_and_does_not_admit_a_visit():
    async def scenario():
        adapter = ActivityEvidenceRuntime()
        interruption = visit(2, 1, interrupted=True, reason="evidence_timeout").with_artifact(
            Artifact("activity_capture", b"not-an-image"))
        assert not await adapter.process_packet(interruption, None)
        [first] = await adapter.process_packet(visit(1, 1, lifecycle=Lifecycle.OPEN), None)
        replay = visit(5, 5)
        replay.metadata["replay"] = True
        assert not await adapter.process_packet(replay, None)
        [control] = await adapter.process_packet(interruption, None)
        first_sample = first.payload["activity_observation"]
        sample = control.payload["activity_observation"]
        assert sample["evidence_id"] == first_sample["evidence_id"]
        assert sample["message_id"] != first_sample["message_id"]
        assert sample["observation_state"] == "interrupted" and sample["gap"]
        assert sample["visit_update_sequence"] == 2 and sample["initial_inventory"]
        assert not control.artifacts
        assert control.payload["capture_evidence"] == first.payload["capture_evidence"]
        assert not await adapter.process_packet(visit(1, 1, lifecycle=Lifecycle.CLOSE), None)
        second = visit(3, 8, gap=True)
        second.payload["capture_evidence"].update(capture_instance="replacement", generation=2)
        second.payload["tracklet_id"] = "secondary"
        [resumed] = await adapter.process_packet(second, None)
        resumed_sample = resumed.payload["activity_observation"]
        assert resumed.lifecycle == Lifecycle.UPDATE
        for key in ("episode_id", "participant_id", "member_id"):
            assert resumed_sample[key] == first_sample[key]
        assert resumed_sample["capture_instance"] == "replacement"
        assert resumed_sample["capture_generation"] == 2
        assert resumed_sample["evidence_id"] != sample["evidence_id"]
        assert not await adapter.process_packet(interruption, None)
        assert len(adapter.members) == 1
    asyncio.run(scenario())


def test_camera_changes_keep_authoritative_origins_without_introducing_a_gap():
    async def scenario():
        adapter = ActivityEvidenceRuntime()
        first = visit(1, 1, multiple=True, lifecycle=Lifecycle.OPEN)
        second = visit(2, 2, camera="b", multiple=True, active=[("a", "a"), ("b", "b")])
        second.payload["association"].update(gap=True, position_error_metres=0.2)
        control = visit(3, 2, camera="b", multiple=True, reason="origins_changed")
        terminal = visit(4, 2, camera="b", multiple=True, lifecycle=Lifecycle.CLOSE, active=[], reason="left_area")
        assert not await adapter.process_packet(control, None)
        samples = []
        for packet in (first, second, control, terminal):
            [output] = await adapter.process_packet(packet, None)
            samples.append(output.payload["activity_observation"])
        assert {sample["member_id"] for sample in samples} == {"visit-1"}
        assert {sample["participant_id"] for sample in samples} == {"person-1"}
        assert all(not sample["gap"] for sample in samples)
        assert samples[1]["position_error_metres"] == 0.2
        assert samples[1]["origins"] == samples[1]["active_origins"] == [["a", "a"], ["b", "b"]]
        assert samples[2]["active_origins"] == [["b", "b"]]
        assert samples[3]["active_origins"] == []
        assert len({sample["message_id"] for sample in samples}) == 4
        assert len({sample["evidence_id"] for sample in samples}) == 2
        assert not adapter.members
    asyncio.run(scenario())


def test_visit_capacity_closes_once_without_inventing_a_sample():
    async def scenario():
        adapter = ActivityEvidenceRuntime({"maximum_active_members": 1})
        current = visit(1, 1, lifecycle=Lifecycle.OPEN, multiple=True)
        current.payload["entity_activity"]["scope"] = "garage"
        [first] = await adapter.process_packet(current, None)
        other = visit(1, 2, lifecycle=Lifecycle.OPEN)
        other.payload["subject"]["id"] = "visit-2"
        closed, admitted = await adapter.process_packet(other, None)
        sample = closed.payload["activity_observation"]
        assert closed.lifecycle == Lifecycle.CLOSE and admitted.lifecycle == Lifecycle.OPEN
        assert sample["visit_update_sequence"] == 2
        assert sample["evidence_id"] == first.payload["activity_observation"]["evidence_id"]
        assert sample["reason"] == "activity_capacity" and sample["gap"]
        assert closed.payload["entity_activity"]["scope"] == "garage"
        assert closed.payload["entity_activity"]["active_origins"] == []
        assert closed.payload["subject"]["visit_update_sequence"] == 2
        assert not await adapter.process_packet(visit(2, 1, lifecycle=Lifecycle.CLOSE, multiple=True), None)
    asyncio.run(scenario())


def test_late_uncertain_update_keeps_lifecycle_and_invalid_origins_are_rejected():
    async def scenario():
        adapter = ActivityEvidenceRuntime()
        current = visit(8, 3, multiple=True)
        current.payload["entity_activity"]["continuity_uncertain"] = True
        [output] = await adapter.process_packet(current, None)
        assert output.lifecycle == Lifecycle.UPDATE
        assert output.payload["activity_observation"]["continuity_uncertain"]
        invalid = visit(9, 4, multiple=True, active=["ab"])
        with pytest.raises(ValueError, match="Invalid visit origins"):
            await adapter.process_packet(invalid, None)
    asyncio.run(scenario())


@pytest.mark.parametrize("resume", [True, False])
def test_visit_control_projection_reaches_the_store_without_extra_evidence(tmp_path, resume):
    async def scenario():
        runtime = NotificationsRuntime(data_dir=tmp_path)
        sink = RecordOccurrenceRuntime(settings(), dependencies(runtime))
        adapter = ActivityEvidenceRuntime()
        await sink.prepare(None)
        values = [
            visit(1, 1, multiple=True, lifecycle=Lifecycle.OPEN),
            visit(2, 1, multiple=True, active=[], interrupted=True, reason="evidence_timeout"),
        ]
        if resume:
            values.extend([
                visit(3, 8, camera="b", multiple=True, gap=True),
                visit(4, 8, camera="b", multiple=True, gap=True, active=[], lifecycle=Lifecycle.CLOSE, reason="left_area"),
            ])
        else:
            values.append(visit(3, 1, multiple=True, active=[], interrupted=True,
                                lifecycle=Lifecycle.CLOSE, reason="evidence_gap"))
        try:
            for packet in values:
                [output] = await adapter.process_packet(packet, None)
                await sink.process_packet(output, None)
        finally:
            await sink.shutdown()
        identifier = OccurrenceStore.identifier("garage", "visit-1")
        result = runtime.occurrences.get(identifier, read_filter=lambda _: True)
        assert result["status"] == "CLOSE"
        assert result["duration_status"] == "interrupted" and result["duration_seconds"] is None
        assert result["last_observed_at"] == (8 if resume else 1)
        assert len(result["members"]) == 1
        assert len(result["evidence"]) == (2 if resume else 1)
        assert len(runtime.occurrences.deliveries(identifier)) == 1
    asyncio.run(scenario())
