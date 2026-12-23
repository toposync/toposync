"""A single visit is timed across all the qualified views of one mapped area."""

import asyncio
import time
from dataclasses import replace
from types import SimpleNamespace

import pytest

from toposync.runtime.pipelines.runtime import Lifecycle
from toposync_ext_vision.entity_activity import EntityActivityRuntime
from test_vision_association_runtime import packet


def runtime(**options):
    return EntityActivityRuntime(
        {
            "scope": "garage",
            "visit_continuity_seconds": 30,
            "minimum_duration_seconds": 0,
            **options,
        }
    )


def sample(
    camera,
    timestamp,
    *,
    track=None,
    inside=True,
    closing=False,
    entity="bike",
    uncertainty=0,
    reason="local_track",
    revision="floor1",
    clock="clock",
    batch=None,
):
    observation = packet(camera, timestamp, track or camera)
    payload = observation.payload
    payload["capture_evidence"]["published_at"] = time.time()
    payload["source"]["clock_domain"] = clock
    payload["association"] = {
        "scope": "garage",
        "entity_id": entity,
        "reason": reason,
        "gap": reason == "transition",
        "clock_uncertainty_seconds": uncertainty,
    }
    if batch:
        identifier, index, size = batch
        payload["association"].update(
            batch_id=identifier, batch_index=index, batch_size=size, batch_seconds=0.1
        )
    payload["area_observation"] = {
        "inside": inside,
        "area": "Garage",
        "area_id": "bay",
        "revision": revision,
    }
    return replace(observation, lifecycle=Lifecycle.CLOSE if closing else Lifecycle.UPDATE)


def run(operator, *packets):
    async def scenario():
        return [event for item in packets for event in await operator.process_packet(item, None)]

    return asyncio.run(scenario())


def test_overlapping_views_combine_before_confirmation_and_count_only_once():
    events = run(
        runtime(minimum_duration_seconds=5),
        *[
            sample(camera, t)
            for t in range(6)
            for camera in "ab"
            if camera == "a" and t <= 3 or camera == "b" and t >= 2
        ],
    )
    assert [event.lifecycle for event in events] == [Lifecycle.OPEN]
    activity = events[0].payload["entity_activity"]
    assert activity["origins"] == [("a", "a"), ("b", "b")]
    assert activity["duration_seconds"] == 5
    assert activity["started_at"] == 0 and activity["last_evidence_at"] == 5
    assert not activity["gap"]


def test_view_loss_inside_a_shared_area_is_not_an_exit_or_a_second_arrival():
    events = run(
        runtime(),
        sample("a", 0),
        sample("b", 1, reason="overlap"),
        sample("a", 0, closing=True),
        sample("a", 2),  # Late update for the closed local segment.
        sample("b", 3),
        sample("a", 4, track="other", reason="overlap"),
    )
    assert [event.lifecycle for event in events] == [Lifecycle.OPEN] + [Lifecycle.UPDATE] * 4
    assert len({event.payload["subject"]["id"] for event in events}) == 1
    activities = [event.payload["entity_activity"] for event in events]
    assert [activity["visit_update_sequence"] for activity in activities] == list(range(1, 6))
    assert not any(activity["gap"] for activity in activities)
    assert activities[2]["reason"] == "origins_changed"
    assert activities[2]["active_origins"] == [("b", "b")]
    assert activities[2]["last_evidence_at"] == 1
    assert activities[-1]["origins"] == [("a", "a"), ("b", "b")]


@pytest.mark.parametrize("close_local", [False, True])
def test_unobserved_transition_preserves_confirmed_visit_and_marks_the_interruption(close_local):
    observations = [sample("a", 1)]
    if close_local:
        observations.append(sample("a", 1, closing=True))
    observations.append(sample("b", 8, reason="transition"))
    events = run(runtime(), *observations)
    assert [event.lifecycle for event in events] == [
        Lifecycle.OPEN,
        Lifecycle.UPDATE,
        Lifecycle.UPDATE,
    ]
    assert len({event.stream_id for event in events}) == 1
    assert [event.payload["subject"]["observation_state"] for event in events] == [
        "observing",
        "interrupted",
        "observing",
    ]
    assert events[1].payload["entity_activity"]["active_origins"] == []
    assert events[2].payload["entity_activity"]["gap"]
    assert events[2].payload["entity_activity"]["duration_seconds"] is None


