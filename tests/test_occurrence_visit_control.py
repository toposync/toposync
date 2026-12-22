"""State changes on an individual visit must never manufacture another observation."""
import asyncio
import sqlite3
from dataclasses import replace

import pytest
from pydantic import ValidationError

from test_activity_pipeline import dependencies, event, settings
from test_occurrences import contribution
from toposync.runtime.notifications.occurrences import OccurrenceConflict
from toposync.runtime.notifications.runtime import NotificationsRuntime
from toposync.runtime.pipelines.occurrence_sink import RecordOccurrenceRuntime
from toposync.runtime.pipelines.runtime import Lifecycle


FRONT = ("front", "front-main")
GARAGE = ("garage", "garage-main")


def visit(sequence, *, stamp=None, origin=FRONT, **changes):
    stamp = sequence if stamp is None else stamp
    return contribution(f"message-{sequence}", **{
        "lifecycle": "OPEN" if sequence == 1 else "UPDATE",
        "visit_update_sequence": sequence, "initial_inventory": False, "observation_state": "observing",
        "started_at": 1.0, "observed_at": float(stamp), "frame_sequence": stamp,
        "camera_id": origin[0], "source_id": origin[1], "evidence_id": f"frame-{stamp}",
        "origins": [FRONT, GARAGE], "active_origins": [origin], **changes,
    })


def interruption(sequence, stamp, **changes):
    return visit(sequence, stamp=stamp, observation_state="interrupted", reason="evidence_timeout",
                 gap=True, active_origins=[], **changes)


def read(store, identifier):
    return store.get(identifier, read_filter=lambda _: True)


def test_optional_visit_fields_preserve_legacy_receipts_and_origin_access():
    plain = contribution().model_dump(mode="json")
    assert not set(plain) & {"visit_update_sequence", "initial_inventory", "observation_state", "continuity_uncertain",
                             "origins", "active_origins"}
    for changes in (
        {"origins": [FRONT, ("elsewhere", "wide")]},
        {"active_origins": [("garage", "unknown")]},
        {"active_origins": [GARAGE, GARAGE]},
        {"origins": [("front", str(i)) for i in range(17)]},
        {"visit_update_sequence": True},
        {"visit_update_sequence": None},
        {"visit_update_sequence": 0},
        {"observation_state": "interrupted"},
    ):
        with pytest.raises(ValidationError):
            visit(1, **changes)


def test_camera_search_includes_prior_views_without_inventing_evidence(tmp_path):
    store = NotificationsRuntime(data_dir=tmp_path).occurrences
    saved = store.record(visit(1, origin=GARAGE), retention_seconds=60).document
    assert saved["access_scope"]["requires_composition_read"]
    assert saved["access_scope"]["camera_ids"] == ["front", "garage"]
    assert store.list(camera_id="front", read_filter=lambda item: not item["access_scope"]["requires_composition_read"]) == ([], None)
    [summary], _ = store.list(camera_id="front", read_filter=lambda _: True)
    assert summary["id"] == saved["id"]
    assert not store.list(camera_id="front", participant_id="entity-1", read_filter=lambda _: True)[0]
    assert not store.list(camera_id="front", observed_after=0, clock_domain="fixture-shared-clock",
                          read_filter=lambda _: True)[0]
    assert store.list(camera_id="garage", participant_id="entity-1", read_filter=lambda _: True)[0]


