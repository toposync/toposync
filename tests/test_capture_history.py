"""Capture history uses metadata only. No file corresponding to a marker is required."""

import time
import zlib
from types import SimpleNamespace

import pytest

from test_notification_authorization import restricted_history  # noqa: F401
from test_pipelines_api import _create_client
from toposync.runtime.pipelines.telemetry import _PERSIST_MAGIC, PipelineTelemetryStore

ENDPOINT = "/api/pipelines/telemetry/all/captures"
POINT = {"composition_id": "floor", "x": -0.3, "z": 1.1}


@pytest.fixture
def client(tmp_path, monkeypatch):
    with _create_client(tmp_path, monkeypatch) as instance:
        yield instance


def marker(client, name, timestamp, pipeline="alpha", **options):
    path = f"evidence/{name}.jpg"
    assert client.app.state.pipeline_telemetry_store.record_image_marker(
        pipeline,
        node_id="store",
        rel_path=path,
        ts_s=timestamp,
        **options,
    )
    return path


def page(client, **query):
    response = client.get(ENDPOINT, params=query)
    assert response.status_code == 200, response.text
    assert response.headers["cache-control"] == "private, no-store"
    return response.json()


def test_clipped_history_uses_file_identity_and_stable_cursor(client):
    marker(client, "outside", 30.5)
    marker(client, "a", 10.5)
    marker(client, "before", 10.49)
    marker(client, "b", 20.5)
    marker(client, "b", 20.4)
    marker(client, "c", 20.5, "beta")
    marker(client, "d", 29.9, "beta")
    bounds = {"created_after": 10.5, "created_before": 30.5}
    first = page(client, **bounds, limit=2)
    assert first["total"] == 4 and first["earliest_ts"] == 10.5
    assert [m["rel_path"] for m in first["markers"]] == ["evidence/d.jpg", "evidence/c.jpg"]
    bins = page(client, mode="bins", bins=2, **bounds)
    assert bins["bins"] == [1, 3] and bins["total"] == 4
    assert page(client, mode="bins", bins=2, created_before=30.5, pipeline_name="beta")["bins"] == [
        1,
        1,
    ]
    marker(client, "new", 30)
    second = page(client, **bounds, cursor=first["next_cursor"], limit=2)
    assert [m["rel_path"] for m in second["markers"]] == ["evidence/b.jpg", "evidence/a.jpg"]
    assert second["next_cursor"] is None and second["total"] == 5


def test_notice_precedes_event_and_drilldown_returns_all_images(client):
    paths = [marker(client, str(i), 100 - i, event_id=str(i)) for i in range(6)]
    marker(client, "extra", 99.5, event_id="repeat")
    marker(client, "extra-old", 80, event_id="repeat")
    marker(client, "other", 75, "beta", event_id="repeat")
    assert page(client, linked_only=True)["total"] == 0
    record, _ = client.app.state.notifications.store.upsert(
        type="pipelines.event",
        title="Notice",
        payload={
            "stored_images": {"main": [{"rel_path": path, "world": POINT} for path in paths]},
            "data": {"camera_id": "front", "camera_name": "Front door"},
        },
    )
    first = page(client, mode="groups", limit=1)
    assert (first["total"], first["group_count"]) == (9, 3)
    (notice,) = first["groups"]
    assert notice["count"] == 6 and len(notice["markers"]) == 4
    cover = notice["markers"][0]
    assert cover["notification_id"] == record.id and cover["group_id"] == notice["id"]
    assert cover["camera_name"] == "Front door" and cover["world"] == POINT
    second = page(client, mode="groups", cursor=first["next_cursor"])
    assert [g["count"] for g in second["groups"]] == [2, 1]
    assert second["next_cursor"] is None
    detail = page(client, group_id=notice["id"], linked_only=True)
    assert [m["rel_path"] for m in detail["markers"]] == paths
    assert page(client, group_id=[g["id"] for g in second["groups"]])["total"] == 3
    assert page(client, camera_id="front")["total"] == 6


