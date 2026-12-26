"""Event image sequences indexed beside the existing pipeline storage catalogue."""
from __future__ import annotations

import hashlib
import json
import time
from typing import Annotated

from pydantic import BaseModel, ConfigDict, Field, field_validator

from ..pipelines.storage import PipelineStorageLayerLimit, PipelineStorageLimits, build_storage_layer_key
from .occurrences import Identifier, Timestamp


MEDIA_PIPELINE = "activity-media"
_MAX_CAPTURES = 3600
# Originals remain visible after enrichment is revoked. A supplemental image
# requires the current privacy revision, including after a deferred deletion.
_VISIBLE = "(i.privacy_revision IS NULL OR i.privacy_revision=?)"
_Unit = Annotated[float, Field(ge=0, le=1, strict=True)]


def _identifier(parts):
    return hashlib.sha256(json.dumps(parts).encode()).hexdigest()


class SupplementalCapture(BaseModel):
    """A producer-verified crop of the original participant on another source."""
    model_config = ConfigDict(extra="forbid", allow_inf_nan=False)
    attempt_id: Identifier
    camera_id: Identifier
    source_id: Identifier
    capture_instance: Identifier
    capture_generation: int = Field(ge=0, strict=True)
    frame_sequence: int = Field(ge=0, strict=True)
    observed_at: Timestamp
    source_bbox01: tuple[_Unit, _Unit, _Unit, _Unit]

    @field_validator("source_bbox01")
    @classmethod
    def ordered_box(cls, box):
        if not (box[0] < box[2] and box[1] < box[3]):
            raise ValueError("Invalid subject bounds")
        return box


class CaptureSettings(BaseModel):
    model_config = ConfigDict(extra="forbid", allow_inf_nan=False)
    captures_enabled: bool = False
    capture_rate: int = Field(default=2, ge=1, le=3, strict=True)
    capture_profile: str = Field(default="light", pattern="^(light|intermediate)$")
    capture_retention_hours: float = Field(default=24, ge=1, le=8784)
    capture_max_bytes_per_event: int = Field(default=64 * 1024 * 1024, ge=65536, le=1024 * 1024 * 1024)


class ActivityImageCleanupPending(OSError):
    """Storage recorded a deferred deletion for the next maintenance pass."""


