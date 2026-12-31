import json

import pytest
from fastapi.testclient import TestClient

from test_notification_authorization import restricted_history as restricted_history
from toposync.app import create_app
from toposync.extensions import manager
from toposync.runtime.notifications.runtime import NotificationsRuntime


HISTORY = "/api/notifications"
COUNT = HISTORY + "/count"
VIEWED = HISTORY + "/viewed"
SELECTION = VIEWED + "/selection"


@pytest.fixture
def history_client(tmp_path, monkeypatch):
    monkeypatch.setenv("TOPOSYNC_DATA_DIR", str(tmp_path))
    monkeypatch.setenv("TOPOSYNC_AUTH_MODE", "bypass")
    monkeypatch.setenv("TOPOSYNC_NO_FRONTEND", "1")
    monkeypatch.setattr(manager, "_iter_entry_points", lambda _: [])
    with TestClient(create_app()) as client:
        yield client


def summary(client, **filters):
    response = client.get(COUNT, params={"include_through_seq": True, **filters})
    assert response.status_code == 200, response.text
    return response.json()


def selection(count):
    return {key: count[key] for key in ("through_seq", "selection_revision")}


def page(client, **filters):
    response = client.get(HISTORY, params=filters)
    assert response.status_code == 200, response.text
    return response.json()["notifications"]


def test_bulk_read_matches_history_and_excludes_late_arrivals(history_client):
    client = history_client
    store = client.app.state.notifications.store

    def notice(when, camera="yard", title="Gato no pátio", kind="animal", priority="high"):
        row, _ = store.upsert(type=kind, title=title, now=when,
                              payload={"priority": priority, "data": {"camera_id": camera}})
        return row

    notice(99)
    first = notice(100)
    notice(100, camera="garage")
    notice(100, title="Cachorro")
    notice(101, kind="other")
    notice(102, priority="medium")
    last = notice(103, priority="low")
    notice(104)
    silent = notice(102, priority="silent")
    filters = {
        "query": "patio gato",
        "priority": ["high", "low"],
        "type": "animal",
        "created_after": 100,
        "created_before": 104,
        "data_filter": json.dumps({"camera_id": "yard"}),
    }
    assert [n["seq"] for n in page(client, **filters)] == [last.seq, first.seq]
    before = summary(client, **filters)
    assert before["through_seq"] == last.seq
    assert before["total"] == before["unread_total"] == 2
    assert before["unread_by_priority"] == {"high": 1, "medium": 0, "low": 1}
    assert "through_seq" not in client.get(COUNT).json()
    assert "selection_revision" not in client.get(COUNT).json()

    late = notice(101)
    for _ in range(2):
        response = client.post(SELECTION, params={**selection(before), **filters})
        assert response.status_code == 200, response.text
        assert response.json() == {"viewed": True}
        result = summary(client, **filters)
        assert result["through_seq"] == late.seq
        assert result["total"] == 3
        assert result["unread_total"] == 1
    assert [n["id"] for n in page(client) if n["viewed"]] == [last.id, first.id]
    assert summary(client)["unread_total"] == 7
    assert client.post(SELECTION, params={"notification_id": silent.id}).status_code == 404

    for _ in range(2):
        response = client.post(SELECTION, params={"notification_id": late.id})
        assert response.status_code == 200, response.text
        assert response.json() == {"viewed": True}
        assert summary(client, **filters)["unread_total"] == 0


@pytest.mark.parametrize("replace_member", [False, True])
def test_bulk_read_rejects_changed_membership_even_if_count_and_cursor_match(history_client, replace_member):
    client = history_client
    store = client.app.state.notifications.store

    def notice(key, title):
        return store.upsert(type="pipelines.event", dedupe_key=key, title=title,
                            payload={"realtime": True, "status": "open"})[0]

    entering = notice("early", "Gato")
    leaving = notice("middle", "Cão")
    latest = notice("latest", "Cão")
    filters = {"query": "cão"}
    before = summary(client, **filters)
    assert before["total"] == 2 and before["through_seq"] == latest.seq
    assert notice("early", "Cão").seq == entering.seq
    if replace_member:
        assert notice("middle", "Gato").seq == leaving.seq
    conflict = client.post(SELECTION, params={**filters, **selection(before)})
    assert conflict.status_code == 409
    assert conflict.json()["detail"]["code"] == "notification_selection_changed"
    assert summary(client)["unread_total"] == 3
    after = summary(client, **filters)
    assert after["through_seq"] == before["through_seq"]
    assert after["total"] == (2 if replace_member else 3)
    assert after["selection_revision"] != before["selection_revision"]
    assert client.post(SELECTION, params={**filters, **selection(after)}).status_code == 200
    assert summary(client, **filters)["unread_total"] == 0
    assert summary(client)["unread_total"] == int(replace_member)


