"""A visit can span camera views, while each notice still belongs to one consumer."""

import asyncio
from types import SimpleNamespace

from fastapi import HTTPException
import pytest

from toposync.runtime.notifications.access import can_read_notification
from toposync.runtime.notifications.store import NotificationStore
from toposync.runtime.pipelines.execution import PipelineRuntimeDependencies
from toposync.runtime.pipelines.operators_sinks import NotifyRuntime, StoreImagesRuntime
from toposync.runtime.pipelines.runtime import Artifact, Lifecycle, Packet


CONTEXT = SimpleNamespace(pipeline_name="garage", node_id="notice")
SCOPE = {"camera_ids": ["a", "b"], "area_ids": ["garage"], "association_scope": "mapped"}


def observed(sequence, lifecycle=Lifecycle.UPDATE, *, camera="a", timestamp=0, visit="visit-one",
             clock="shared", reason="observed", gap=False, inventory=False, rule="presence"):
    interrupted = reason == "interrupted"
    origins = [["a", "main"]] if sequence == 1 else [["a", "main"], ["b", "main"]]
    return Packet.create(
        stream_id=f"video:{camera}",
        lifecycle=lifecycle,
        payload={
            "camera_id": camera,
            "frame_ts": timestamp,
            "subject": {
                "id": visit, "type": "event", "category": "bicycle", "started_ts": 0,
                "visit_update_sequence": sequence, "initial_inventory": inventory,
                "observation_state": "interrupted" if interrupted else "observing",
                "duration_seconds": None if interrupted or gap else timestamp, "gap": interrupted or gap,
            },
            # A projected demand does not necessarily expose the source, media or correlation.
            "activity_observation": {"clock_domain": clock, "episode_id": visit},
            "entity_activity": {
                "scope": "mapped", "origins": origins, "reason": reason,
                "active_origins": [] if interrupted else [[camera, "main"]],
            },
        },
        metadata={"notification_consumer": ["owner", "automatic:" + rule, "automatic." + rule]},
    )


def configured(tmp_path, **config):
    store = NotificationStore(tmp_path / "notifications.sqlite3")
    changes = []

    async def upsert(**values):
        ephemeral = values.pop("ephemeral_image", None)
        record, operation = store.upsert_for_delivery(**values)
        changes.append((record, operation, ephemeral))

    sink = NotifyRuntime(
        {"dedupe_by_occurrence": True, "dedupe_key_template": "{{camera_id}}", "visit_scope": SCOPE,
         "update_interval_seconds": 60, **config},
        PipelineRuntimeDependencies(notifications_upsert=upsert),
    )
    return sink, store, changes


def test_shared_visit_survives_handoffs_and_keeps_all_camera_permissions_from_open(tmp_path):
    async def scenario():
        sink, store, changes = configured(tmp_path)
        start = observed(1, Lifecycle.OPEN)
        await sink.process_packet(start, CONTEXT)
        first = changes[0][0]
        assert first.payload["access_scope"] == {
            "camera_ids": ["a", "b"], "area_ids": ["garage"], "complete": True,
            "requires_composition_read": True,
        }

        def authorize(*, resource_selector=None, **_):
            if resource_selector == "b":
                raise HTTPException(403)
            return SimpleNamespace(role="member", bypass=False)

        assert not can_read_notification(
            SimpleNamespace(authorize=authorize), SimpleNamespace(agent_full=False), first.payload
        )
        await sink.process_packet(observed(2, camera="b", timestamp=3), CONTEXT)
        assert changes[-1][0].payload["event"]["ts"] == 3
        await sink.process_packet(observed(3, camera="b", timestamp=3, reason="origins_changed"), CONTEXT)
        changed = changes[-1][0].payload
        assert changed["data"]["entity_activity"]["active_origins"] == [["b", "main"]]
        assert changed["event"]["duration_seconds"] == 3
        await sink.process_packet(observed(4, camera="a", timestamp=5), CONTEXT)
        await sink.process_packet(observed(5, Lifecycle.CLOSE, camera="b", timestamp=5), CONTEXT)
        records = store.list(limit=10)[0]
        assert [record.id for record in records] == [first.id]
        assert records[0].payload["event"]["duration_seconds"] == 5
        assert records[0].payload["status"] == "closed"
        assert [operation for _, operation, _ in changes].count("insert") == 1
        assert not sink._state

        for rule, visit in (("presence", "visit-two"), ("another", "visit-one")):
            await sink.process_packet(observed(1, Lifecycle.OPEN, rule=rule, visit=visit), CONTEXT)
        await sink.shutdown()
        assert len(store.list(limit=10)[0]) == 3

    asyncio.run(scenario())