def test_photo_position_uses_frame_then_exact_trail_time_and_source(client):
    photos = [
        {"rel_path": marker(client, "first", 100.125), "stored_ts_ms": 100125},
        {"rel_path": marker(client, "ambiguous", 102), "stored_ts_ms": 102000},
        {"rel_path": marker(client, "no-floor", 103), "world": {"x": 1, "z": 1}},
        {"rel_path": marker(client, "other-clock", 104), "stored_ts_ms": 108000},
        {"rel_path": marker(client, "other-camera", 105, camera_id="rear")},
        {"rel_path": marker(client, "frame", 106, world={**POINT, "x": 5})},
        {"rel_path": marker(client, "last", 110), "stored_ts_ms": 110000},
    ]
    notice, _ = client.app.state.notifications.store.upsert(
        type="pipelines.event",
        title="Moving",
        image_path=photos[0]["rel_path"],
        payload={
            "access_scope": {"camera_ids": ["front"]},
            "composition_id": "last-floor",
            "subject": {"world_anchor": {**POINT, "x": 8}},
            "world": {**POINT, "x": 8},
            "stored_images": {"main": photos},
            "trail": [
                {**POINT, "ts": timestamp, "x": x}
                for timestamp, x in [
                    (100.125, 1),
                    (102, 3),
                    (102.0001, 4),
                    (104, 4),
                    (105, 5),
                    (106, 6),
                    (110, 8),
                ]
            ],
        },
    )
    for query in ({}, {"notification_id": notice.id}):
        photos = page(client, **query)["markers"]
        assert [item["world"] and item["world"]["x"] for item in photos] == [
            8,
            5,
            None,
            None,
            None,
            None,
            1,
        ]
        groups = page(client, mode="spatial", **query)["groups"]
        assert [group["count"] for group in groups] == [1, 1, 1, 3, 1]
        for group in groups:
            detail = page(client, group_id=group["id"], **query)
            assert detail["markers"] == group["markers"]


def test_capture_history_matches_the_same_subject_and_millisecond_only(client):
    photos = [
        {"rel_path": marker(client, str(ts), ts, camera_id="front"), "stored_ts_ms": ts * 1000}
        for ts in range(200, 206)
    ]
    photos[-1]["world"] = None  # Explicitly unrelated pixels, despite the same timestamp.
    payload = {
        "access_scope": {"camera_ids": ["front"]},
        "subject_id": "a",
        "stored_images": {"main": photos},
        "trail": [{**POINT, "ts": 202, "x": 9}],
        "spatial_history": {
            "version": 1,
            "trails": [
                {"subject_id": "a", "points": [
                    {**POINT, "ts": 200, "scope": "test"},
                    {**POINT, "ts": 202, "scope": "test"},
                    {**POINT, "ts": 203, "scope": "test"},
                    {**POINT, "ts": 203.0001, "scope": "test", "x": 2},
                    {**POINT, "ts": 204.005, "scope": "test"},
                    {**POINT, "ts": 205, "scope": "test"},
                ]},
                {"subject_id": "b", "points": [
                    {**POINT, "ts": 200, "scope": "test", "x": 5},
                    {**POINT, "ts": 201, "scope": "test"},
                ]},
            ],
        },
    }
    notice, _ = client.app.state.notifications.store.upsert(
        type="pipelines.event", title="Cadence", payload=payload,
    )
    for query in ({}, {"notification_id": notice.id}):
        photos = page(client, **query)["markers"]
        assert [photo["world"] for photo in photos] == [None] * 5 + [POINT]
        groups = page(client, mode="spatial", **query)["groups"]
        assert [group["count"] for group in groups] == [5, 1]
        assert page(client, group_id=groups[-1]["id"], **query)["markers"] == photos[-1:]

    for title, overrides in [
        ("group", {"subject_id": "group", "subject_type": "group_event"}),
        ("restarted", {"event": {"duration_status": "clock_changed"}}),
        ("multiple", {"access_scope": {"camera_ids": ["front", "rear"]}}),
    ]:
        record, _ = client.app.state.notifications.store.upsert(
            type="pipelines.event", title=title, payload={**payload, **overrides}
        )
        photos = page(client, notification_id=record.id)["markers"]
        assert photos[-1]["world"] is None