def test_blind_handoff_below_timeout_breaks_a_candidate_and_cannot_prove_entry():
    observations = [sample("a", 1), sample("b", 3, reason="transition"), sample("b", 5)]
    events = run(runtime(minimum_duration_seconds=2), *observations)
    assert [event.payload["entity_activity"]["started_at"] for event in events] == [3]
    assert (
        run(
            runtime(visit_mode="entry"),
            sample("a", 1, inside=False),
            sample("b", 2, reason="transition"),
        )
        == []
    )


def test_area_exit_and_quick_return_are_distinct_even_with_same_association():
    events = run(
        runtime(visit_mode="entry"),
        sample("a", 0, inside=False),
        sample("b", 1, reason="overlap"),
        sample("b", 2, inside=False),
        sample("b", 3),
    )
    assert [event.lifecycle for event in events] == [
        Lifecycle.OPEN,
        Lifecycle.CLOSE,
        Lifecycle.OPEN,
    ]
    assert events[0].stream_id == events[1].stream_id != events[2].stream_id
    assert events[1].payload["entity_activity"]["reason"] == "left_area"
    assert not any(event.payload["subject"]["initial_inventory"] for event in events)


@pytest.mark.parametrize("reverse", [False, True])
@pytest.mark.parametrize("split", [False, True])
@pytest.mark.parametrize(("offset", "uncertainty"), [(0, 0), (0.04, 0.03)])
def test_contradictory_simultaneous_measurements_do_not_prove_exit(reverse, split, offset, uncertainty):
    batch = [
        sample("a", 2 + offset, uncertainty=uncertainty,
               batch=("first", 0, 1) if split else ("conflict", 0, 2)),
        sample("b", 2, inside=False, uncertainty=uncertainty,
               batch=("second", 0, 1) if split else ("conflict", 1, 2)),
    ]
    if reverse:
        batch.reverse()
    events = run(runtime(), sample("a", 1), *batch, sample("a", 3))
    assert sum(event.lifecycle == Lifecycle.OPEN for event in events) == 1
    assert not any(event.lifecycle == Lifecycle.CLOSE for event in events)
    assert len({event.stream_id for event in events}) == 1
    assert events[-1].payload["entity_activity"]["last_evidence_at"] == 3


@pytest.mark.parametrize("mode", ["presence", "entry"])
@pytest.mark.parametrize("split", [False, True])
@pytest.mark.parametrize("reverse", [False, True])
def test_conflicting_view_during_confirmation_cannot_erase_the_other_witness(mode, split, reverse):
    conflict = [
        sample("a", 2, inside=False, batch=("a", 0, 1) if split else ("both", 0, 2)),
        sample("b", 2, batch=("b", 0, 1) if split else ("both", 1, 2)),
    ]
    if reverse:
        conflict.reverse()
    [opened] = run(
        runtime(visit_mode=mode, minimum_duration_seconds=2),
        sample("a", 0, inside=False), sample("a", 1), sample("b", 1), *conflict, sample("b", 3),
    )
    assert opened.lifecycle == Lifecycle.OPEN
    assert opened.payload["entity_activity"]["started_at"] == 1
    assert opened.payload["entity_activity"]["duration_seconds"] == 2


def test_pending_exit_can_be_contradicted_while_recovering_an_interrupted_visit():
    events = run(
        runtime(),
        sample("a", 1),
        sample("a", 2, inside=None),
        sample("b", 3, inside=False, batch=("outside", 0, 1)),
        sample("c", 4, inside=None, batch=("uncertain", 0, 1)),
        sample("a", 3, batch=("inside", 0, 1)),
    )
    assert [event.lifecycle for event in events] == [Lifecycle.OPEN, Lifecycle.UPDATE, Lifecycle.UPDATE]
    assert events[-1].stream_id == events[0].stream_id
    assert events[-1].payload["entity_activity"]["reason"] == "resumed"


def test_only_a_measured_boundary_can_bridge_an_entry():
    boundary = sample("a", 2, inside=None)
    pathway = [sample("a", 1, inside=False), boundary, sample("a", 3)]
    assert not run(runtime(visit_mode="entry"), *pathway)
    boundary.payload["area_observation"]["at_boundary"] = True
    [entered] = run(runtime(visit_mode="entry"), *pathway)
    assert entered.lifecycle == Lifecycle.OPEN and entered.payload["entity_activity"]["started_at"] == 3