def test_interruption_without_image_survives_throttle_retries_and_resume(tmp_path):
    async def scenario():
        sink, store, changes = configured(tmp_path, include_ephemeral_image=True)
        paused = observed(2, reason="interrupted", timestamp=7).with_artifact(
            Artifact(name="main", data=b"retained", reference="private.jpg")
        )
        paused.payload["stored_images"] = {"main": [{"rel_path": "private.jpg"}]}
        paused.payload["world"] = {"x": 4, "z": 2}
        await sink.process_packet(paused, CONTEXT)
        assert not changes and not sink._state
        assert await StoreImagesRuntime({}, PipelineRuntimeDependencies()).process_packet(paused, CONTEXT) == [paused]
        await sink.process_packet(observed(1, Lifecycle.OPEN), CONTEXT)
        await sink.process_packet(paused, CONTEXT)
        record, operation, ephemeral = changes[-1]
        assert operation == "update"
        assert record.image_path is None and ephemeral is None
        assert not record.payload["trail"] and not record.payload["artifacts"] and not record.payload["stored_images"]
        assert "stored_images" not in record.payload["data"]
        assert record.payload["event"]["observation_state"] == "interrupted"
        assert record.payload["event"]["ts"] == 0
        assert record.payload["event"]["duration_seconds"] is None
        stale = observed(3, camera="b", timestamp=0, gap=True)
        replay = observed(4, camera="b", timestamp=6, gap=True)
        replay.payload["activity_observation"]["replay"] = True
        await sink.process_packet(stale, CONTEXT)
        await sink.process_packet(replay, CONTEXT)
        assert len(changes) == 2
        resumed = observed(3, camera="b", timestamp=7, gap=True)
        for packet in [resumed, paused, resumed]:
            await sink.process_packet(packet, CONTEXT)
        assert len(changes) == 3
        await sink.shutdown()
        [record] = store.list(limit=10)[0]
        assert record.payload["event"] == {
            "started_ts": 0, "ts": 7, "duration_seconds": None, "observation_state": "observing",
            "duration_status": "interrupted", "gap": True, "time_basis": "media",
        }
        assert record.payload["status"] == "closed"

    asyncio.run(scenario())


def test_revocation_after_projection_cannot_advance_shutdown_evidence(tmp_path):
    async def scenario():
        sink, store, _ = configured(tmp_path)
        await sink.process_packet(observed(1, Lifecycle.OPEN), CONTEXT)
        queued = observed(2, camera="b", timestamp=9)
        queued.metadata["notification_demand_id"] = "revoked"
        await sink.process_packet(queued, CONTEXT)
        await sink.shutdown()
        [record] = store.list(limit=10)[0]
        assert record.payload["event"]["ts"] == 0
        assert record.payload["data"]["camera_id"] == "a"

    asyncio.run(scenario())


@pytest.mark.parametrize("clock", [None, "other"])
def test_camera_handoff_cannot_create_time_between_incomparable_clocks(tmp_path, clock):
    async def scenario():
        sink, _, changes = configured(tmp_path)
        await sink.process_packet(observed(1, Lifecycle.OPEN), CONTEXT)
        await sink.process_packet(observed(2, Lifecycle.CLOSE, camera="b", timestamp=100, clock=clock), CONTEXT)
        assert changes[-1][0].payload["event"]["duration_seconds"] is None
        assert changes[-1][0].payload["event"]["duration_status"] == "clock_changed"

    asyncio.run(scenario())


def test_unknown_scope_invalid_origin_and_recovered_inventory_cannot_open_notice(tmp_path):
    async def scenario():
        sink, _, changes = configured(tmp_path, suppress_initial_inventory=True)
        wrong_camera = observed(1, Lifecycle.OPEN, camera="c")
        wrong_origin = observed(1, Lifecycle.OPEN)
        wrong_origin.payload["entity_activity"]["active_origins"] = [["private", "side"]]
        wrong_scope = observed(1, Lifecycle.OPEN)
        wrong_scope.payload["entity_activity"]["scope"] = "other"
        for packet in (wrong_camera, wrong_origin, wrong_scope, observed(1, Lifecycle.OPEN, inventory=True),
                       observed(2, inventory=True), observed(3), observed(4, Lifecycle.CLOSE)):
            await sink.process_packet(packet, CONTEXT)
        await sink.shutdown()
        assert not changes
        unprepared, _, changes = configured(tmp_path, visit_scope=None)
        await unprepared.process_packet(observed(1, Lifecycle.OPEN), CONTEXT)
        assert not changes

    asyncio.run(scenario())