def test_legacy_cover_position_needs_an_unambiguous_clock_and_camera(client):
    for name, cameras, status in [
        ("missing", [], "observed"),
        ("mixed", ["front", "back"], "observed"),
        ("restarted", ["front"], "clock_changed"),
        ("matched", ["front"], "observed"),
    ]:
        client.app.state.notifications.store.upsert(
            type="pipelines.event",
            title=name,
            image_path=marker(client, name, 120, camera_id="front"),
            payload={
                "access_scope": {"camera_ids": cameras},
                "event": {"duration_status": status},
                "trail": [{**POINT, "ts": 120}],
            },
        )
    positions = {item["rel_path"]: item["world"] for item in page(client)["markers"]}
    assert positions.pop("evidence/matched.jpg") == POINT
    assert len(positions) == 3 and not any(positions.values())


def test_capture_bell_filters_share_the_history_predicate_and_drilldown(client):
    store = client.app.state.notifications.store

    def notice(
        name,
        when=150,
        *,
        priority="high",
        camera="front",
        area="yard",
        kind="pipelines.event",
        title="Gatão",
    ):
        record, _ = store.upsert(
            type=kind,
            title=title,
            now=when,
            image_path=marker(client, name, 150, world=POINT),
            payload={"priority": priority, "data": {"camera_id": camera, "area_id": area}},
        )
        return record.id

    selected = {notice("start", 100), notice("another", priority="medium")}
    notice("earlier", 99)
    notice("later", 200)
    notice("low", priority="low")
    notice("other-camera", camera="rear")
    notice("other-area", area="street")
    notice("other-type", kind="another.event")
    notice("other-title", title="Dog")
    marker(client, "unlinked", 150, world=POINT)
    filters = {
        "created_after": 100,
        "created_before": 200,
        "priority": ["medium", "high"],
        "type": ["pipelines.event", "ignored.event"],
        "query": "gatao",
        "data_filter": '{"camera_id":"front","area_id":"yard"}',
    }
    history = client.get("/api/notifications", params=filters).json()["notifications"]
    assert {record["id"] for record in history} == selected
    assert page(client, mode="spatial", **filters)["total"] == 10
    linked = page(client, mode="spatial", linked_only=True, **filters)
    assert linked["total"] == 9 and not linked["matched_notifications"]
    filters["match_notifications"] = True
    items = page(client, **filters)
    assert items["matched_notifications"] and items["total"] == 2
    assert {item["notification_id"] for item in items["markers"]} == selected
    for mode, count in [("groups", 2), ("cameras", 1), ("spatial", 1)]:
        grouped = page(client, mode=mode, linked_only=True, **filters)
        assert grouped["matched_notifications"] and grouped["group_count"] == count
        assert grouped["total"] == 2
        assert [item for group in grouped["groups"] for item in group["markers"]] == items[
            "markers"
        ]
        identifiers = [group["id"] for group in grouped["groups"]]
        first = page(client, group_id=identifiers, limit=1, **filters)
        second = page(client, group_id=identifiers, cursor=first["next_cursor"], **filters)
        assert first["matched_notifications"] and second["matched_notifications"]
        assert first["markers"] + second["markers"] == items["markers"]
        empty = page(client, group_id=identifiers, **{**filters, "query": "absent"})
        assert empty["total"] == 0 and empty["matched_notifications"]
    assert page(client, mode="cameras", camera_id="rear", **filters)["total"] == 0
    assert page(client, mode="spatial")["total"] == 10


def test_bell_selection_resolves_shared_files_without_changing_the_generic_cache(client):
    store = client.app.state.notifications.store
    shared = marker(client, "shared", 150)
    records = [store.upsert(type="pipelines.event", title=title, now=150, image_path=shared,
                            payload={"data": {"camera_id": camera}})[0]
               for title, camera in (("Dog", "front"), ("Cat", "rear"))]
    assert page(client)["markers"][0]["notification_id"] is None
    filters = {"match_notifications": True, "linked_only": True, "created_after": 100, "created_before": 200}
    for record, camera in zip(records, ["front", "rear"]):
        for mode in ("items", "groups", "spatial", "cameras"):
            result = page(client, **filters, mode=mode, query=record.title)
            assert result["total"] == 1
            (item,) = result["markers"] if mode == "items" else result["groups"][0]["markers"]
            assert item["notification_id"] == record.id
            assert item["camera_id"] == camera
            detail = page(client, **filters, query=record.title, group_id=item["group_id"])
            assert detail["markers"] == [item]
    assert page(client, **filters, query="absent")["total"] == 0
    for query in (filters, {}, {"linked_only": True}):
        (item,) = page(client, **query)["markers"]
        assert item["notification_id"] is None and item["camera_id"] is None


