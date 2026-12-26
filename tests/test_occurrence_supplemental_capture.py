"""A better crop belongs to exactly one retained event, never a new notice."""
from concurrent.futures import ThreadPoolExecutor
from functools import partial
from pathlib import Path

import numpy as np
import pytest
from pydantic import ValidationError

from test_activity_media import image_bytes
from test_auth_local import _create_client, _setup_owner
from test_occurrences import contribution
from toposync.runtime.notifications.activity_media import CaptureSettings


@pytest.fixture
def activity(tmp_path, monkeypatch):
    with _create_client(tmp_path, monkeypatch) as client:
        _setup_owner(client)
        runtime = client.app.state.notifications
        notices = []
        runtime.on_live_notification = notices.append

        def call(name, **kwargs):
            return client.portal.call(partial(client.app.state.services.call, "occurrences." + name, **kwargs))

        original = contribution()
        document = call("record", contribution=original, retention_seconds=7200,
                        show_in_app=True, capture_requested=True)
        identifier = document["id"]
        reference = dict(occurrence_id=identifier, privacy_revision=document["privacy_revision"],
            participant_id=original.participant_id, evidence_id=original.evidence_id, observed_at=original.observed_at)
        evidence = original.model_dump(mode="json")
        arguments = dict(reference=reference, evidence=evidence, attempt_id="attempt-1",
            capture=dict(camera_id="front", source_id="detail", capture_instance="other-instance",
                capture_generation=3, frame_sequence=97, observed_at=12.0, source_bbox01=[.2, .3, .4, .6]),
            image=np.full((48, 32, 3), 177, np.uint8))

        def save(**overrides):
            return call("attach_capture", **{**arguments, **overrides})

        def best(read_filter=lambda _: True):
            return call("best_capture", identifier=identifier, read_filter=read_filter)

        def retain(**policy):
            return call("capture", identifier=identifier, evidence=evidence, blob=image_bytes(),
                metadata={"kind": "rectangle", "source_bbox01": [.1, .2, .6, .8]},
                settings=CaptureSettings(captures_enabled=True, capture_retention_hours=1, **policy))

        yield client, document, notices, arguments, save, best, retain


def test_concurrent_attachment_is_idempotent_and_keeps_original_and_single_notice(activity):
    client, document, notices, arguments, save, best, retain = activity
    identifier = document["id"]
    base = "/api/activity/" + identifier
    assert save() is None and best() is None
    original = retain()
    assert best()["id"] == original
    [notice] = client.get("/api/notifications").json()["notifications"]
    assert notice["imageUrl"] == base + "/images/best"
    assert client.get(notice["imageUrl"]).content == image_bytes()
    with ThreadPoolExecutor(max_workers=3) as pool:
        a, b, c = list(pool.map(lambda _: save(), range(3)))
    assert a == b == c and a and a != original
    assert save(capture={**arguments["capture"], "frame_sequence": 98}) is None
    assert save(image=np.zeros_like(arguments["image"])) is None
    assert best()["id"] == a and best(lambda _: False) is None
    images = client.get(base + "/images").json()["images"]
    assert [item["id"] for item in images] == [original, a]
    first, second = images
    assert second["supplemental"] and second["participant_id"] == first["participant_id"]
    assert second["evidence_id"] == first["evidence_id"] and second["source_id"] == "detail"
    assert second["frame_sequence"] == 97 and second["capture_instance"] == "other-instance"
    assert second["clock_domain"] != first["clock_domain"] and second["gap"]
    assert second["position"] is None and second["observed_at"] == 12.0
    assert second["expires_at"] == first["expires_at"] < document["expires_at"]
    assert not any(k.startswith("_") for image in images for k in image)
    assert client.get(base + "/images/" + original).content == image_bytes()
    response = client.get(notice["imageUrl"])
    assert response.status_code == 200 and response.content != image_bytes()
    assert response.content == client.get(base + "/images/" + a).content
    assert response.headers["cache-control"] == "private, no-store"
    detail = client.get(base).json()
    assert detail["occurrence"]["revision"] == document["revision"]
    assert detail["deliveries"] == [] and len(notices) == 1
    assert client.get("/api/notifications").json()["notifications"] == [notice]