def test_scoped_reads_preserve_invisible_notifications_when_access_changes(request):
    client, records, user = request.getfixturevalue("restricted_history")
    current = summary(client)
    assert current["through_seq"] == records["allowed"].seq
    for key in ("private", "mixed", "unknown"):
        denied = client.post(SELECTION, params={"notification_id": records[key].id})
        assert denied.status_code == 404
    assert summary(client)["unread_total"] == 1
    for url, params in [(SELECTION, selection(current)), (VIEWED, {})]:
        response = client.post(url, params=params)
        assert response.status_code == 200
        assert summary(client)["unread_total"] == 0

    client.app.state.auth.store.upsert_grant(
        user_id=user, action="core:camera:read", resource_type="core:camera",
        include=["front", "back"], exclude=[],
    )
    assert {item["title"]: item["viewed"] for item in page(client)} == {
        "allowed": True, "private": False, "mixed": False,
    }
    assert summary(client)["unread_total"] == 2
    assert client.app.state.notifications.count_summary_sync(viewer_id="another")["unread_total"] == 4


def test_bulk_read_rechecks_access_before_writing_any_receipts(request):
    client, records, user = request.getfixturevalue("restricted_history")
    auth = client.app.state.auth.store

    def grant(cameras):
        auth.upsert_grant(user_id=user, action="core:camera:read", resource_type="core:camera",
                          include=cameras, exclude=[])

    grant(["front", "back"])
    initial = summary(client)
    assert initial["total"] == 3
    grant(["front"])
    assert client.post(SELECTION, params=selection(initial)).status_code == 409
    assert summary(client)["unread_total"] == 1
    grant(["front", "back"])
    assert summary(client)["unread_total"] == 3


def test_selection_validates_before_marking(history_client):
    client = history_client
    row, _ = client.app.state.notifications.store.upsert(type="event", title="Gato")
    revision = summary(client)["selection_revision"]
    for bad in (
        {}, {"notification_id": ""}, {"through_seq": -1}, {"through_seq": 2**63},
        {"through_seq": 1}, {"through_seq": 1, "selection_revision": "bad"},
        {"notification_id": row.id, "selection_revision": revision},
        {"through_seq": 1, "notification_id": row.id, "selection_revision": revision},
        {"through_seq": 1, "selection_revision": revision, "semantic": True},
        {"through_seq": 1, "selection_revision": revision, "created_after": "nan"},
        {"through_seq": 1, "selection_revision": revision, "created_after": 10, "created_before": 10},
        {"through_seq": 1, "selection_revision": revision, "data_filter": '{"camera_id":42}'},
    ):
        assert client.post(SELECTION, params=bad).status_code == 422
    for empty in ({"query": "gato ontem à tarde"}, {"type": "invisible"}, {"priority": "silent"}):
        counts = summary(client, **empty)
        assert counts["total"] == counts["through_seq"] == 0
        assert client.post(SELECTION, params={**selection(counts), **empty}).status_code == 200
    assert summary(client)["unread_total"] == 1
    assert page(client)[0]["viewed"] is False


def test_automatic_source_filter_is_shared_by_count_and_bulk_read(history_client):
    client = history_client
    runtime = client.app.state.notifications
    controller = client.app.state.automatic
    controller.managed_rules["entry"] = {"summary": {"notice_filter": {"camera_id": "front"}}}
    for rule, camera in (("entry", "front"), ("other", "front"), ("entry", "yard")):
        runtime.store.upsert(type="event", title=rule, payload={
            "automatic_rule_id": rule, "data": {"camera_id": camera},
        })
    counts = summary(client, automatic_rule_id="entry")
    assert counts["total"] == len(page(client, automatic_rule_id="entry")) == 1
    response = client.post(SELECTION, params={"automatic_rule_id": "entry", **selection(counts)})
    assert response.status_code == 200
    assert summary(client, automatic_rule_id="entry")["unread_total"] == 0
    assert summary(client)["unread_total"] == 2
    assert summary(client, automatic_rule_id="entry", data_filter='{"camera_id":"yard"}')["total"] == 0