def test_notice_reports_missing_index_entries_even_after_the_last_marker_is_evicted(client):
    client.app.state.pipeline_telemetry_store = PipelineTelemetryStore(max_image_markers_per_pipeline=2)
    path = marker(client, "stored", 100)
    record, _ = client.app.state.notifications.store.upsert(
        type="pipelines.event", title="Door", now=100, image_path=path,
        payload={"source": "pipelines", "stored_images": {"main": [{"rel_path": path}]}},
    )
    assert not page(client, notification_id=record.id)["partial"]
    assert not page(client, notification_id=record.id, created_after=101)["partial"]
    marker(client, "newer", 110)
    marker(client, "latest", 120)
    for mode in ("items", "groups", "spatial", "cameras", "bins"):
        focused = page(client, notification_id=record.id, mode=mode)
        assert focused["total"] == 0 and focused["partial"]
        assert not page(client, notification_id="absent", mode=mode)["partial"]


def test_legacy_camera_requires_matching_recorded_event_and_filename(client):
    event = "grp:camera:front_door:wide:session:21"
    marker(client, "12000__front_door__person__group__group_event__update", 12, event_id=event)
    marker(client, "11000__back__cat__pet__event__open", 11, event_id="evt:camera:back:main:7:8")
    marker(client, "10000__front_door__person__group__group_event__update", 10,
           event_id=event, camera_id="explicit")
    marker(client, "9000__wrong__person__group__group_event__update", 9, event_id=event)
    marker(client, "8000__front_door__person__group__group_event__update", 7, event_id=event)
    marker(client, "6000__front_door__person__group__event__update", 6, event_id=event)
    marker(client, "5000__front_door__person__group__group_event__update", 5)
    marker(client, "4000__no_camera__cat__pet__event__open", 4, event_id="evt:camera:no_camera:main:7:8")
    items = page(client)["markers"]
    assert [item["camera_id"] for item in items] == ["front_door", "back", "explicit"] + [None] * 5
    assert not any(item["camera_inferred"] for item in items)
    for mode in ("items", "groups", "spatial", "cameras", "bins"):
        assert page(client, mode=mode, camera_id="front_door", created_before=20)["total"] == 1
    group = page(client, mode="cameras")["groups"][0]
    assert page(client, group_id=group["id"])["markers"] == items[:1]


def test_spatial_groups_separate_floors_and_keep_inferred_sources_distinct(client, monkeypatch):
    def pipeline(name, *sources):
        return SimpleNamespace(
            name=name,
            graph={
                "nodes": [
                    {"operator": "camera.source", "config": {"camera_id": camera}}
                    for camera in sources
                ]
            },
        )

    async def pipelines():
        return [pipeline("alpha", "front"), pipeline("beta", "front", "back")]

    monkeypatch.setattr(client.app.state.config_store, "list_pipelines", pipelines)
    marker(client, "newest", 60, camera_id="front", world=POINT)
    marker(client, "same", 50, camera_id="front", world={**POINT, "x": -0.05})
    marker(client, "upstairs", 40, camera_id="front", world={**POINT, "composition_id": "other"})
    marker(client, "camera", 30, camera_id="front", world={"x": 1, "z": 2})
    marker(client, "inferred", 20)
    marker(client, "ambiguous", 10, "beta")
    assert page(client, camera_id="front")["total"] == 4
    assert page(client, camera_id="front", include_inferred=True)["total"] == 5
    groups = page(client, mode="spatial", include_inferred=True)["groups"]
    assert [g["count"] for g in groups] == [2, 1, 1, 1, 1]
    assert groups[2]["markers"][0]["world"] is None
    assert groups[3]["markers"][0]["camera_inferred"]
    assert groups[4]["markers"][0]["camera_id"] is None
    cameras = page(client, mode="cameras", include_inferred=True)["groups"]
    assert [g["count"] for g in cameras] == [4, 1, 1]
    for group in [*groups, *cameras]:
        assert page(client, group_id=group["id"], include_inferred=True)["total"] == group["count"]