def test_interrupt_only_one_visit_even_with_late_admission_and_replayed_controls(tmp_path):
    store = NotificationsRuntime(data_dir=tmp_path).occurrences

    def send(value):
        return store.record(value, retention_seconds=60, admit_live_update=True, request_notice=True)

    control = interruption(2, 1)
    with pytest.raises(OccurrenceConflict, match="requires_open"):
        send(control)
    assert store.list(read_filter=lambda _: True) == ([], None)
    first = send(visit(1)).document
    other = send(visit(1, episode_id="second")).document
    result = send(control)
    assert not result.sample_admitted and not result.requested_delivery
    paused = result.document
    assert paused["observation_state"] == "interrupted" and paused["interruption_reason"] == "evidence_timeout"
    assert paused["duration_seconds"] is None and paused["last_observed_at"] == 1
    assert paused["evidence"] == first["evidence"] and paused["active_origins"] == []
    assert paused["coverage"]["gaps"] and paused["ended_at"] is None
    assert read(store, other["id"]) == other
    assert not send(control).changed
    assert not send(visit(3, stamp=1, gap=True)).changed
    assert not send(visit(3, stamp=2, replay=True)).changed
    assert read(store, first["id"]) == paused
    with pytest.raises(OccurrenceConflict, match="visit_changed"):
        send(interruption(3, 1, member_id="other"))
    with pytest.raises(OccurrenceConflict, match="scope_changed"):
        send(interruption(3, 1, scope={"camera_ids": ["front", "garage"]}))
    with pytest.raises(OccurrenceConflict, match="inventory_changed"):
        send(visit(3, initial_inventory=True))
    resumed = send(visit(4, stamp=8, origin=GARAGE, gap=True)).document
    assert resumed["id"] == first["id"] and resumed["observation_state"] == "observing"
    assert resumed["duration_seconds"] is None and resumed["duration_status"] == "interrupted"
    assert resumed["active_origins"] == [list(GARAGE)] and len(resumed["members"]) == 1
    assert not send(interruption(3, 1)).changed
    assert read(store, first["id"]) == resumed
    assert len(store.deliveries(first["id"])) == 1


@pytest.mark.parametrize("maximum", ["maximum_messages", "maximum_evidence"])
def test_truncated_visit_has_bounded_receipts_and_current_confirmation_until_exit(tmp_path, maximum):
    runtime = NotificationsRuntime(data_dir=tmp_path)
    store = runtime.occurrences
    setattr(store, maximum, 1)

    def send(value):
        return store.record(value, retention_seconds=60, request_notice=True)

    first = send(visit(1)).document
    identifier = first["id"]
    truncated = send(visit(2)).document
    assert truncated["coverage"]["samples_truncated"] and truncated["duration_status"] == "partial"
    for sequence in range(3, 8):
        change = send(visit(sequence))
        assert not change.sample_admitted and change.document["revision"] == truncated["revision"]
    [summary], _ = store.list(read_filter=lambda _: True)
    assert summary["last_observed_at"] == read(store, identifier)["last_observed_at"] == 7
    assert summary["visit_update_sequence"] == 7
    assert not send(visit(7)).changed
    with pytest.raises(OccurrenceConflict, match="changed"):
        send(visit(7, stamp=8))
    paused = send(interruption(8, 7)).document
    assert paused["last_observed_at"] == 7 and paused["observation_state"] == "interrupted"
    assert not send(interruption(8, 7)).changed
    resumed = send(visit(9, stamp=15, origin=GARAGE, gap=True))
    assert resumed.changed and not resumed.sample_admitted
    assert resumed.document["last_observed_at"] == 15 and resumed.document["observation_state"] == "observing"
    assert resumed.document["duration_status"] == "interrupted"
    closed = send(visit(10, stamp=15, origin=GARAGE, gap=True, lifecycle="CLOSE", reason="left_area"))
    assert closed.document["status"] == "CLOSE" and closed.document["ended_at"] == 15
    assert closed.document["evidence"] == first["evidence"] and closed.document["active_origins"] == []
    assert all(not row["evidence_id"] for row in store.revisions(identifier)[1:])
    assert len(store.deliveries(identifier)) == 1
    assert runtime.store._conn.execute("SELECT count(*) FROM occurrence_visit_cursor").fetchone()[0] == 0
    assert runtime.store._conn.execute("SELECT count(*) FROM occurrence_message").fetchone()[0] <= store.maximum_messages + 1
    assert not send(visit(11)).changed