def test_individual_read_survives_restart_without_advancing_legacy_cursor(tmp_path):
    runtime = NotificationsRuntime(data_dir=tmp_path)
    store = runtime.store
    first, _ = store.upsert(type="event", title="Early")
    store.mark_all_viewed(viewer_id="one")
    gap, _ = store.upsert(type="event", title="Skipped")
    last, _ = store.upsert(type="event", title="Late")
    assert store.mark_selection_viewed(viewer_id="one", filters={"notification_ids": [last.id]},
                                       through_seq=None, read_filter=lambda _: True)
    reopened = NotificationsRuntime(data_dir=tmp_path)
    assert reopened.store.last_viewed_seq(viewer_id="one") == first.seq
    assert reopened.count_summary_sync(viewer_id="one")["unread_total"] == 1
    assert reopened.count_summary_sync(viewer_id="two")["unread_total"] == 3
    assert [n["id"] for n in reopened.list_sync(viewer_id="one")[0] if not n["viewed"]] == [gap.id]
    reopened.store._conn.execute("DELETE FROM notification WHERE seq = ?", (last.seq,))
    assert reopened.store._conn.execute("SELECT COUNT(*) FROM notification_viewed").fetchone()[0] == 0


def test_bulk_read_reaches_beyond_page_limit_while_a_page_only_checks_displayed_rows(tmp_path):
    runtime = NotificationsRuntime(data_dir=tmp_path)
    store = runtime.store
    for index in range(275):
        store.upsert(type="event", title=str(index), payload={"priority": ("low", "medium", "high")[index % 3]})

    checked = 0

    def visible(_):
        nonlocal checked
        checked += 1
        return True

    records, cursor = runtime.list_sync(limit=40, viewer_id="viewer", read_filter=visible)
    assert cursor is not None
    assert len(records) == checked == 40
    before = runtime.count_summary_sync(viewer_id="viewer", read_filter=visible, include_through_seq=True)
    assert before["unread_total"] == 275
    store.mark_selection_viewed(viewer_id="viewer", filters={}, **selection(before), read_filter=visible)
    assert runtime.count_summary_sync(viewer_id="viewer")["unread_total"] == 0
    store.mark_all_viewed(viewer_id="viewer")
    assert store._conn.execute("SELECT COUNT(*) FROM notification_viewed").fetchone()[0] == 0


def test_time_pages_check_access_only_until_filled_without_losing_hidden_gaps(tmp_path):
    store = NotificationsRuntime(data_dir=tmp_path).store
    for index in range(275):
        store.upsert(type="event", title=str(index), now=100 + index,
                     payload={"priority": ("low", "medium", "high")[index % 3], "index": index})

    for bounds in ({"created_after": 100, "created_before": 375}, {"created_before": 375}):
        for hidden in (False, True):
            checked = []

            def visible(payload):
                checked.append(payload["index"])
                return not hidden or payload["index"] % 5 != 0

            before = None
            for page_number in range(2):
                rows, before = store.list(limit=40, before=before, read_filter=visible, viewer_id="viewer",
                                          priorities=["low", "medium", "high"], **bounds)
                expected = [i for i in range(274, -1, -1) if not hidden or i % 5 != 0]
                assert [int(row.title) for row in rows] == expected[page_number * 40:(page_number + 1) * 40]
                assert checked == list(range(274, int(rows[-1].title) - 1, -1))
    # Backfilled rows cannot be skipped by assuming sequence order equals timestamp order.
    newest, _ = store.upsert(type="event", title="Backfill", now=101)
    rows, _ = store.list(limit=40, created_after=100, created_before=102)
    assert [row.seq for row in rows] == [newest.seq, 2, 1]


def test_receipts_do_not_invalidate_capture_cache_but_local_and_external_edits_do(tmp_path):
    store = NotificationsRuntime(data_dir=tmp_path).store
    other = NotificationsRuntime(data_dir=tmp_path).store
    options = {"type": "event", "title": "Visitor", "dedupe_key": "gate", "now": 123}
    first, _ = store.upsert(**options)
    last, _ = store.upsert(type="event", title="Another")
    initial = store.capture_revision()
    for filters in ({"notification_ids": [last.id]}, {}, {}):
        count = store.count_summary(viewer_id="viewer", filters=filters)
        store.mark_selection_viewed(viewer_id="viewer", filters=filters, **selection(count), read_filter=lambda _: True)
        assert store.capture_revision() == initial
    store.mark_all_viewed(viewer_id="viewer")
    assert store.capture_revision() == initial

    previous = initial
    for index, writer in enumerate((store, other)):
        row, _ = writer.upsert(**options, payload={"version": index})
        assert row.seq == first.seq
        current = store.capture_revision()
        assert current != previous
        previous = current
    for writer, target in ((other, first), (store, last)):
        writer._conn.execute("DELETE FROM notification WHERE seq = ?", (target.seq,))
        current = store.capture_revision()
        assert current != previous
        previous = current