def test_access_denies_unlinked_and_shared_evidence(restricted_history):  # noqa: F811
    client, records, user = restricted_history
    client.app.state.pipeline_telemetry_store = PipelineTelemetryStore(
        max_image_markers_per_pipeline=5
    )
    for name in [*records, "unlinked"]:
        marker(client, name, 100, camera_id="other", world=POINT)
    assert client.get(ENDPOINT).status_code == 403
    auth = client.app.state.auth.store
    auth.upsert_grant(
        user_id=user,
        action="core:pipelines:read",
        resource_type="core:global",
        include=["*"],
        exclude=[],
    )
    visible = page(client)
    assert visible["total"] == 1
    (allowed,) = visible["markers"]
    assert allowed["notification_id"] == records["allowed"].id
    assert allowed["camera_id"] == "allowed" and allowed["world"] is None
    assert page(client, mode="bins", created_before=200)["total"] == 1
    bell = {"mode": "spatial", "match_notifications": True}
    assert page(client, **bell, query="allowed")["total"] == 1
    assert page(client, **bell, query="private")["total"] == 0
    store = client.app.state.notifications.store
    store._conn.execute(
        "UPDATE notification SET image_path=? WHERE id=?",
        ("evidence/allowed.jpg", records["private"].id),
    )
    assert page(client, group_id=allowed["group_id"])["total"] == 0
    assert page(client, **bell, query="allowed")["total"] == 0
    store._conn.execute(
        "UPDATE notification SET image_path=? WHERE id=?",
        ("evidence/private.jpg", records["private"].id),
    )
    assert page(client, mode="groups")["total"] == 1
    auth.upsert_grant(
        user_id=user,
        action="core:notifications:read",
        resource_type="core:global",
        include=["*"],
        exclude=["*"],
    )
    denied = page(client, mode="spatial")
    assert denied["total"] == 0 and not denied["partial"]
    assert page(client, **bell) == {**denied, "matched_notifications": True}


def test_invalid_requests(client):
    for options in [
        {"created_after": 30, "created_before": 30},
        {"created_before": "nan"},
        {"cursor": "invalid"},
        {"mode": "bins"},
        {"notification_id": ""},
        {"notification_id": "x" * 257},
        {"bins": 513},
        {"limit": 201},
        {"group_id": "invalid"},
        {"group_id": ["c" + "0" * 32] * 65},
        {"mode": "spatial", "match_notifications": True, "data_filter": "invalid"},
        {"mode": "bins", "match_notifications": True, "created_before": 200},
    ]:
        assert client.get(ENDPOINT, params=options).status_code == 422