def test_closed_or_wrong_source_and_inconsistent_member_cannot_attach(activity):
    client, document, _, arguments, save, best, retain = activity
    original = retain()
    for key, wrong in (("episode_id", "other"), ("member_id", "other"), ("capture_instance", "other"),
                       ("capture_generation", 2), ("frame_sequence", 4), ("category", "car")):
        assert save(evidence={**arguments["evidence"], key: wrong}) is None
    for key, wrong in (("participant_id", "other"), ("occurrence_id", "other"),
                       ("privacy_revision", 2), ("evidence_id", "other")):
        assert save(reference={**arguments["reference"], key: wrong}) is None
    for key, wrong in (("source_id", "front-main"), ("camera_id", "garage"), ("observed_at", 9.0)):
        assert save(capture={**arguments["capture"], key: wrong}) is None
    with pytest.raises(ValidationError):
        save(capture={**arguments["capture"], "source_bbox01": [.2, .9, .7, .5]})
    with pytest.raises(ValidationError):
        save(capture={**arguments["capture"], "participant_id": "other"})
    closed = client.portal.call(partial(client.app.state.notifications.record_occurrence,
        contribution("end", lifecycle="CLOSE", observed_at=15.0, frame_sequence=2), retention_seconds=7200))
    assert closed["status"] == "CLOSE" and closed["id"] == document["id"]
    assert save() is None and best()["id"] == original


def test_revocation_scrubs_supplement_only_and_denies_old_url(activity, monkeypatch):
    client, document, _, _, save, best, retain = activity
    original = retain()
    attachment = save()
    base = "/api/activity/" + document["id"]
    runtime = client.app.state.notifications
    old = Path.unlink

    def blocked(path, **kwargs):
        if path.suffix == ".webp":
            raise PermissionError("locked")
        old(path, **kwargs)

    with monkeypatch.context() as patch:
        patch.setattr(Path, "unlink", blocked)
        response = client.post(base + "/revoke-enrichment", json={"expected_revision": document["revision"]})
    assert response.status_code == 200
    assert best()["id"] == original and save() is None
    assert client.get(base + "/images/" + attachment).status_code == 404
    assert client.get(base + "/images/best").content == image_bytes()
    [image] = client.get(base + "/images").json()["images"]
    assert image["id"] == original
    runtime.activity_media.maintain()
    assert len(list(runtime.activity_media.storage.files_dir.rglob("*.webp"))) == 1


def test_expiry_and_scoped_access_are_checked_at_read_time(activity):
    client, document, _, _, save, best, retain = activity
    retain()
    attachment = save()
    metadata = best()
    media = client.app.state.notifications.activity_media
    identifier = document["id"]
    assert media.best(identifier, privacy_revision=1, now=metadata["expires_at"]) is None
    assert media.read(identifier, attachment, privacy_revision=1, now=metadata["expires_at"]) is None
    assert media.read(identifier, attachment) is None
    assert media.read(identifier, attachment, privacy_revision=2) is None
    client.post("/api/access/users", json={"username": "limited", "display_name": "Viewer",
        "role": "member", "password": "password123"})
    assert client.post("/api/auth/login", json={"username": "limited", "password": "password123",
        "device_label": "test"}).status_code == 200
    for suffix in ("", "/best", "/" + attachment):
        assert client.get(f"/api/activity/{identifier}/images{suffix}").status_code == 404


def test_capture_budget_cannot_evict_original(activity):
    _, _, _, _, save, best, retain = activity
    original = retain(capture_max_bytes_per_event=65536, capture_profile="intermediate")
    assert save(image=np.random.default_rng(2).integers(0, 256, (640, 640, 3), dtype=np.uint8)) is None
    assert best()["id"] == original


