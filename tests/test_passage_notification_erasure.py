import asyncio
import json
import time
from types import SimpleNamespace

import pytest

from test_auth_local import _create_client, _setup_owner
from test_notification_authorization import stream_request
from toposync.runtime.notifications import NotificationsRuntime
from toposync.runtime.notifications.access import NotificationAccess
from toposync.runtime.pipelines.execution import PipelineRuntimeDependencies
from toposync.runtime.pipelines.operators_sinks import NotifyRuntime
from toposync.runtime.pipelines.runtime import Lifecycle, Packet
from toposync.runtime.services import ServiceRegistry
from toposync_ext_cameras.passage_notification_privacy import (
    erase_passage_notices, passage_derivative_tag, register_passage_notice_privacy,
)
from toposync_ext_cameras.unusual_passage import install_passage_profiles


SENSITIVE = "learned-private-count-47"


def crossing(identifier, policy="restricted", camera="front", composition="yard"):
    return dict(camera_id=camera, composition_id=composition, policy=policy, barrier_id="wall",
                barrier_name="Muro A", category="person", occurrence_id=identifier,
                intersection={"x": 1.5, "z": 3.0}, geometry_revision="geometry-one",
                notice_description=SENSITIVE, notice_title=SENSITIVE)


def write_notice(event, evaluated, *, legacy=False):
    return dict(type="pipelines.event", title=SENSITIVE, description=SENSITIVE,
                dedupe_key=f"test-{event['occurrence_id']}", payload={
                    "source": "pipelines", "status": "closed", "lifecycle": "close", "priority": "medium",
                    "notification_occurrence_id": event["occurrence_id"].ljust(64, "a"),
                    "access_scope": {"camera_ids": [event["camera_id"]], "area_ids": [], "complete": True,
                                     "requires_composition_read": True},
                    "localized_text": {"en": {"title": SENSITIVE}},
                    **({} if legacy else {"derivative_source": passage_derivative_tag(event, evaluated)}),
                    "data": {"line_crossing": event, "unusual_passage": {"support": {"note": SENSITIVE}},
                             "historical_evidence": {"other_custom_path": SENSITIVE}},
                })


def install(client):
    async def load():
        install_passage_profiles(client.app, ServiceRegistry())
    client.portal.call(load)


def test_authorized_profile_delete_replaces_derived_text_but_keeps_scoped_observations(tmp_path, monkeypatch):
    with _create_client(tmp_path, monkeypatch) as client:
        _setup_owner(client)
        install(client)
        history = client.app.state.notifications
        now = time.time()
        params = {"camera_id": "front", "composition_id": "yard"}
        registry = {}
        for index, input_event in enumerate((crossing("a"), crossing("b", "permitted"),
                crossing("c", camera="back"), crossing("d", composition="elsewhere"))):
            notice = write_notice(input_event, now, legacy=index == 0)
            registry[input_event["occurrence_id"]] = history.store.upsert(**notice)[0].id
        ordinary = history.store.upsert(type="pipelines.event", title="Geometria sem perfil",
            payload={"data": {"line_crossing": {"camera_id": "front", "composition_id": "yard"}}})[0].id

        async def check_invalidation():
            identifier = registry["a"]
            old = await history.get(identifier)
            queue = history.broadcaster.subscribe(notification_id=identifier)
            try:
                history.broadcaster.publish({"op": "update", "notification": old})
                phase["old"] = old
                phase["queue"] = queue
            except BaseException:
                history.broadcaster.unsubscribe(queue)
                raise

        phase = {}
        client.portal.call(check_invalidation)
        user = client.post("/api/access/users", json={"username": "editor", "display_name": "Editor",
                          "role": "member", "password": "password123"}).json()
        for action in ("read", "configure"):
            assert client.post(f"/api/access/users/{user['id']}/grants", json={
                "action": f"core:camera:{action}", "resource_type": "core:camera",
                "include": ["front"], "exclude": [],
            }).status_code == 200
        assert client.post("/api/auth/login", json={"username": "editor", "password": "password123",
                                                     "device_label": "local"}).status_code == 200
        assert client.delete("/api/cameras/passage-profile", params={**params, "camera_id": "back"}).status_code == 403
        grants = client.app.state.auth.store
        grants.upsert_grant(user_id=user["id"], action="core:compositions:read", resource_type="core:global",
                            include=["*"], exclude=["*"])
        assert client.delete("/api/cameras/passage-profile", params=params).status_code == 403
        assert history.store.get(registry["a"]).title == SENSITIVE
        grants.delete_grant(user_id=user["id"], action="core:compositions:read", resource_type="core:global")
        assert client.delete("/api/cameras/passage-profile", params=params).status_code == 200
        for key in ("a", "b"):
            document = client.get(f"/api/notifications/{registry[key]}").json()
            assert SENSITIVE not in json.dumps(document)
            assert document["payload"]["data"]["line_crossing"]["intersection"] == {"x": 1.5, "z": 3.0}
            assert document["payload"]["profile_context_erased"] is True
            assert document["payload"]["access_scope"]["requires_composition_read"]
        assert history.store.get(registry["a"]).title == "Pessoa cruzou Muro A"
        assert history.store.get(registry["b"]).priority_bucket == "low"
        assert history.store.get(registry["b"]).title == "Passagem registrada em Muro A"
        assert all(history.store.get(registry[key]).title == SENSITIVE for key in ("c", "d"))
        assert history.store.get(ordinary).title == "Geometria sem perfil"

        async def final_state():
            queue = phase["queue"]
            try:
                change = queue.get_nowait()
                assert change == {"op": "resync", "notification_id": registry["a"]}
                access = NotificationAccess(stream_request(client, "/api/notifications/stream"))
                assert await history.event_visible(change, read_filter=access)
                assert not await history.event_visible({"op": "update", "notification": phase["old"]}, read_filter=access)
                assert queue.empty()
            finally:
                history.broadcaster.unsubscribe(queue)

        client.portal.call(final_state)
        # A retry succeeds and preserves the historical, already-redacted record.
        before = history.store.get(registry["a"])
        assert client.delete("/api/cameras/passage-profile", params=params).status_code == 200
        assert history.store.get(registry["a"]) == before