def test_numeric_buckets_respect_absolute_interval_and_histogram(client):
    now = int(time.time() // 60) * 60
    store = client.app.state.pipeline_telemetry_store
    for minutes in (1, 2, 3):
        assert store.observe_numeric(
            "alpha", "source", "vision.confidence", minutes / 10, now_s=now - minutes * 60
        )
    query = {
        "metric_id": "vision.confidence",
        "created_after": now - 120,
        "created_before": now - 60,
    }
    endpoint = "/api/pipelines/telemetry/all/numeric"
    (series,) = client.get(endpoint, params=query).json()["series"]
    assert series["total_count"] == sum(series["histogram_bins"]) == 1
    assert series["points"][0]["bucket_start_s"] == now - 120
    assert series["total_avg"] == pytest.approx(0.2)
    query["created_after"] = now
    assert client.get(endpoint, params=query).status_code == 422


def test_partial_minute_filters_by_bucket_start_but_photos_by_exact_time(client):
    start = int(time.time() // 60) * 60 - 360
    store = client.app.state.pipeline_telemetry_store
    metric = "vision.confidence"
    assert store.observe_numeric("alpha", "source", metric, 0.8, now_s=start + 50)
    marker(client, "photo", start + 50)
    for lower, upper, buckets, photos in [(0, 20, 1, 0), (20, 320, 0, 1)]:
        bounds = {"created_after": start + lower, "created_before": start + upper}
        response = client.get(
            "/api/pipelines/telemetry/all/numeric", params={**bounds, "metric_id": metric}
        )
        series = response.json()["series"]
        assert sum(item["total_count"] for item in series) == buckets
        assert all(item["bucket_seconds"] == 60 for item in series)
        assert page(client, **bounds)["total"] == photos


def test_origin_survives_checkpoint_and_reduced_retention(client):
    marker(client, "first", 1, camera_id="old")
    marker(client, "second", 2, camera_id="front", world=POINT)
    marker(client, "bad-location", 3, world={**POINT, "z": float("nan")})
    checkpoint = client.app.state.pipeline_telemetry_store.dump_checkpoint_bytes()
    restored = PipelineTelemetryStore(max_image_markers_per_pipeline=2)
    restored.load_checkpoint_bytes(checkpoint)
    client.app.state.pipeline_telemetry_store = restored
    data = page(client)
    assert data["partial"] and data["total"] == 2
    last, previous = data["markers"]
    assert previous["camera_id"] == "front" and previous["world"] == POINT
    assert last["world"] is None and last["camera_id"] is None
    assert page(client, created_after=3)["partial"] is False


def test_stored_dimensions_survive_retention_and_grouping_without_files(client):
    marker(client, "dropped", 1, image_width=11, image_height=12)
    marker(client, "tall", 2, event_id="one", camera_id="front", image_width=45, image_height=91)
    marker(client, "legacy", 3, event_id="one")
    marker(client, "wide", 4, event_id="one", image_width=921, image_height=64)
    saved = client.app.state.pipeline_telemetry_store.dump_checkpoint_bytes()
    restored = PipelineTelemetryStore(max_image_markers_per_pipeline=3)
    restored.load_checkpoint_bytes(saved)
    client.app.state.pipeline_telemetry_store = restored
    items = page(client)["markers"]
    (group,) = page(client, mode="groups")["groups"]
    assert group["markers"] == items
    assert [(m["image_width"], m["image_height"]) for m in items] == [(921, 64), (None, None), (45, 91)]
    assert items[-1]["camera_id"] == "front"


def test_dimensions_trailer_is_independent_of_origin_and_requires_valid_pairs(client):
    marker(client, "wide", 1, image_width=320, image_height=40)
    marker(client, "missing-height", 2, image_width=300)
    marker(client, "zero", 3, image_width=0, image_height=400)
    marker(client, "overflow", 4, image_width=2**32, image_height=1)
    checkpoint = client.app.state.pipeline_telemetry_store.dump_checkpoint_bytes()
    restored = PipelineTelemetryStore()
    restored.load_checkpoint_bytes(checkpoint)
    client.app.state.pipeline_telemetry_store = restored
    items = page(client)["markers"]
    assert (items[-1]["image_width"], items[-1]["image_height"]) == (320, 40)
    assert all(m["image_width"] is None and m["image_height"] is None for m in items[:-1])


def test_prior_checkpoint_has_no_implied_origin():
    store = PipelineTelemetryStore()
    store.record_image_marker("alpha", node_id="store", ts_s=1, rel_path="evidence/a.jpg")
    old = store.dump_checkpoint_bytes()
    raw = zlib.decompress(old[len(_PERSIST_MAGIC) :])
    # Legacy v4 checkpoints have no flag 2 and no trailing provenance fields.
    assert raw[4:8] == bytes(4)
    store.load_checkpoint_bytes(old)
    (marker,) = store.list_image_markers("alpha")
    assert marker["rel_path"] == "evidence/a.jpg" and "camera_id" not in marker
    assert "image_width" not in marker and "image_height" not in marker


def test_new_generations_do_not_merge_reused_event_ids_across_restarts(client):
    for index, (instance, generation) in enumerate([("a", 1), ("a", 2), ("a", 2), ("b", 2)]):
        marker(
            client,
            str(index),
            10 + index,
            event_id="reused",
            capture_evidence={"capture_instance": instance, "generation": generation},
        )
    before = page(client, mode="groups")
    assert [item["count"] for item in before["groups"]] == [1, 2, 1]
    store = client.app.state.pipeline_telemetry_store
    store.load_checkpoint_bytes(store.dump_checkpoint_bytes())
    assert page(client, mode="groups") == before


def test_sampling_preserves_endpoints_and_counts_whole_interval():
    store = PipelineTelemetryStore()
    for index in range(79):
        for name, value in [("a", 0.2), ("b", 0.6)]:
            assert store.observe_numeric(
                name, "node", "vision.confidence", value, now_s=600 + index * 60
            )
    result = store.snapshot_numeric_metric_aggregate(
        "vision.confidence",
        now_s=5400,
        max_points=50,
        created_after=660,
        created_before=5280,
    )
    points = result["points"]
    assert len(points) == 50
    assert (points[0]["bucket_start_s"], points[-1]["bucket_start_s"]) == (660, 5220)
    assert result["total_count"] == 77
    assert result["total_avg"] == pytest.approx(0.6)
    assert sum(result["histogram_bins"]) == 154


def test_notice_with_multiple_sources_cannot_relabel_a_capture(client):
    first = marker(client, "first", 1)
    second = marker(client, "second", 2)
    direct = marker(client, "direct", 3, camera_id="front")
    store = client.app.state.notifications.store
    store.upsert(
        type="pipelines.event",
        title="Multiple cameras",
        payload={
            "access_scope": {"camera_ids": ["front", "back"]},
            "stored_images": {
                "main": [{"rel_path": first}, {"rel_path": second, "camera_id": "back"}]
            },
            "data": {"camera_id": "front", "camera_name": "Front door"},
            "world": POINT,
        },
    )
    store.upsert(
        type="pipelines.event",
        title="Changed camera",
        image_path=direct,
        payload={
            "data": {"camera_id": "back", "camera_name": "Back door"},
            "world": POINT,
        },
    )
    newest, middle, oldest = page(client, linked_only=True)["markers"]
    assert (newest["camera_id"], middle["camera_id"], oldest["camera_id"]) == (
        "front",
        "back",
        None,
    )
    for item in (newest, middle, oldest):
        assert item["camera_name"] is None and item["world"] is None


def test_notice_filter_is_exact_in_every_mode_with_and_without_a_period(client, monkeypatch):
    first = marker(client, "old", 10.125, event_id="common")
    shared = marker(client, "shared", 20.125, event_id="common")
    last = marker(client, "new", 30.125, event_id="common")
    adjacent = marker(client, "adjacent", 20.125, event_id="common")
    marker(client, "unlinked", 20.125, event_id="common", camera_id="same")
    store = client.app.state.notifications.store

    def notify(title, paths):
        record, _ = store.upsert(
            type="pipelines.event",
            title=title,
            image_path=paths[0],
            payload={
                "data": {"camera_id": "same", "camera_name": title},
                "stored_images": {"main": [{"rel_path": path} for path in paths]},
                "world": POINT,
            },
        )
        return record.id

    selected = notify("Selected", [first, shared, last])
    neighbor = notify("Neighbor", [adjacent, shared])
    # The generic overview does not assign an ambiguous link to either notice.
    generic = page(client)
    assert not next(row for row in generic["markers"] if row["rel_path"] == shared)[
        "notification_id"
    ]
    monkeypatch.setattr(
        store,
        "visit_capture_references",
        lambda *args, **kwargs: pytest.fail(
            "A focused owner lookup should read only the requested notice."
        ),
    )

    query = {"notification_id": selected}
    interval = {"created_after": 20.125, "created_before": 30.125}
    summary = page(client, **query, limit=1)
    assert (summary["total"], summary["earliest_ts"], summary["markers"][0]["ts"]) == (
        3,
        10.125,
        30.125,
    )
    tail = page(client, **query, cursor=summary["next_cursor"])
    assert [row["rel_path"] for row in tail["markers"]] == [shared, first]
    assert tail["total"] == 3 and tail["next_cursor"] is None
    assert page(client, **query, mode="bins", bins=2)["bins"] == [1, 2]
    assert page(client, **query, mode="bins", bins=2, **interval)["bins"] == [1, 0]
    assert page(client, **query, mode="bins", bins=3, created_after=10.125, created_before=40.125)[
        "bins"
    ] == [1, 1, 1]
    assert page(client, **query, camera_id="other")["total"] == 0
    assert page(client, **query, pipeline_name="other")["total"] == 0
    assert page(client, **query, linked_only=True)["total"] == 3

    for mode in ("items", "groups", "cameras", "spatial"):
        for bounds, expected in [({}, [last, shared, first]), (interval, [shared])]:
            data = page(client, **query, mode=mode, **bounds)
            assert data["total"] == len(expected)
            if mode == "items":
                rows = data["markers"]
            else:
                assert data["group_count"] == 1
                (group,) = data["groups"]
                assert group["count"] == len(expected)
                rows = group["markers"]
                assert page(client, **query, group_id=group["id"], **bounds)["total"] == len(
                    expected
                )
            assert [row["rel_path"] for row in rows] == expected
            assert {row["notification_id"] for row in rows} == {selected}
            assert {row["camera_name"] for row in rows} == {"Selected"}

    other = page(client, notification_id=neighbor)
    assert {row["rel_path"] for row in other["markers"]} == {adjacent, shared}
    assert {row["camera_name"] for row in other["markers"]} == {"Neighbor"}
    assert page(client, **query, group_id=other["markers"][0]["group_id"])["total"] == 0
    store._conn.execute("DELETE FROM notification WHERE id=?", (selected,))
    assert page(client, **query)["total"] == 0


def test_selection_checks_all_references_and_does_not_reveal_private_ids(restricted_history):  # noqa: F811
    client, records, user = restricted_history
    client.app.state.pipeline_telemetry_store = PipelineTelemetryStore(
        max_image_markers_per_pipeline=2
    )
    path = marker(client, "allowed", 2)
    marker(client, "private", 3)
    auth = client.app.state.auth.store
    auth.upsert_grant(
        user_id=user,
        action="core:pipelines:read",
        resource_type="core:global",
        include=["*"],
        exclude=[],
    )
    store = client.app.state.notifications.store
    allowed = records["allowed"]
    alternate, _ = store.upsert(
        type="pipelines.event", title="Also allowed", image_path=path, payload=allowed.payload
    )
    filtered = {"match_notifications": True, "linked_only": True, "query": "also"}
    assert page(client, **filtered)["markers"][0]["notification_id"] == alternate.id
    for identifier in (allowed.id, alternate.id):
        result = page(client, notification_id=identifier)
        assert result["total"] == 1
        assert result["markers"][0]["notification_id"] == identifier
        assert page(client, mode="bins", bins=2, notification_id=identifier)["bins"] == [1, 0]

    # Even a non-cover reference in a forbidden notice protects the same file.
    private, _ = store.upsert(
        type="pipelines.event",
        title="Hidden",
        payload={
            **records["private"].payload,
            "other": ["/files/" + path],
        },
    )
    for mode in ("items", "groups", "bins", "cameras", "spatial"):
        empty = page(client, notification_id="absent", mode=mode)
        assert empty["total"] == 0 and not empty["partial"]
        if mode != "bins":
            assert page(client, mode=mode, **filtered) == {**empty, "matched_notifications": True}
        for identifier in (allowed.id, records["private"].id, private.id):
            assert page(client, notification_id=identifier, mode=mode) == empty
    store._conn.execute("DELETE FROM notification WHERE id=?", (private.id,))
    assert page(client, notification_id=allowed.id)["total"] == 1
    auth.upsert_grant(
        user_id=user,
        action="core:notifications:read",
        resource_type="core:global",
        include=["*"],
        exclude=["*"],
    )
    assert page(client, notification_id=allowed.id)["total"] == 0
    assert page(client, notification_id=allowed.id, mode="bins", bins=3)["bins"] == [0, 0, 0]
