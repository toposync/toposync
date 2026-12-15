from toposync.runtime.notifications.automatic_origin import occurrence_digest

from test_notification_authorization import restricted_history


def test_managed_history_requires_the_camera_composition_and_original_consumer(restricted_history):
    client, _, user = restricted_history
    controller = client.app.state.automatic
    rule_id = "managed_test"
    controller.managed_rules[rule_id] = {"summary": {"notice_filter": {
        "line_crossing.camera_id": "front", "line_crossing.composition_id": "yard",
    }}}
    controller.state = controller.state.model_copy(update={"managed_owner_id": "owner"})
    store = client.app.state.notifications.store
    def write(title, camera, composition, origin, *, evidence_camera=None):
        subject = {"type": "event", "id": title}
        payload = {
            "subject": subject,
            "access_scope": {"camera_ids": [evidence_camera or camera], "area_ids": [],
                             "complete": True, "requires_composition_read": True},
            "data": {"subject": subject, "source": {"source_id": "main"}, "camera_id": camera,
                     "correlation_id": title, "line_crossing": {"camera_id": camera, "composition_id": composition}},
        }
        if origin != "legacy":
            payload["automatic_rule_id"] = origin
        else:
            payload["notification_occurrence_id"] = occurrence_digest([
                "automatic_result", "owner", "automatic:" + rule_id, "automatic." + rule_id,
                "main", camera, "event", title, title, title,
            ])
        store.upsert(type="pipelines.event", title=title, payload=payload)

    write("other rule", "front", "yard", "manual")
    write("other camera", "back", "yard", rule_id)
    write("other composition", "front", "house", rule_id)
    write("unreadable", "front", "yard", rule_id, evidence_camera="private")
    write("before upgrade", "front", "yard", "legacy")
    write("after upgrade", "front", "yard", rule_id)

    params = {"automatic_rule_id": rule_id, "limit": 1}
    def page(**extra):
        response = client.get("/api/notifications", params={**params, **extra})
        assert response.status_code == 200, response.text
        return response.json()

    first = page()
    assert [n["title"] for n in first["notifications"]] == ["after upgrade"]
    second = page(before=first["next_cursor"])
    assert [n["title"] for n in second["notifications"]] == ["before upgrade"]
    assert page(automatic_rule_id="unknown")["notifications"] == []
    assert page(data_filter='{"line_crossing.camera_id":"back"}')["notifications"] == []
    client.app.state.auth.store.upsert_grant(user_id=user, action="core:compositions:read",
        resource_type="core:global", include=["*"], exclude=["*"])
    assert page()["notifications"] == []


def test_legacy_origin_survives_handoff_restart_and_erasure(tmp_path, legacy_automatic, monkeypatch):
    import time
    from functools import partial
    from test_auth_local import _create_client, _setup_owner
    from toposync_ext_cameras.passage_notification_privacy import erase_passage_notices, register_passage_notice_privacy

    rule = "managed_yard_wall"
    selection = {"line_crossing.camera_id": "front", "line_crossing.composition_id": "yard"}
    def register(client):
        client.app.state.automatic.services.register("automatic.managed.fixture", lambda **_: [
            {"id": rule, "name": "Muro", "summary": {"notice_filter": selection}}
        ])

    def enable(client, enabled):
        previous = client.get("/api/automatic").json()["configuration"]
        response = client.put("/api/automatic", json={
            "configuration": {**previous, "enabled": enabled}, "expected_revision": previous["revision"]})
        assert response.status_code == 200, response.text
        return response.json()["configuration"]["managed_owner_id"]

    def login_successor(client):
        client.cookies.clear()
        assert client.post("/api/auth/login", json={"username": "successor", "password": "password123"}).status_code == 200

    def history(client):
        response = client.get("/api/notifications", params={"automatic_rule_id": rule})
        assert response.status_code == 200
        return response.json()["notifications"]

    def write_legacy(client, owner, event_id):
        subject = {"type": "event", "id": event_id}
        data = {"camera_id": "front", "source": {"source_id": "main"}, "correlation_id": event_id,
                "line_crossing": {"camera_id": "front", "composition_id": "yard", "barrier_id": "wall",
                                  "category": "person", "policy": "restricted"},
                "unusual_passage": {"reason": "learned test context"}}
        digest = occurrence_digest(["automatic_result", owner, "automatic:" + rule, "automatic." + rule,
                                    "main", "front", "event", event_id, event_id, event_id])
        return client.app.state.notifications.store.upsert(type="pipelines.event", title=event_id, payload={
            "notification_occurrence_id": digest, "subject": subject, "data": data, "priority": "medium",
            "access_scope": {"complete": True, "camera_ids": ["front"], "area_ids": [],
                             "requires_composition_read": True},
        })

    with _create_client(tmp_path, monkeypatch) as client:
        _setup_owner(client)
        successor = client.post("/api/access/users", json={
            "username": "successor", "display_name": "Successor", "password": "password123", "role": "owner"
        }).json()["id"]
        register(client)
        previous_owner = enable(client, True)
        write_legacy(client, previous_owner, "original")
        write_legacy(client, "removed-before-upgrade", "unverifiable")
        original, = history(client)
        assert "automatic_rule_id" not in original["payload"]
        assert enable(client, False) == previous_owner
        login_successor(client)
        assert enable(client, True) == successor
        migrated, = history(client)
        assert migrated["payload"].pop("automatic_rule_id") == rule
        assert migrated == original
        assert client.delete(f"/api/access/users/{previous_owner}").status_code == 200

    with _create_client(tmp_path, monkeypatch) as client:
        login_successor(client)
        register(client)
        # Saving the current configuration discovers the fixture's managed provider.
        assert enable(client, True) == successor
        reloaded, = history(client)
        assert reloaded["payload"].pop("automatic_rule_id") == rule and reloaded == original
        notices = client.app.state.notifications
        register_passage_notice_privacy(notices)
        client.portal.call(partial(erase_passage_notices, notices, "front", "yard", time.time()))
        factual, = history(client)
        assert factual["id"] == original["id"] and factual["payload"]["automatic_rule_id"] == rule
        assert factual["payload"]["profile_context_erased"]
        assert "unusual_passage" not in factual["payload"]["data"]