def test_permission_change_during_encoding_blocks_publication(activity, monkeypatch):
    client, document, _, _, save, best, retain = activity
    from toposync.runtime.pipelines import activity_capture
    original = retain()
    encode = activity_capture.encode_capture

    def revoke(*args):
        result = encode(*args)
        client.app.state.notifications.occurrences.revoke_enrichment(
            document["id"], expected_revision=document["revision"])
        return result

    monkeypatch.setattr(activity_capture, "encode_capture", revoke)
    assert save() is None and best()["id"] == original


def test_replaced_files_never_count_as_verified_captures(activity):
    client, document, _, _, save, best, retain = activity
    original = retain()
    attachment = save()
    media = client.app.state.notifications.activity_media
    base = "/api/activity/" + document["id"]

    def replace_contents(identifier):
        row = media.storage._conn.execute("SELECT rel_path FROM activity_image WHERE id=?", (identifier,)).fetchone()
        path = media.storage.files_dir / row["rel_path"]
        path.write_bytes(b"x" * path.stat().st_size)

    replace_contents(attachment)
    assert save() is None
    assert best()["id"] == original
    assert client.get(base + "/images/" + attachment).status_code == 404
    replace_contents(original)
    assert save(attempt_id="another") is None and best() is None
    assert client.get(base + "/images/best").status_code == 404


@pytest.mark.parametrize("keep_first", [True, False])
def test_existing_media_migration_keeps_prior_cursors_and_legacy_writes(tmp_path, keep_first):
    from toposync.runtime.notifications.activity_media import ActivityMediaStore
    from toposync.runtime.pipelines.storage import PipelineStorageManager

    storage = PipelineStorageManager(data_dir=tmp_path, files_dir=tmp_path / "files")
    try:
        connection = storage._conn
        connection.executescript("""
            CREATE TABLE activity_image (
                sequence INTEGER PRIMARY KEY AUTOINCREMENT,
                id TEXT NOT NULL UNIQUE, occurrence_id TEXT NOT NULL,
                observed_at REAL NOT NULL, expires_at REAL NOT NULL,
                rel_path TEXT NOT NULL, metadata TEXT NOT NULL
            );
            CREATE INDEX activity_image_occurrence ON activity_image(occurrence_id,sequence);
            INSERT INTO activity_image VALUES(17,'first','event',100,999,'first.webp','{}');
            INSERT INTO activity_image VALUES(28,'last','event',101,999,'last.webp','{}');
            DELETE FROM activity_image WHERE sequence=28;
        """)
        if not keep_first:
            connection.execute("DELETE FROM activity_image")
        ActivityMediaStore(storage)
        ActivityMediaStore(storage)
        connection.execute("""INSERT INTO activity_image
            (id,occurrence_id,observed_at,expires_at,rel_path,metadata)
            VALUES('next','event',102,999,'next.webp','{}')""")
        records = connection.execute("SELECT sequence,id FROM activity_image ORDER BY sequence").fetchall()
        assert [tuple(row) for row in records] == ([(17, "first")] if keep_first else []) + [(29, "next")]
    finally:
        storage.close()


def test_legacy_reader_cannot_project_private_media_and_revocation_survives_restart(activity):
    import json

    client, document, _, _, save, best, retain = activity
    original = retain()
    attachment = save()
    runtime = client.app.state.notifications
    index = runtime.activity_media.storage._conn
    # The previous release only joins by occurrence_id, then publishes all of metadata.
    rows = index.execute("SELECT id,metadata FROM activity_image WHERE occurrence_id=?", (document["id"],)).fetchall()
    assert [row["id"] for row in rows] == [original]
    assert not any(key.startswith("_") for key in json.loads(rows[0]["metadata"]))
    runtime.occurrences.revoke_enrichment(document["id"], expected_revision=document["revision"])
    assert best()["id"] == original
    runtime.reconcile_supplements()
    assert not index.execute("SELECT 1 FROM activity_image WHERE id=?", (attachment,)).fetchone()
    assert runtime.activity_media.read(document["id"], original) == image_bytes()