def test_custom_destination_redacts_even_partial_projections_and_late_delivery_after_restart(tmp_path):
    async def run():
        at = time.time()
        history = NotificationsRuntime(data_dir=tmp_path)
        register_passage_notice_privacy(history)
        event = crossing("e")
        payload = {"line_crossing": event, "subject": {"type": "event", "id": "e"},
                   "camera_id": "front", "correlation_id": "e", "access_scope": {"requires_composition_read": True}}
        notice = Packet.create(stream_id="front", lifecycle=Lifecycle.CLOSE, payload=payload,
            metadata={"notification_derivative": passage_derivative_tag(event, at)})
        runtime = NotifyRuntime(dict(dedupe_by_occurrence=True, title=SENSITIVE, description=SENSITIVE,
            include_payload_paths=["line_crossing.barrier_name"]),
            PipelineRuntimeDependencies(notifications_upsert=history.upsert))
        await runtime.process_packet(notice, SimpleNamespace(pipeline_name="custom", node_id="message"))
        assert await erase_passage_notices(history, "front", "yard", at + .01) == 1
        assert SENSITIVE not in json.dumps(history.store.list()[0][0].payload)
        reopened = NotificationsRuntime(data_dir=tmp_path)
        register_passage_notice_privacy(reopened)
        live = reopened.broadcaster.subscribe()
        try:
            stale = await reopened.upsert(**write_notice(crossing("f", "permitted"), at))
            assert stale["payload"]["profile_context_erased"] and SENSITIVE not in json.dumps(stale)
            assert live.empty()
            fresh = await reopened.upsert(**write_notice(crossing("b1"), at + 1))
            assert fresh["title"] == SENSITIVE
            assert live.get_nowait()["op"] == "insert"
        finally:
            reopened.broadcaster.unsubscribe(live)
    asyncio.run(run())


def test_failed_erasure_rolls_back_cutoff_and_retries_from_existing_record(tmp_path):
    async def run():
        history = NotificationsRuntime(data_dir=tmp_path)
        register_passage_notice_privacy(history)
        at = time.time()
        for event in (crossing("a"), crossing("b", "permitted")):
            await history.upsert(**write_notice(event, at))
        # Simulate failure after the first replacement but before the transaction commits.
        history.store._conn.execute("""CREATE TRIGGER reject_redaction BEFORE UPDATE ON notification
            WHEN OLD.dedupe_key='test-b' BEGIN SELECT RAISE(ABORT, 'test interrupted'); END""")
        import sqlite3
        with pytest.raises(sqlite3.IntegrityError, match="test interrupted"):
            await erase_passage_notices(history, "front", "yard", at + 1)
        assert all(item.title == SENSITIVE for item in history.store.list()[0])
        history.store._conn.execute("DROP TRIGGER reject_redaction")
        assert await erase_passage_notices(history, "front", "yard", at + 1) == 2
        assert all(SENSITIVE not in json.dumps(item.payload) for item in history.store.list()[0])
    asyncio.run(run())