def test_ordered_return_is_a_new_visit_even_before_the_delivery_deadline():
    operator = runtime()
    [opened] = run(operator, sample("a", 1))
    assert not run(operator, sample("a", 2, inside=False, batch=("outside", 0, 1)))
    # The clocks do not overlap, even though the return was delivered almost immediately.
    closed, returned = run(operator, sample("b", 2.05, batch=("inside", 0, 1)))
    assert closed.lifecycle == Lifecycle.CLOSE and closed.stream_id == opened.stream_id
    assert closed.payload["entity_activity"]["reason"] == "left_area"
    assert closed.payload["entity_activity"]["last_evidence_at"] == 1
    assert returned.lifecycle == Lifecycle.OPEN and returned.stream_id != opened.stream_id


@pytest.mark.parametrize("close_track", [False, True])
def test_exit_deadline_survives_silence_and_local_track_end(monkeypatch, close_track):
    now = 100
    monkeypatch.setattr("toposync_ext_vision.entity_activity.time", SimpleNamespace(monotonic=lambda: now))
    operator = runtime()
    [opened] = run(operator, sample("a", 1))
    outside = sample("a", 2, inside=False, batch=("outside", 0, 1))
    assert not run(operator, outside)
    now += 0.12
    if close_track:
        assert not run(operator, outside.with_lifecycle(Lifecycle.CLOSE))
    # A different clock is not a witness. Duplicate measurements cannot postpone a decision.
    assert not run(
        operator,
        sample("b", 2, clock="other", batch=("invalid", 0, 1)),
        sample("c", 2, inside=False, batch=("again", 0, 1)),
    )
    assert not asyncio.run(operator.on_idle(None))
    now += 0.1
    [closed] = asyncio.run(operator.on_idle(None))
    assert closed.stream_id == opened.stream_id and closed.lifecycle == Lifecycle.CLOSE
    assert closed.payload["entity_activity"]["reason"] == "left_area"
    assert closed.payload["entity_activity"]["last_evidence_at"] == 1
    assert not asyncio.run(operator.on_idle(None))


def test_new_boundary_invalidates_pending_exit(monkeypatch):
    now = 100
    monkeypatch.setattr("toposync_ext_vision.entity_activity.time", SimpleNamespace(monotonic=lambda: now))
    operator = runtime()
    opened, retired, next_visit = run(
        operator,
        sample("a", 1),
        sample("a", 2, inside=False, batch=("outside", 0, 1)),
        sample("b", 3, revision="floor2"),
    )
    assert retired.stream_id == opened.stream_id != next_visit.stream_id
    assert retired.payload["entity_activity"]["reason"] == "area_changed"
    now += 1
    assert not asyncio.run(operator.on_idle(None))


def test_media_order_is_used_in_a_complete_batch_and_incomplete_data_cannot_prove_exit():
    operator = runtime(visit_mode="entry")
    entered = run(
        operator,
        sample("b", 2, batch=("entry", 1, 2), reason="overlap"),
        sample("a", 1, inside=False, batch=("entry", 0, 2)),
    )
    assert [event.lifecycle for event in entered] == [Lifecycle.OPEN]
    assert run(operator, sample("b", 3, inside=False, batch=("partial", 0, 2))) == []
    events = run(operator, sample("b", 4))
    assert events and all(event.lifecycle == Lifecycle.UPDATE for event in events)


def test_uncertainty_delays_confirmation_and_incompatible_evidence_cannot_close():
    operator = runtime(minimum_duration_seconds=2)
    assert not run(operator, sample("a", 1, uncertainty=0.1), sample("b", 3, uncertainty=0.1))
    [opening] = run(operator, sample("b", 4, uncertainty=0.1))
    assert opening.lifecycle == Lifecycle.OPEN
    assert not run(
        operator, sample("b", 3, inside=False), sample("b", 5, inside=False, clock="other")
    )
    [still_here] = run(operator, sample("b", 6))
    assert still_here.stream_id == opening.stream_id and still_here.lifecycle == Lifecycle.UPDATE