def test_ongoing_uses_same_filters_and_keeps_period_pagination_and_read_state_separate(history_client):
    client = history_client
    store = client.app.state.notifications.store
    client.app.state.automatic.managed_rules["entry"] = {"summary": {"notice_filter": {"camera_id": "front"}}}

    def event(when, *, key=None, title="Gato", camera="front", rule="entry", kind="pipelines.event", **extra):
        payload = {"source": "pipelines", "status": "open", "realtime": True, "lifecycle": "open",
                   "priority": "high", "automatic_rule_id": rule, "data": {"camera_id": camera}, **extra}
        return store.upsert(type=kind, title=title, now=when, dedupe_key=key, payload=payload)[0]

    earlier = event(1, key="earlier")
    event(2, title="Cão")
    event(3, camera="back")
    event(4, rule="other")
    event(5, kind="pipelines.other")
    event(6, priority="low")
    event(7, realtime=False)
    event(8, realtime=1)
    event(9, status="closed")
    event(10, lifecycle="close")
    event(11, status="interrupted")
    oldest = event(20)
    newest = event(21)
    event(30, key="earlier", lifecycle="update")
    filters = {"created_after": 20, "type": "pipelines.event", "priority": "high", "query": "gato",
               "automatic_rule_id": "entry", "data_filter": '{"camera_id":"front"}'}
    request = {**filters, "limit": 1}
    regular = client.get(HISTORY, params=request).json()
    assert "ongoing" not in regular
    assert regular["next_cursor"] == newest.seq
    assert summary(client, **filters)["total"] == 2

    def first_page():
        response = client.get(HISTORY, params={**request, "include_ongoing": True})
        assert response.status_code == 200, response.text
        return response.json()

    result = first_page()
    assert result["notifications"] == regular["notifications"]
    assert result["next_cursor"] == regular["next_cursor"]
    assert [n["id"] for n in result["ongoing"]] == [earlier.id]
    assert result["ongoing_truncated"] is False
    second = client.get(HISTORY, params={**request, "include_ongoing": True, "before": newest.seq}).json()
    assert second["notifications"][0]["id"] == oldest.id
    assert "ongoing" not in second
    assert "ongoing" not in client.get(HISTORY, params={"include_ongoing": True}).json()
    assert client.post(SELECTION, params={**filters, **selection(summary(client, **filters))}).status_code == 200
    assert summary(client, **filters)["unread_total"] == 0
    assert first_page()["ongoing"][0]["viewed"] is False
    assert client.post(SELECTION, params={"notification_id": earlier.id}).status_code == 200
    assert first_page()["ongoing"][0]["viewed"] is True
    event(31, key="earlier", lifecycle="close", status="closed")
    assert first_page()["ongoing"] == []
    assert summary(client, **filters)["total"] == 2


def test_ongoing_limit_and_order_apply_after_source_authorization(request):
    client, _, _ = request.getfixturevalue("restricted_history")
    store = client.app.state.notifications.store

    def event(when, key, camera="front"):
        payload = {"status": "open", "realtime": True, "access_scope": {
            "complete": True, "camera_ids": [camera], "area_ids": []}}
        return store.upsert(type="pipelines.event", title=key, payload=payload, dedupe_key=key, now=when)[0]

    def current():
        response = client.get(HISTORY, params={"created_after": 100, "include_ongoing": True})
        assert response.status_code == 200, response.text
        return response.json()

    rows = [event(1, str(i)) for i in range(20)]
    for index in range(25):
        event(2, f"denied-{index}", "back")
    assert current()["ongoing_truncated"] is False
    last = event(3, "another")
    event(4, rows[0].title)
    result = current()
    assert [n["id"] for n in result["ongoing"]] == [rows[0].id, last.id, *[n.id for n in rows[:1:-1]]]
    assert result["ongoing_truncated"] is True


@pytest.mark.parametrize("restart", [False, True])
def test_ongoing_is_removed_by_a_live_close_or_restart_and_the_stream_reports_it(history_client, restart):
    runtime = history_client.app.state.notifications
    options = {"type": "pipelines.event", "title": "Live", "dedupe_key": "event"}
    payload = {"source": "pipelines", "status": "open", "lifecycle": "open", "realtime": True}
    notice, _ = runtime.store.upsert(**options, now=1, payload=payload)
    params = {"created_after": 10, "include_ongoing": True}
    assert history_client.get(HISTORY, params=params).json()["ongoing"][0]["id"] == notice.id

    async def finish():
        queue = runtime.broadcaster.subscribe()
        try:
            if restart:
                assert await runtime.close_open_pipeline_notifications() == 1
            else:
                await runtime.upsert(**options, payload={**payload, "lifecycle": "close", "status": "closed"})
            event = queue.get_nowait()
            assert event["op"] == "update"
            assert event["notification"]["id"] == notice.id
            assert event["notification"]["payload"]["status"] == "closed"
        finally:
            runtime.broadcaster.unsubscribe(queue)

    history_client.portal.call(finish)
    assert history_client.get(HISTORY, params=params).json()["ongoing"] == []