@pytest.mark.parametrize("action", ["recover", "erase", "interrupt"])
def test_truncated_visit_cursor_follows_atomic_cleanup(tmp_path, action):
    runtime = NotificationsRuntime(data_dir=tmp_path)
    store = runtime.occurrences
    store.maximum_evidence = 1
    for i in range(1, 4):
        document = store.record(visit(i), retention_seconds=60).document
    identifier = document["id"]
    if action == "erase":
        store.erase(identifier, expected_revision=document["revision"])
        assert read(store, identifier) == {"id": identifier, "status": "deleted"}
        with pytest.raises(OccurrenceConflict, match="unavailable"):
            store.record(visit(4), retention_seconds=60, admit_live_update=True)
    else:
        if action == "interrupt":
            value = visit(1)
            assert store.interrupt(value.objective_id, value.kind, value.scope) == [identifier]
            paused = read(store, identifier)
            assert paused["observation_state"] == "interrupted" and paused["active_origins"] == []
            assert paused["last_observed_at"] == 3
        assert store.recover() == 1
        closed = read(store, identifier)
        assert closed["ended_at"] == 3 and closed["active_origins"] == []
        assert closed["close_reason"] == "runtime_restart" and closed["visit_update_sequence"] == 3
    assert runtime.store._conn.execute("SELECT count(*) FROM occurrence_visit_cursor").fetchone()[0] == 0


def test_failed_transaction_cannot_advance_the_visit_cursor(tmp_path):
    runtime = NotificationsRuntime(data_dir=tmp_path)
    store = runtime.occurrences
    first = store.record(visit(1), retention_seconds=60).document
    runtime.store._conn.execute("""CREATE TRIGGER fail_revision BEFORE INSERT ON occurrence_revision
        BEGIN SELECT RAISE(ABORT, 'synthetic disk error'); END""")
    with pytest.raises(sqlite3.DatabaseError, match="synthetic disk error"):
        store.record(interruption(2, 1), retention_seconds=60)
    assert read(store, first["id"]) == first
    runtime.store._conn.execute("DROP TRIGGER fail_revision")
    assert store.record(interruption(2, 1), retention_seconds=60).changed


@pytest.mark.parametrize("notice", ["simulated", "in_app"])
@pytest.mark.parametrize("restored,late,uncertain", [(True, False, False), (True, True, False),
                                                   (False, False, False), (False, True, True)])
def test_inventory_control_does_not_trigger_delivery_capture_or_enrichment(tmp_path, notice, restored, late, uncertain):
    async def scenario():
        runtime = NotificationsRuntime(data_dir=tmp_path)
        delivered = []
        runtime.on_live_notification = delivered.append
        base = visit(1)
        config = settings(scope=base.scope.model_dump(), notice=notice,
                          suppress_initial_inventory=restored, captures_enabled=True, enrich=True)
        services = dependencies(runtime)
        services.services.register("occurrences.enrichment_allowed", runtime.enrichment_allowed)
        services.services.register("occurrences.enrich", runtime.enrich_occurrence)
        sink = RecordOccurrenceRuntime(config, services)
        await sink.prepare(None)

        async def send(value):
            observation = value.model_dump(exclude={"objective_id", "title", "kind", "scope"})
            observation["continuity_uncertain"] = uncertain
            return await sink.process_packet(replace(event(), lifecycle=Lifecycle[value.lifecycle],
                payload={"activity_observation": observation}), None)

        try:
            assert not await send(interruption(2, 1, initial_inventory=True))
            assert runtime.occurrences.list(read_filter=lambda _: True) == ([], None)
            assert await send(visit(1, initial_inventory=True, lifecycle="UPDATE" if late else "OPEN"))
            counts = sink.capture_counts.copy()
            await runtime.mark_all_viewed()
            assert not await send(visit(2, stamp=1, initial_inventory=True, reason="origins_changed",
                                        active_origins=[FRONT, GARAGE]))
            assert not await send(interruption(3, 1, initial_inventory=True))
            assert sink.capture_counts == counts
            assert await send(visit(4, stamp=8, origin=GARAGE, gap=True, initial_inventory=True))
            [summary], _ = runtime.occurrences.list(read_filter=lambda _: True)
            assert summary["initial_inventory"] and summary["duration_status"] == "interrupted"
            assert len(read(runtime.occurrences, summary["id"])["evidence"]) == 2
            assert summary["continuity_uncertain"] is uncertain
            notify = not restored and not uncertain
            assert bool(summary.get("show_in_app")) == (notice == "in_app" and notify)
            assert len(runtime.occurrences.deliveries(summary["id"])) == int(notice == "simulated" and notify)
            assert len(delivered) == int(notice == "in_app" and notify)
            assert runtime.count_summary_sync()["unread_total"] == 0
        finally:
            await sink.shutdown()

    asyncio.run(scenario())