def test_ambiguous_handoff_suppresses_notice_even_on_a_new_rule(tmp_path):
    async def scenario():
        sink, _, changes = configured(tmp_path)
        ambiguous = observed(1, Lifecycle.OPEN, inventory=True, reason="continuity_uncertain")
        delayed = observed(2, Lifecycle.OPEN, inventory=True)
        delayed.payload["subject"]["continuity_uncertain"] = True
        for packet in (ambiguous, delayed, observed(3, inventory=True), observed(4, Lifecycle.CLOSE)):
            await sink.process_packet(packet, CONTEXT)
        assert not changes
        await sink.process_packet(observed(1, Lifecycle.OPEN, inventory=True, visit="another"), CONTEXT)
        assert len(changes) == 1

    asyncio.run(scenario())


def test_single_view_reconnection_is_one_visit_and_legitimate_return_opens_another(tmp_path):
    async def scenario():
        sink, store, changes = configured(tmp_path, visit_scope=None)
        for sequence, lifecycle, gap, reason in ((1, Lifecycle.OPEN, False, "observed"),
                                                 (2, Lifecycle.UPDATE, True, "interrupted"),
                                                 (3, Lifecycle.UPDATE, True, "observed"),
                                                 (4, Lifecycle.CLOSE, True, "left_area"),
                                                 (1, Lifecycle.OPEN, False, "observed")):
            returning = bool(changes and changes[-1][0].payload["status"] == "closed")
            packet = observed(sequence, lifecycle, timestamp=sequence, gap=gap, reason=reason,
                              visit="return" if returning else "original")
            packet.payload.pop("entity_activity")
            packet.payload["source"] = {"source_id": "main", "clock_domain": "shared"}
            packet.payload["capture_evidence"] = {"capture_instance": "first" if sequence < 3 else "next"}
            await sink.process_packet(packet, CONTEXT)
        await sink.shutdown()
        records = store.list(limit=10)[0]
        assert len(records) == 2
        assert {r.payload["event"]["duration_status"] for r in records} == {"interrupted", "observed"}
        assert [operation for _, operation, _ in changes].count("insert") == 2

    asyncio.run(scenario())


def test_projected_entity_updates_one_notice_and_only_a_real_return_rings_again(tmp_path):
    from test_entity_visit_continuity import runtime, sample
    from toposync.runtime.notifications import NotificationsRuntime
    from toposync.runtime.pipelines.demands import DemandRequest, ResourceDemand, ResourceDemandRegistry
    from toposync_ext_vision.activity_evidence import ActivityEvidenceRuntime

    async def scenario():
        notices = NotificationsRuntime(data_dir=tmp_path)
        alerts = []
        notices.on_live_notification = alerts.append

        async def upsert(**values):
            return await notices.upsert(live_pipeline=True, **values)

        registry = ResourceDemandRegistry(lambda *_: True, compiler=None)
        selected = ["subject", "camera_id", "entity_activity", "activity_observation"]
        request = DemandRequest(
            consumer_id="automatic:presence", purpose="automatic", result_key="automatic.presence",
            contract={"version": 1, "payload_keys": selected}, production_revision="a" * 64,
            payload_keys=selected,
        )
        config = {"dedupe_by_occurrence": True, "visit_scope": {
            "camera_ids": ["a", "b"], "area_ids": ["bay"], "association_scope": "garage",
        }}
        registry.demands["notice"] = ResourceDemand(
            "notice", "owner", request, registry.clock() + 10,
            consequence={"operator": "core.notify", "config": config},
        )
        sink = NotifyRuntime(config, PipelineRuntimeDependencies(
            notifications_upsert=upsert, demand_registry=registry,
        ))
        activity = runtime()
        evidence = ActivityEvidenceRuntime()

        async def deliver(packet):
            for event in await activity.process_packet(packet, None):
                for output in await evidence.process_packet(event, None):
                    projected = registry.project("notice", output)
                    assert projected
                    await sink.process_packet(projected, CONTEXT)

        await deliver(sample("a", 0))
        await deliver(sample("b", 1, reason="overlap"))
        await deliver(sample("a", 0, closing=True))
        await deliver(sample("b", 8))
        await deliver(sample("a", 9, track="return", reason="overlap"))
        await deliver(sample("a", 10, track="return", inside=False))
        [record] = notices.store.list(limit=10)[0]
        assert alerts == [record.id]
        assert record.payload["status"] == "closed"
        assert record.payload["event"]["duration_status"] == "interrupted"
        assert record.payload["event"]["ts"] == 9
        assert record.payload["data"]["entity_activity"]["origins"] == [["a", "a"], ["b", "b"]]
        assert record.payload["access_scope"]["camera_ids"] == ["a", "b"]
        await deliver(sample("a", 11, track="return"))
        await sink.shutdown()
        assert len(set(alerts)) == len(alerts) == len(notices.store.list(limit=10)[0]) == 2

    asyncio.run(scenario())