def test_area_revision_and_capacity_do_not_transfer_a_visit():
    operator = runtime(maximum_entities=1)
    first, terminal, next_visit = run(operator, sample("a", 1), sample("b", 2, revision="floor2"))
    assert terminal.lifecycle == Lifecycle.CLOSE and terminal.stream_id == first.stream_id
    assert terminal.payload["entity_activity"]["reason"] == "area_changed"
    assert first.stream_id != next_visit.stream_id
    evicted, other = run(operator, sample("b", 3, entity="other", revision="floor2", track="other"))
    assert evicted.lifecycle == Lifecycle.CLOSE and evicted.stream_id == next_visit.stream_id
    assert evicted.payload["entity_activity"]["reason"] == "capacity"
    assert other.lifecycle == Lifecycle.OPEN and len(operator.entities) == 1


def test_idle_interruption_can_resume_before_its_terminal_deadline(monkeypatch):
    operator = runtime()
    now = time.monotonic()
    with monkeypatch.context() as patch:
        patch.setattr(time, "monotonic", lambda: now)
        [opened] = run(operator, sample("a", 1))
        now += 7
        [interrupted] = asyncio.run(operator.on_idle(None))
        assert interrupted.payload["subject"]["observation_state"] == "interrupted"
        assert not asyncio.run(operator.on_idle(None))
        [resumed] = run(operator, sample("b", 8, reason="transition"))
        assert resumed.stream_id == opened.stream_id and resumed.lifecycle == Lifecycle.UPDATE
        now += 31
        expired = asyncio.run(operator.on_idle(None))
        assert [event.lifecycle for event in expired].count(Lifecycle.CLOSE) == 1
        assert not operator.entities


def test_a_reconciliation_deadline_does_not_mix_origin_history_or_reuse_a_visit():
    first, lost, restarted = run(runtime(), sample("a", 1), sample("b", 35, reason="transition"))
    assert first.stream_id == lost.stream_id != restarted.stream_id
    assert restarted.payload["subject"]["continuity_uncertain"]
    assert lost.lifecycle == Lifecycle.CLOSE and restarted.lifecycle == Lifecycle.OPEN
    assert lost.payload["entity_activity"]["origins"] == [("a", "a")]
    assert restarted.payload["entity_activity"]["origins"] == [("b", "b")]
    assert restarted.payload["entity_activity"]["active_origins"] == [("b", "b")]


def test_interruption_retains_exactly_the_origins_that_were_already_present():
    _, interrupted, resumed = run(runtime(), sample("a", 1), sample("b", 9, reason="transition"))
    assert interrupted.payload["entity_activity"]["origins"] == [("a", "a")]
    assert resumed.payload["entity_activity"]["origins"] == [("a", "a"), ("b", "b")]


def test_a_gap_resets_unconfirmed_origins_and_a_candidate_can_then_start_elsewhere():
    [confirmed] = run(
        runtime(minimum_duration_seconds=1),
        sample("a", 0),
        sample("b", 3, reason="transition"),
        sample("b", 4),
    )
    assert confirmed.payload["entity_activity"]["origins"] == [("b", "b")]


def test_unknown_geometry_in_one_view_does_not_break_the_other_view():
    events = run(
        runtime(), sample("a", 1), sample("b", 2), sample("b", 3, inside=None), sample("a", 4)
    )
    assert [event.lifecycle for event in events] == [Lifecycle.OPEN] + [Lifecycle.UPDATE] * 3
    assert events[2].payload["entity_activity"]["reason"] == "origins_changed"
    assert events[2].payload["entity_activity"]["active_origins"] == [("a", "a")]
    assert not any(event.payload["subject"]["gap"] for event in events)


def test_evicting_a_visit_cannot_allow_a_queued_packet_to_displace_the_next_visit():
    operator = runtime(maximum_entities=1)
    first, retired, other = run(operator, sample("a", 1), sample("b", 2, entity="other"))
    assert first.stream_id == retired.stream_id != other.stream_id
    assert run(operator, sample("a", 1)) == []
    [update] = run(operator, sample("b", 3, entity="other"))
    assert update.lifecycle == Lifecycle.UPDATE and update.stream_id == other.stream_id


def test_human_reassignment_does_not_keep_the_same_member_attached_to_two_visits():
    first, interrupted, reassigned = run(
        runtime(), sample("a", 1), sample("a", 2, entity="corrected", reason="human_correction")
    )
    assert interrupted.payload["entity_activity"]["active_origins"] == []
    assert interrupted.payload["subject"]["observation_state"] == "interrupted"
    assert first.stream_id == interrupted.stream_id != reassigned.stream_id
    assert reassigned.payload["entity_activity"]["entity_id"] == "corrected"