class ActivityMediaStore:
    def __init__(self, storage):
        self.storage = storage
        with storage._lock:
            self._prepare_images(storage._conn)

    @staticmethod
    def _prepare_images(connection):
        """Legacy readers only query occurrence_id and project the entire metadata JSON.

        Keep private attachments out of that projection, even if the installation
        reverts to an older reader. The storage ledger and its expiry remain shared.
        """
        connection.execute("BEGIN IMMEDIATE")
        try:
            connection.execute("""CREATE TABLE IF NOT EXISTS activity_capture_failure (
                occurrence_id TEXT PRIMARY KEY, expires_at REAL NOT NULL
            )""")
            columns = {row["name"] for row in connection.execute("PRAGMA table_info(activity_image)")}
            legacy = columns and "supplement_for" not in columns
            if legacy:
                connection.execute("ALTER TABLE activity_image RENAME TO activity_image_previous")
            connection.execute("""CREATE TABLE IF NOT EXISTS activity_image (
                sequence INTEGER PRIMARY KEY AUTOINCREMENT,
                id TEXT NOT NULL UNIQUE, occurrence_id TEXT,
                observed_at REAL NOT NULL, expires_at REAL NOT NULL,
                rel_path TEXT NOT NULL, metadata TEXT NOT NULL,
                supplement_for TEXT, privacy_revision INTEGER, capture_context TEXT,
                CHECK ((occurrence_id IS NOT NULL AND supplement_for IS NULL AND privacy_revision IS NULL)
                    OR (occurrence_id IS NULL AND supplement_for IS NOT NULL AND privacy_revision IS NOT NULL
                        AND privacy_revision > 0))
            )""")
            if legacy:
                # Preserve cursors beyond the last surviving image, including an empty index.
                connection.execute("""INSERT INTO activity_image
                    (sequence,id,occurrence_id,observed_at,expires_at,rel_path,metadata)
                    SELECT sequence,id,occurrence_id,observed_at,expires_at,rel_path,metadata
                    FROM activity_image_previous""")
                connection.execute("""UPDATE sqlite_sequence SET seq=max(seq, coalesce(
                    (SELECT seq FROM sqlite_sequence WHERE name='activity_image_previous'),0))
                    WHERE name='activity_image'""")
                connection.execute("DROP TABLE activity_image_previous")
            connection.execute("""CREATE INDEX IF NOT EXISTS activity_image_occurrence
                ON activity_image(occurrence_id, sequence)""")
            connection.execute("""CREATE INDEX IF NOT EXISTS activity_image_supplement
                ON activity_image(supplement_for, sequence) WHERE supplement_for IS NOT NULL""")
            connection.execute("COMMIT")
        except BaseException:
            connection.execute("ROLLBACK")
            raise

    def failed(self, identifier, expires_at):
        with self.storage._lock:
            self.storage._conn.execute("INSERT OR IGNORE INTO activity_capture_failure VALUES (?, ?)",
                                       (identifier, expires_at))

    def capture_state(self, document, page, *, now=None):
        now = time.time() if now is None else now
        if any(item["available"] for item in page["images"]):
            return "available"
        if page["images"]:
            return "expired" if all(item["expires_at"] <= now for item in page["images"]) else "unavailable"
        if "capture_requested" not in document:
            return "unknown"
        if not document["capture_requested"]:
            return "text_only"
        with self.storage._lock:
            failure = self.storage._conn.execute(
                "SELECT 1 FROM activity_capture_failure WHERE occurrence_id=?", (document["id"],)).fetchone()
        if failure:
            return "failed"
        return "pending" if now - document["created_at"] < 30 else "unavailable"

    def add(self, document, evidence, blob, metadata, settings, *, now=None):
        now = time.time() if now is None else now
        key = [document["id"], evidence["evidence_id"], evidence["participant_id"], metadata["kind"]]
        saved = {k: v for k, v in metadata.items() if not k.startswith("_") and k != "supplemental"}
        context = {}
        if saved.get("source_bbox01"):
            context["member_id"] = evidence.get("member_id")
            context["settings"] = settings.model_dump(include=set(CaptureSettings.model_fields))
        return self._store(document, key, evidence, blob, saved, settings, now, context)

    def attach(self, document, reference, original, capture: SupplementalCapture, blob, encoded, *, now):
        settings = CaptureSettings.model_validate(original["settings"])
        if not settings.captures_enabled or now >= original["expires_at"]:
            return None
        key = [document["id"], capture.attempt_id, reference.evidence_id]
        evidence = {**capture.model_dump(exclude={"attempt_id", "source_bbox01"}),
            "evidence_id": reference.evidence_id, "participant_id": reference.participant_id,
            # The second source is an isolated frame, not another observation
            # on the original source's clock or a new interval of presence.
            "clock_domain": _identifier([capture.camera_id, capture.source_id,
                                         capture.capture_instance, capture.capture_generation]), "gap": True}
        metadata = {**encoded, "kind": "rectangle", "supplemental": True,
            "source_bbox01": list(capture.source_bbox01)}
        return self._store({**document, "expires_at": min(document["expires_at"], original["expires_at"])},
                           key, evidence, blob, metadata, settings, now,
                           {"frame": capture.model_dump(mode="json")}, privacy_revision=reference.privacy_revision)

    def _store(self, document, key, evidence, blob, metadata, settings, now, context, *, privacy_revision=None):
        identifier = _identifier(key)
        if metadata.get("source_bbox01"):
            context["sha256"] = hashlib.sha256(blob).hexdigest()
        manager = self.storage
        with manager._lock:
            existing = manager._conn.execute("""SELECT i.expires_at, i.rel_path, i.capture_context, i.privacy_revision, s.status, s.size_bytes FROM activity_image i
                LEFT JOIN storage_object s ON s.rel_path=i.rel_path WHERE i.id=?""", (identifier,)).fetchone()
            if existing:
                if (existing["status"] != "active" or existing["expires_at"] <= now
                        or self._verified_blob(existing) is None):
                    return None
                if privacy_revision is not None and (existing["privacy_revision"] != privacy_revision
                        or json.loads(existing["capture_context"]) != context):
                    return None
                return identifier
            layer = build_storage_layer_key(node_id=document["id"], layer_label="captures", artifact_name="capture")
            if privacy_revision is not None:
                # Optional media may never displace the original under quota pressure.
                total, used, count = manager._conn.execute("""
                    SELECT coalesce(sum(size_bytes),0), coalesce(sum(size_bytes) FILTER (WHERE layer_key=?),0),
                           (SELECT count(*) FROM activity_image WHERE occurrence_id=?2 OR supplement_for=?2) FROM storage_object
                    WHERE pipeline_name=? AND status='active'
                """, (layer, document["id"], MEDIA_PIPELINE)).fetchone()
                maximum = manager.settings.default_max_bytes_per_pipeline
                if (count >= _MAX_CAPTURES or used + len(blob) > settings.capture_max_bytes_per_event
                        or (maximum > 0 and total + len(blob) > maximum)):
                    return None
            if len(blob) > settings.capture_max_bytes_per_event:
                raise ValueError("Capture exceeds the event storage budget")
            limits = PipelineStorageLimits(
                max_bytes_per_pipeline=manager.settings.default_max_bytes_per_pipeline,
                min_free_bytes=manager.settings.min_free_bytes,
                layer_limits={layer: PipelineStorageLayerLimit(max_bytes=settings.capture_max_bytes_per_event, max_files=_MAX_CAPTURES)})
            stored = manager.store_blob(compact=True, pipeline_name=MEDIA_PIPELINE, node_id=document["id"],
                artifact_name="capture", layer_label="captures", filename_hint=identifier,
                ext=".webp", mime_type="image/webp", blob=blob, frame_ts=evidence["observed_at"], limits=limits)
            expires = min(document["expires_at"], now + settings.capture_retention_hours * 3600)
            # Only the recorder's validated evidence supplies source, clock and position.
            saved = {**metadata, **{key: evidence.get(key) for key in (
                "evidence_id", "participant_id", "camera_id", "source_id", "clock_domain", "observed_at",
                "capture_instance", "capture_generation", "frame_sequence", "gap", "position",
                "coordinate_reference", "mapping_revision", "position_error_metres")}}
            try:
                manager._conn.execute("""INSERT INTO activity_image
                    (id,occurrence_id,observed_at,expires_at,rel_path,metadata,supplement_for,privacy_revision,capture_context)
                    VALUES(?,?,?,?,?,?,?,?,?)""",
                    (identifier, document["id"] if privacy_revision is None else None,
                     evidence["observed_at"], expires, stored.rel_path, json.dumps(saved, allow_nan=False),
                     document["id"] if privacy_revision is not None else None, privacy_revision,
                     json.dumps(context, allow_nan=False) if context else None))
            except Exception:
                rows = manager._conn.execute("SELECT id,seq,rel_path,size_bytes FROM storage_object WHERE rel_path=?",
                                             (stored.rel_path,)).fetchall()
                manager._delete_rows_locked(rows, deleted=[], pending=[])
                raise
            manager._conn.execute("DELETE FROM activity_capture_failure WHERE occurrence_id=?", (document["id"],))
            manager._conn.execute("""DELETE FROM activity_image WHERE (occurrence_id=?1 OR supplement_for=?1)
                AND sequence NOT IN (SELECT sequence FROM activity_image WHERE occurrence_id=?1 OR supplement_for=?1
                ORDER BY sequence DESC LIMIT ?2)""", (document["id"], _MAX_CAPTURES))
        return identifier

    def _verified_blob(self, row):
        try:
            if not self._available(row):
                return None
            blob = self.storage._absolute_path_for_rel_path(row["rel_path"]).read_bytes()
        except FileNotFoundError:
            return None
        digest = json.loads(row["capture_context"] or "{}").get("sha256")
        if len(blob) != row["size_bytes"] or (digest and hashlib.sha256(blob).hexdigest() != digest):
            return None
        return blob

    def _available(self, row):
        try:
            path = self.storage._absolute_path_for_rel_path(row["rel_path"])
            return path.is_file() and path.stat().st_size == row["size_bytes"] > 0
        except FileNotFoundError:
            return False

    def _item(self, row, now):
        metadata = json.loads(row["metadata"])
        return {**metadata, "id": row["id"], "sequence": row["sequence"], "expires_at": row["expires_at"],
            "size_bytes": row["size_bytes"], "available": row["status"] == "active"
                and row["expires_at"] > now and self._available(row)}

    def best(self, occurrence_id, *, privacy_revision, now=None):
        now = time.time() if now is None else now
        with self.storage._lock:
            rows = self.storage._conn.execute(f"""
                SELECT i.*, s.status, s.size_bytes FROM activity_image i JOIN storage_object s ON s.rel_path=i.rel_path
                WHERE (i.occurrence_id=?1 OR i.supplement_for=?1) AND i.expires_at>? AND s.status='active' AND {_VISIBLE}
                ORDER BY i.privacy_revision IS NOT NULL DESC, i.sequence DESC
            """, (occurrence_id, now, privacy_revision))
            for row in rows:
                item = self._item(row, now)
                if item["available"] and self._verified_blob(row) is not None:
                    return item
        return None

    def page(self, occurrence_id, *, after=0, limit=60, now=None, privacy_revision=None):
        now = time.time() if now is None else now
        if not 1 <= limit <= 120 or after < 0:
            raise ValueError("Invalid image page")
        with self.storage._lock:
            rows = self.storage._conn.execute(f"""SELECT i.*, s.status, s.size_bytes FROM activity_image i
                JOIN storage_object s ON s.rel_path=i.rel_path
                WHERE (i.occurrence_id=?1 OR i.supplement_for=?1) AND i.sequence>? AND {_VISIBLE} ORDER BY i.sequence LIMIT ?""",
                (occurrence_id, after, privacy_revision, limit + 1)).fetchall()
        items = [self._item(row, now) for row in rows[:limit]]
        return {"images": items, "next_cursor": items[-1]["sequence"] if len(rows) > limit else None}

    def read(self, occurrence_id, identifier, *, now=None, privacy_revision=None):
        now = time.time() if now is None else now
        with self.storage._lock:
            row = self.storage._conn.execute(f"""SELECT i.rel_path, i.expires_at, i.capture_context, s.status, s.size_bytes FROM activity_image i
                JOIN storage_object s ON s.rel_path=i.rel_path WHERE (i.occurrence_id=?1 OR i.supplement_for=?1) AND i.id=? AND {_VISIBLE}""",
                (occurrence_id, identifier, privacy_revision)).fetchone()
            if row is None or row["expires_at"] <= now or row["status"] != "active":
                return None
            return self._verified_blob(row)

    def has_images(self, occurrence_id, *, privacy_revision=None):
        with self.storage._lock:
            return self.storage._conn.execute(f"""SELECT 1 FROM activity_image i JOIN storage_object s ON s.rel_path=i.rel_path
                WHERE (i.occurrence_id=?1 OR i.supplement_for=?1) AND i.expires_at>? AND s.status='active' AND {_VISIBLE} LIMIT 1""",
                (occurrence_id, time.time(), privacy_revision)).fetchone() is not None

    def subject_capture(self, reference, *, now):
        """Only a crop bound to the same participant and retained frame qualifies."""
        with self.storage._lock:
            rows = self.storage._conn.execute("""
                SELECT i.rel_path, i.metadata, i.expires_at, i.capture_context, s.size_bytes FROM activity_image i
                JOIN storage_object s ON s.rel_path=i.rel_path
                WHERE i.occurrence_id=? AND i.observed_at=? AND i.expires_at>? AND s.status='active'
            """, (reference.occurrence_id, reference.observed_at, now))
            for row in rows:
                metadata = json.loads(row["metadata"])
                if (metadata.get("participant_id") != reference.participant_id
                        or metadata.get("evidence_id") != reference.evidence_id
                        or metadata.get("supplemental") or not metadata.get("source_bbox01")):
                    continue
                if self._verified_blob(row) is not None:
                    return {**json.loads(row["capture_context"] or "{}"), "expires_at": row["expires_at"]}
        return None

    def supplemental_revisions(self):
        with self.storage._lock:
            return self.storage._conn.execute("""SELECT DISTINCT supplement_for, privacy_revision
                FROM activity_image WHERE supplement_for IS NOT NULL""").fetchall()

    def remove(self, occurrence_id, *, supplements_only=False):
        with self.storage._lock:
            where = "supplement_for=?" if supplements_only else "(occurrence_id=?1 OR supplement_for=?1)"
            rows = self.storage._conn.execute(f"""SELECT s.seq, s.rel_path, s.size_bytes FROM storage_object s
                JOIN activity_image i ON i.rel_path=s.rel_path WHERE {where} AND s.status!='deleted'""",
                (occurrence_id,)).fetchall()
            # Keep failed deletions indexed so maintenance can retry them.
            self._delete_images_locked(rows)
            self.storage._conn.execute(f"DELETE FROM activity_image WHERE {where}", (occurrence_id,))
            if not supplements_only:
                self.storage._conn.execute("DELETE FROM activity_capture_failure WHERE occurrence_id=?", (occurrence_id,))

    def maintain(self, *, now=None, deferred: frozenset[str] = frozenset()):
        now = time.time() if now is None else now
        with self.storage._lock:
            rows = self.storage._conn.execute("""SELECT s.id,s.seq,s.rel_path,s.size_bytes,coalesce(i.occurrence_id,i.supplement_for) AS occurrence_id FROM storage_object s
                LEFT JOIN activity_image i ON i.rel_path=s.rel_path
                WHERE s.pipeline_name=? AND s.status!='deleted' AND (i.id IS NULL OR i.expires_at<=? OR s.status='delete_pending')""",
                (MEDIA_PIPELINE, now)).fetchall()
            # A failed remove has already attempted these files during this sweep.
            if deferred:
                rows = [row for row in rows if row["occurrence_id"] not in deferred]
            self._delete_images_locked(rows)
            self.storage._conn.execute("DELETE FROM activity_image WHERE expires_at<=?", (now,))
            self.storage._conn.execute("DELETE FROM activity_capture_failure WHERE expires_at<=?", (now,))

    def _delete_images_locked(self, rows):
        pending = []
        self.storage._delete_rows_locked(rows, deleted=[], pending=pending)
        if pending:
            raise ActivityImageCleanupPending("Activity image cleanup pending")