def test_old_geometry_cannot_restore_an_obsolete_boundary_for_other_entities():
    operator = runtime()
    start, closed, renewed = run(operator, sample("a", 5), sample("a", 10, revision="new"))
    assert start.stream_id == closed.stream_id != renewed.stream_id
    assert not run(operator, sample("b", 8, entity="another"))
    [still_here] = run(operator, sample("a", 11, revision="new"))
    assert still_here.stream_id == renewed.stream_id


def test_one_invalid_clock_does_not_discard_the_other_views_confirmation():
    operator = runtime()
    first, still_here = run(
        operator,
        sample("a", 1),
        sample("a", 2, uncertainty=None, batch=("partial", 0, 2)),
        sample("b", 2, batch=("partial", 1, 2)),
    )
    assert still_here.stream_id == first.stream_id
    assert still_here.payload["camera_id"] == "b" and not still_here.payload["subject"]["gap"]


def test_a_late_camera_does_not_suppress_a_witnessed_entry_or_restart_inventory():
    operator = runtime()
    events = run(
        operator,
        sample("a", 1),
        sample("a", 5),
        sample("a", 7),
        sample("a", 8, inside=False),
        sample("b", 9, reason="overlap"),
        sample("a", 10),
        sample("b", 11),
    )
    openings = [event for event in events if event.lifecycle == Lifecycle.OPEN]
    assert [event.payload["subject"]["initial_inventory"] for event in openings] == [True, False]
    assert all(event.stream_id == openings[-1].stream_id for event in events[-3:])


def test_uncertain_origin_survives_admission_but_not_an_observed_exit_and_return():
    operator = runtime(minimum_duration_seconds=1)
    opening, update, exit_event, returned = run(
        operator,
        sample("a", 1, reason="ambiguous_competitors"),
        sample("a", 2),
        sample("a", 3),
        sample("a", 4, inside=False),
        sample("a", 5),
        sample("a", 6),
    )
    assert opening.payload["entity_activity"]["reason"] == "continuity_uncertain"
    for event in (opening, update, exit_event):
        assert event.payload["entity_activity"]["continuity_uncertain"]
        assert event.payload["subject"]["continuity_uncertain"]
    assert not returned.payload["subject"]["continuity_uncertain"]
    assert returned.stream_id != opening.stream_id


def test_same_member_cannot_reverse_a_boundary_with_a_repeated_media_timestamp():
    operator = runtime()
    [opened] = run(operator, sample("a", 1))
    repeated = sample("a", 1, inside=False)
    repeated.payload["capture_evidence"]["sequence"] += 1
    assert not run(operator, repeated)
    [confirmed] = run(operator, sample("a", 3))
    assert confirmed.stream_id == opened.stream_id and confirmed.lifecycle == Lifecycle.UPDATE


def test_completed_segments_remain_bounded_and_partial_batches_are_discarded_on_shutdown():
    operator = runtime(maximum_entities=1)
    for sequence in range(1, 41):
        observed = sample("a", sequence, track=str(sequence))
        observed.payload["subject"].update(lifecycle_epoch="producer", lifecycle_sequence=sequence)
        events = run(operator, observed, observed.with_lifecycle(Lifecycle.CLOSE))
        assert events[-1].payload["subject"]["observation_state"] == "interrupted"
    assert len(operator.closed) == 1 and not operator.closed.capacity_reached
    assert len(operator.entities) == 1 and not operator._owners
    assert not run(operator, sample("a", 42, batch=("partial", 0, 2)))
    assert operator._batches
    asyncio.run(operator.shutdown())
    assert not operator._batches


@pytest.mark.parametrize("reverse", [False, True])
@pytest.mark.parametrize("failure", ["lost_view", "transition_with_witness"])
def test_a_simultaneous_positive_prevents_a_transient_global_gap(reverse, failure):
    camera = "a" if failure == "lost_view" else "c"
    if failure == "lost_view":
        simultaneous = [
            sample("a", 2, inside=None, batch=("views", 0, 2)),
            sample("b", 2, reason="overlap", batch=("views", 1, 2)),
        ]
    else:
        simultaneous = [
            sample("b", 2, reason="transition", batch=("views", 0, 2)),
            sample("c", 2, batch=("views", 1, 2)),
        ]
    if reverse:
        simultaneous.reverse()
    events = run(runtime(), sample(camera, 1), *simultaneous)
    assert len({event.stream_id for event in events}) == 1
    assert not any(event.payload["subject"]["gap"] for event in events)
