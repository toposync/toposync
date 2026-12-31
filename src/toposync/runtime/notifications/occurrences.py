"""Durable observed occurrences and simulated delivery receipts in the history database."""
from __future__ import annotations

import hashlib
import json
import time
from contextlib import contextmanager
from dataclasses import dataclass
from typing import Annotated, Literal

from pydantic import BaseModel, ConfigDict, Field, TypeAdapter, field_validator, model_serializer, model_validator

from .access import ReadFilter
from .store import NotificationStore, _VISIBLE_PRIORITY_BUCKETS

Identifier = Annotated[str, Field(min_length=1, max_length=256, strict=True, pattern=r"^[^\s*]+$")]
Timestamp = Annotated[float, Field(ge=0, allow_inf_nan=False, strict=True)]
PixelCoordinate = Annotated[float, Field(ge=0, allow_inf_nan=False, strict=True)]
Origins = Annotated[list[tuple[Identifier, Identifier]], Field(max_length=16)]
_VISIT_FIELDS = ("observation_state", "initial_inventory", "continuity_uncertain", "origins", "active_origins")


def suppress_visit_notice(*, reason: str, initial_inventory: bool, suppress_initial_inventory: bool,
                          continuity_uncertain: bool = False) -> bool:
    return continuity_uncertain or reason == "continuity_uncertain" or (initial_inventory and suppress_initial_inventory)


class Scope(BaseModel):
    model_config = ConfigDict(extra="forbid", revalidate_instances="always")
    camera_ids: list[Identifier] = Field(min_length=1, max_length=128)
    area_ids: list[Identifier] = Field(default_factory=list, max_length=128)
    association_scope: Identifier | None = None
    place_fingerprint: str | None = Field(default=None, pattern=r"^[0-9a-f]{64}$")

    @model_serializer(mode="wrap")
    def serialize_scope(self, serializer):
        result = serializer(self)
        if self.place_fingerprint is None:
            # Keep stored scopes and replay hashes from older installations byte-compatible.
            result.pop("place_fingerprint", None)
        return result

    @field_validator("camera_ids", "area_ids")
    @classmethod
    def canonical_identifiers(cls, values):
        return sorted(set(values))


class ExternalRecordingReference(BaseModel):
    """An external recording locator scoped by its containing evidence, without a URL."""
    model_config = ConfigDict(extra="forbid", allow_inf_nan=False, revalidate_instances="always")
    provider: Identifier
    connection_id: Identifier
    resource_id: Identifier
    timestamp: Timestamp
    time_basis: Literal["source_publication", "physical_capture", "provider_observation"]


class ImageBox(BaseModel):
    """Pixel coordinates in the original observation's image space."""

    model_config = ConfigDict(extra="forbid", allow_inf_nan=False, revalidate_instances="always")
    width: int = Field(gt=0, le=2**31 - 1, strict=True)
    height: int = Field(gt=0, le=2**31 - 1, strict=True)
    box: tuple[PixelCoordinate, PixelCoordinate, PixelCoordinate, PixelCoordinate]

    @model_validator(mode="after")
    def inside_image(self):
        x1, y1, x2, y2 = self.box
        if not (x1 < x2 <= self.width and y1 < y2 <= self.height):
            raise ValueError("Observation box must lie within its image")
        return self

    def normalized(self) -> list[float]:
        x1, y1, x2, y2 = self.box
        return [x1 / self.width, y1 / self.height, x2 / self.width, y2 / self.height]


class Contribution(BaseModel):
    model_config = ConfigDict(extra="forbid", allow_inf_nan=False, revalidate_instances="always")
    message_id: Identifier
    objective_id: Identifier
    episode_id: Identifier
    title: str = Field(min_length=1, max_length=512, strict=True)
    kind: Identifier
    scope: Scope
    participant_id: Identifier
    member_id: Identifier
    category: str = Field(min_length=1, max_length=128, strict=True)
    camera_id: Identifier
    source_id: Identifier
    camera_name: str | None = Field(default=None, min_length=1, max_length=256, strict=True)
    source_name: str | None = Field(default=None, min_length=1, max_length=256, strict=True)
    lifecycle: Literal["OPEN", "UPDATE", "CLOSE"]
    observed_at: Timestamp
    started_at: Timestamp | None = None
    clock_domain: Identifier
    evidence_id: Identifier
    capture_instance: Identifier | None = None
    capture_generation: int | None = Field(default=None, ge=0, strict=True)
    frame_sequence: int | None = Field(default=None, ge=0, strict=True)
    image_box: ImageBox | None = None
    image_box_reason: Literal["missing_box", "missing_dimensions", "invalid_box"] | None = None
    position: tuple[float, float] | None = None
    coordinate_reference: Identifier | None = None
    mapping_revision: Identifier | None = None
    position_error_metres: float | None = Field(default=None, ge=0)
    association_reason: str | None = Field(default=None, max_length=256, strict=True)
    gap: bool = False
    observation_state: Literal["observing", "interrupted"] | None = None
    visit_update_sequence: int | None = Field(default=None, ge=1, le=2**63 - 1, strict=True)
    resumable_visit: bool | None = Field(default=None, strict=True)
    reuse_visit_evidence: bool | None = Field(default=None, strict=True)
    initial_inventory: bool | None = Field(default=None, strict=True)
    continuity_uncertain: bool | None = Field(default=None, strict=True)
    origins: Origins | None = None
    active_origins: Origins | None = None
    reason: str = Field(default="observed", min_length=1, max_length=256, strict=True)
    replay: bool = False
    recording_references: list[ExternalRecordingReference] = Field(default_factory=list, max_length=8)

    @model_serializer(mode="wrap")
    def serialize_contribution(self, serializer):
        result = serializer(self)
        # Optional visit fields must not change receipts for pre-existing producers.
        for key in ("visit_update_sequence", *_VISIT_FIELDS, "resumable_visit", "reuse_visit_evidence",
                    "image_box", "image_box_reason"):
            if getattr(self, key) is None:
                result.pop(key, None)
        return result

    @property
    def visit_control(self) -> bool:
        return self.visit_update_sequence is not None and self.lifecycle == "UPDATE" and (
            self.observation_state == "interrupted" or self.reason == "origins_changed"
        )

    @model_validator(mode="after")
    def source_scope(self):
        if self.image_box is not None and self.image_box_reason is not None:
            raise ValueError("An image box cannot also be unavailable")
        if self.resumable_visit and self.visit_update_sequence is None:
            raise ValueError("Visit recovery requires ordered updates")
        if self.reuse_visit_evidence:
            if not (self.resumable_visit and (self.visit_control or self.lifecycle == "CLOSE")):
                raise ValueError("Only a visit control or closure can reference the previous evidence")
            if self.image_box is not None or self.image_box_reason or self.position is not None:
                raise ValueError("A reference to existing evidence cannot supply a new position")
        if self.started_at is not None and self.started_at > self.observed_at:
            raise ValueError("Observed start cannot follow its evidence")
        if self.camera_id not in self.scope.camera_ids:
            raise ValueError("Occurrence contribution is outside the source scope")
        if self.visit_update_sequence is None and any(getattr(self, key) is not None for key in _VISIT_FIELDS):
            raise ValueError("Visit state requires an ordered update")
        if self.observation_state == "interrupted" and self.lifecycle == "OPEN":
            raise ValueError("An interruption cannot open a visit")
        for origins in (self.origins, self.active_origins):
            if origins is not None and (
                len(set(origins)) != len(origins) or any(camera not in self.scope.camera_ids for camera, _ in origins)
            ):
                raise ValueError("Visit origins must be unique and within the source scope")
        if self.active_origins and not set(self.active_origins) <= set(self.origins or ()):
            raise ValueError("Active origins must belong to the visit")
        if self.position is not None and (self.coordinate_reference is None or self.mapping_revision is None):
            raise ValueError("A trajectory position requires its coordinate reference and mapping revision")
        return self


class OccurrenceReference(BaseModel):
    model_config = ConfigDict(extra="forbid", allow_inf_nan=False, revalidate_instances="always")
    occurrence_id: Identifier
    evidence_id: Identifier
    observed_at: Timestamp
    participant_id: Identifier
    privacy_revision: int = Field(ge=1, strict=True)


class Enrichment(OccurrenceReference):
    message_id: Identifier
    kind: Literal["context", "recognition"]
    text: str | None = Field(default=None, min_length=1, max_length=4096, strict=True)
    status: Literal["observed", "not_observed", "unknown"] = "observed"
    reason: str | None = Field(default=None, max_length=256, strict=True)
    identity_occurrence_id: Identifier | None = None

    @model_validator(mode="after")
    def private_identity_stays_in_gallery(self):
        if self.kind == "recognition" and self.text is not None:
            raise ValueError("Recognition revisions reference private gallery review; names are not copied into history")
        if self.kind == "context" and (self.text is None or not self.text.strip()):
            raise ValueError("Context enrichment requires text")
        if self.kind != "recognition" and self.identity_occurrence_id is not None:
            raise ValueError("Only recognition can reference the private gallery")
        return self


@dataclass(frozen=True)
class OccurrenceChange:
    document: dict
    changed: bool
    requested_delivery: str | None = None
    invalidated_notifications: tuple[str, ...] = ()
    sample_admitted: bool = False


class OccurrenceExpirationFailed(RuntimeError):
    """Each successful erase has already committed and needs invalidation."""

    def __init__(self, changes: list[OccurrenceChange], errors: list[Exception]):
        super().__init__("Occurrence expiration incomplete")
        self.changes = changes
        self.errors = errors


class OccurrenceConflict(ValueError):
    pass


def _json(value) -> str:
    return json.dumps(value, sort_keys=True, ensure_ascii=False, allow_nan=False, separators=(",", ":"))


def _digest(value) -> str:
    return hashlib.sha256(_json(value).encode()).hexdigest()


_SCHEMA = """
CREATE TABLE IF NOT EXISTS occurrence (
    id TEXT PRIMARY KEY,
    objective_id TEXT NOT NULL,
    document_json TEXT NOT NULL,
    created_at REAL NOT NULL,
    updated_at REAL NOT NULL,
    expires_at REAL NOT NULL,
    revision INTEGER NOT NULL,
    status TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS occurrence_created ON occurrence(created_at DESC, id);
CREATE INDEX IF NOT EXISTS occurrence_objective ON occurrence(objective_id, status);
CREATE INDEX IF NOT EXISTS occurrence_expiry ON occurrence(expires_at);
CREATE INDEX IF NOT EXISTS occurrence_open ON occurrence(id) WHERE status IN ('OPEN', 'UPDATE');
CREATE TABLE IF NOT EXISTS occurrence_message (
    id TEXT PRIMARY KEY,
    occurrence_id TEXT NOT NULL,
    digest TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS occurrence_revision (
    occurrence_id TEXT NOT NULL,
    revision INTEGER NOT NULL,
    kind TEXT NOT NULL,
    recorded_at REAL NOT NULL,
    evidence_id TEXT,
    PRIMARY KEY(occurrence_id, revision)
);
CREATE INDEX IF NOT EXISTS occurrence_message_owner ON occurrence_message(occurrence_id);
CREATE TABLE IF NOT EXISTS occurrence_visit_cursor (
    occurrence_id TEXT PRIMARY KEY,
    sequence INTEGER NOT NULL,
    digest TEXT NOT NULL,
    observed_at REAL NOT NULL,
    evidence_id TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS occurrence_delivery (
    id TEXT PRIMARY KEY,
    occurrence_id TEXT NOT NULL,
    status TEXT NOT NULL,
    requested_at REAL NOT NULL,
    finished_at REAL,
    reason TEXT
);
CREATE INDEX IF NOT EXISTS occurrence_delivery_owner ON occurrence_delivery(occurrence_id);
"""

# A saturated visit still advances without rewriting thousands of retained samples or
# accumulating one revision per frame. The cursor is committed with the occurrence.
_VISIT_COLUMNS = "visit.sequence AS visit_sequence, visit.observed_at AS visit_time"
_OCCURRENCES = "FROM occurrence LEFT JOIN occurrence_visit_cursor AS visit ON visit.occurrence_id = occurrence.id"


def _read_document(row):
    document = json.loads(row["document_json"])
    if row["visit_sequence"] is not None:
        document["visit_update_sequence"] = row["visit_sequence"]
        document["last_observed_at"] = row["visit_time"]
    return document


class OccurrenceStore:
    maximum_participants = 128
    maximum_evidence = 2048
    maximum_members = 512
    maximum_messages = 4096
    maximum_enrichments = 128

    def __init__(self, notifications: NotificationStore) -> None:
        self.notifications = notifications
        with notifications._lock:
            notifications._conn.executescript(_SCHEMA)

    @contextmanager
    def _transaction(self):
        with self.notifications._lock:
            connection = self.notifications._conn
            connection.execute("BEGIN IMMEDIATE")
            try:
                yield connection
                connection.execute("COMMIT")
            except BaseException:
                connection.execute("ROLLBACK")
                raise

    @staticmethod
    def identifier(objective_id: str, episode_id: str) -> str:
        return _digest([objective_id, episode_id])

    @staticmethod
    def _load(connection, identifier: str):
        row = connection.execute(f"SELECT document_json, {_VISIT_COLUMNS} {_OCCURRENCES} WHERE id = ?",
                                 (identifier,)).fetchone()
        return _read_document(row) if row else None

    @staticmethod
    def _new_receipt(connection, identifier: str, message: BaseModel) -> tuple[str, str] | None:
        key = _digest([identifier, message.message_id])
        digest = _digest(message.model_dump(mode="json", exclude={"replay", "title", "camera_name", "source_name", "recording_references"}))
        previous = connection.execute("SELECT digest FROM occurrence_message WHERE id = ?", (key,)).fetchone()
        if previous:
            if previous["digest"] != digest:
                raise OccurrenceConflict("occurrence_message_changed")
            return None
        return key, digest

    @staticmethod
    def _message_count(connection, identifier: str) -> int:
        return connection.execute("SELECT count(*) FROM occurrence_message WHERE occurrence_id = ?",
                                  (identifier,)).fetchone()[0]

    def _remember(self, connection, identifier: str, receipt: tuple[str, str], *, structural: bool = False) -> bool:
        # Every member can join once and close once. Ordinary messages cannot use this reserve.
        count = self._message_count(connection, identifier)
        if count >= self.maximum_messages:
            if not structural:
                return False
            if count >= self.maximum_messages + 2 * self.maximum_members:
                raise OccurrenceConflict("occurrence_message_capacity")
        key, digest = receipt
        connection.execute("INSERT INTO occurrence_message VALUES (?, ?, ?)", (key, identifier, digest))
        return True

    @staticmethod
    def _save(connection, document: dict, *, now: float, kind: str, evidence_id: str | None = None):
        document["revision"] += 1
        document["updated_at"] = now
        connection.execute("""INSERT INTO occurrence VALUES (?, ?, ?, ?, ?, ?, ?, ?)
            ON CONFLICT(id) DO UPDATE SET document_json=excluded.document_json,
                created_at=excluded.created_at, updated_at=excluded.updated_at, expires_at=excluded.expires_at,
                revision=excluded.revision, status=excluded.status
        """, (document["id"], document["objective_id"], _json(document), document["created_at"], now,
              document["expires_at"], document["revision"], document["status"]))
        connection.execute("INSERT INTO occurrence_revision VALUES (?, ?, ?, ?, ?)",
            (document["id"], document["revision"], kind, now, evidence_id))
        if document["status"] in {"CLOSE", "deleted", "expired"}:
            connection.execute("DELETE FROM occurrence_visit_cursor WHERE occurrence_id = ?", (document["id"],))

    @staticmethod
    def _validated_sample(previous: dict | None, contribution: Contribution) -> dict:
        sample = {key: getattr(contribution, key) for key in (
            "participant_id", "camera_id", "source_id", "observed_at", "started_at", "clock_domain",
            "capture_instance", "capture_generation", "frame_sequence", "position",
            "coordinate_reference", "mapping_revision", "position_error_metres", "association_reason", "gap")}
        sample = json.loads(_json(sample))
        if contribution.image_box is not None:
            sample["image_box"] = contribution.image_box.model_dump(mode="json")
        if contribution.image_box_reason is not None:
            sample["image_box_reason"] = contribution.image_box_reason
        if contribution.recording_references:
            sample["recording_references"] = [reference.model_dump(mode="json")
                                              for reference in contribution.recording_references]
        sample.update({key: getattr(contribution, key) for key in ("camera_name", "source_name")
                       if getattr(contribution, key) is not None})
        if previous is not None:
            # Repeated captures keep their first labels and external recording locators.
            if contribution.visit_update_sequence is not None:
                # The visit can acquire a gap without changing the original capture.
                sample["gap"] = previous.get("gap")
            if contribution.reuse_visit_evidence:
                # Recovery gets an opaque reference, never the retained trajectory.
                for key in ("position", "coordinate_reference", "mapping_revision", "position_error_metres"):
                    if sample[key] is None:
                        sample[key] = previous.get(key)
            elif any(previous.get(key) != sample.get(key) for key in ("image_box", "image_box_reason")):
                raise OccurrenceConflict("occurrence_evidence_changed")
            if any(previous.get(key) != value for key, value in sample.items() if key not in {"camera_name", "source_name", "recording_references"}):
                raise OccurrenceConflict("occurrence_evidence_changed")
            return previous
        return sample

    @staticmethod
    def _interrupt_document(document: dict):
        document["observation_state"] = "interrupted"
        document["coverage"]["gaps"] = True
        if document["duration_status"] in {"observed", "partial"}:
            document["duration_status"] = "interrupted"
        document["duration_seconds"] = None
        if "active_origins" in document:
            document["active_origins"] = []

    @staticmethod
    def _accept_visit(connection, document: dict, contribution: Contribution, member: dict | None, digest: str) -> bool:
        sequence = contribution.visit_update_sequence
        last = document.get("visit_update_sequence")
        if sequence is None and last is None:
            return True
        if document["revision"] and (sequence is None or last is None or member is None):
            # A visit has one stable participant and member, even across cameras.
            raise OccurrenceConflict("occurrence_visit_changed")
        if last is not None:
            if sequence < last:
                return False
            if sequence == last or contribution.visit_control or contribution.reuse_visit_evidence:
                cursor = connection.execute("SELECT digest, evidence_id, observed_at FROM occurrence_visit_cursor WHERE occurrence_id=?",
                                            (document["id"],)).fetchone()
                if cursor is None:
                    raise OccurrenceConflict("occurrence_visit_cursor_unavailable")
                if sequence == last:
                    if cursor["digest"] != digest:
                        raise OccurrenceConflict("occurrence_visit_update_changed")
                    return False
                if cursor["evidence_id"] != contribution.evidence_id:
                    return False
                if contribution.reuse_visit_evidence and cursor["observed_at"] != contribution.observed_at:
                    return False
            if contribution.lifecycle == "OPEN" or (contribution.replay and contribution.lifecycle == "UPDATE"):
                return False
            if not contribution.visit_control and contribution.lifecycle == "UPDATE":
                same_clock = contribution.clock_domain == document["clock_domain"]
                if same_clock and contribution.observed_at < document["last_observed_at"]:
                    return False
                if (same_clock and document["observation_state"] == "interrupted"
                        and contribution.observed_at == document["last_observed_at"]):
                    return False
        if bool(document.get("resumable_visit")) != bool(contribution.resumable_visit):
            raise OccurrenceConflict("occurrence_recovery_changed")
        for key in ("initial_inventory", "continuity_uncertain"):
            value = getattr(contribution, key)
            if value is not None and document.setdefault(key, value) != value:
                raise OccurrenceConflict("occurrence_inventory_changed")
        return True

    @staticmethod
    def _save_visit(connection, document: dict, contribution: Contribution, digest: str) -> None:
        document["visit_update_sequence"] = contribution.visit_update_sequence
        if contribution.lifecycle == "CLOSE":
            if "active_origins" in document:
                document["active_origins"] = []
            return
        connection.execute("""INSERT INTO occurrence_visit_cursor VALUES (?, ?, ?, ?, ?)
            ON CONFLICT(occurrence_id) DO UPDATE SET sequence=excluded.sequence, digest=excluded.digest,
                observed_at=excluded.observed_at, evidence_id=excluded.evidence_id""",
            (document["id"], contribution.visit_update_sequence, digest, document["last_observed_at"],
             contribution.evidence_id))

    @staticmethod
    def _update_timing(document: dict, contribution: Contribution, *, new_observation: bool) -> None:
        document["coverage"]["gaps"] |= contribution.gap
        if (new_observation and not contribution.replay
                and contribution.clock_domain == document["clock_domain"]
                and contribution.observed_at > document["last_observed_at"]):
            document["observation_state"] = "observing"
        if document["clock_domain"] != contribution.clock_domain:
            document["duration_status"] = "incomparable_clocks"
        if document["duration_status"] != "incomparable_clocks":
            start = contribution.started_at if contribution.started_at is not None else contribution.observed_at
            # A late consumer cannot recover an unobserved interval from later producer updates.
            start = max(document.get("admitted_at", 0), start)
            document["started_at"] = min(document["started_at"], start)
            document["last_observed_at"] = max(document["last_observed_at"], contribution.observed_at)
            document["duration_seconds"] = (document["last_observed_at"] - document["started_at"]
                if document["duration_status"] == "observed" else None)
        else:
            document["duration_seconds"] = None

    def record(self, contribution: Contribution, *, retention_seconds: float,
               request_notice: bool = False, show_in_app: bool = False, notice_priority: str = "medium", now: float | None = None,
               admit_live_update: bool = False, capture_requested: bool | None = None) -> OccurrenceChange:
        if notice_priority not in _VISIBLE_PRIORITY_BUCKETS:
            raise ValueError("Invalid notification priority")
        if show_in_app and request_notice:
            raise ValueError("An in-app notification cannot request a simulated delivery")
        contribution = Contribution.model_validate(contribution)
        now = time.time() if now is None else now
        # Use the same finite timestamp contract for caller-supplied test clocks and retention.
        now = TypeAdapter(Timestamp).validate_python(now)
        retention_seconds = TypeAdapter(Annotated[float, Field(gt=0, le=366 * 86400, allow_inf_nan=False, strict=True)]).validate_python(retention_seconds)
        identifier = self.identifier(contribution.objective_id, contribution.episode_id)
        requested_delivery = None
        with self._transaction() as connection:
            document = self._load(connection, identifier)
            admitted = (document is None and admit_live_update and contribution.lifecycle == "UPDATE"
                        and not contribution.replay and not contribution.visit_control)
            if document and (document["status"] in {"deleted", "expired"} or now >= document["expires_at"]):
                raise OccurrenceConflict("occurrence_unavailable")
            if document and contribution.scope.place_fingerprint and "place_fingerprint" not in document["scope"]:
                # Complete an existing episode using the scope recorded at OPEN, including its original replay hash.
                contribution = contribution.model_copy(update={
                    "scope": contribution.scope.model_copy(update={"place_fingerprint": None})})
            receipt = self._new_receipt(connection, identifier, contribution)
            if receipt is None:
                return OccurrenceChange(document, False)
            if document is None:
                if contribution.lifecycle != "OPEN" and not admitted:
                    raise OccurrenceConflict("occurrence_requires_open")
                document = {
                    "id": identifier, "objective_id": contribution.objective_id,
                    "title": contribution.title, "kind": contribution.kind,
                    "scope": contribution.scope.model_dump(mode="json"),
                    "access_scope": {"complete": True, "camera_ids": contribution.scope.camera_ids,
                                     "area_ids": contribution.scope.area_ids},
                    "status": "OPEN", "observation_state": "observing", "revision": 0, "privacy_revision": 1, "enrichment_allowed": True,
                    "created_at": now, "updated_at": now, "expires_at": now + retention_seconds,
                    "started_at": contribution.started_at if contribution.started_at is not None else contribution.observed_at,
                    "last_observed_at": contribution.observed_at,
                    "ended_at": None, "close_reason": None, "clock_domain": contribution.clock_domain,
                    "duration_status": "observed", "duration_seconds": 0,
                    "participants": {}, "members": {}, "evidence": {}, "enrichments": [],
                    "coverage": {"continuous_video": False, "basis": "observations", "gaps": False},
                }
                if contribution.visit_update_sequence is not None and contribution.scope.area_ids:
                    document["access_scope"]["requires_composition_read"] = True
                if contribution.resumable_visit:
                    document["resumable_visit"] = True
                if capture_requested is not None:
                    document["capture_requested"] = capture_requested
                if admitted:
                    document["admitted_at"] = document["started_at"] = contribution.observed_at
                    document["coverage"]["gaps"] = True
                if show_in_app and not contribution.replay:
                    document["show_in_app"] = True
                    if notice_priority != "medium":
                        document["notice_priority"] = notice_priority
                if request_notice and not contribution.replay:
                    requested_delivery = _digest([identifier, "simulated_notice"])
                    connection.execute("INSERT INTO occurrence_delivery VALUES (?, ?, 'requested', ?, NULL, NULL)",
                        (requested_delivery, identifier, now))
            if document["scope"] != contribution.scope.model_dump(mode="json") or document["kind"] != contribution.kind:
                raise OccurrenceConflict("occurrence_scope_changed")
            member = document["members"].get(contribution.member_id)
            if member and member["participant_id"] != contribution.participant_id:
                raise OccurrenceConflict("occurrence_member_changed")
            if document["status"] == "CLOSE" or (member and member["closed"]):
                return OccurrenceChange(document, False)
            if member is None and contribution.lifecycle == "CLOSE":
                raise OccurrenceConflict("occurrence_member_missing")
            if not self._accept_visit(connection, document, contribution, member, receipt[1]):
                return OccurrenceChange(document, False)
            if contribution.participant_id not in document["participants"]:
                if len(document["participants"]) >= self.maximum_participants:
                    raise OccurrenceConflict("occurrence_participant_capacity")
                document["participants"][contribution.participant_id] = {"id": contribution.participant_id,
                    "category": contribution.category, "recognition_status": "unknown"}
            elif document["participants"][contribution.participant_id]["category"] != contribution.category:
                raise OccurrenceConflict("occurrence_participant_category_changed")
            if member is None and len(document["members"]) >= self.maximum_members:
                raise OccurrenceConflict("occurrence_member_capacity")
            previous = document["evidence"].get(contribution.evidence_id)
            if contribution.reuse_visit_evidence and previous is None and not document["coverage"].get("samples_truncated"):
                raise OccurrenceConflict("occurrence_visit_cursor_unavailable")
            sample = self._validated_sample(previous, contribution)
            visit = contribution.visit_update_sequence is not None
            origins_changed = False
            if visit:
                for key in ("origins", "active_origins"):
                    value = getattr(contribution, key)
                    if value is not None:
                        origins = [list(pair) for pair in value]
                        origins_changed |= origins != document.get(key)
                        document[key] = origins
                if contribution.visit_control:
                    self._remember(connection, identifier, receipt)
                    if contribution.observation_state == "interrupted":
                        self._interrupt_document(document)
                        document["interruption_reason"] = contribution.reason
                    self._save_visit(connection, document, contribution, receipt[1])
                    self._save(connection, document, now=now, kind=(
                        "interrupted" if contribution.observation_state == "interrupted" else "origins_changed"
                    ))
                    return OccurrenceChange(document, True)
            structural = member is None or contribution.lifecycle == "CLOSE"
            remembered = self._remember(connection, identifier, receipt, structural=structural)
            admitted_sample = (previous is None and remembered and len(document["evidence"]) < self.maximum_evidence
                               and not (visit and document["coverage"].get("samples_truncated")))
            summary_only = False
            if admitted_sample:
                # A visit can first acquire a position after opening with image coordinates only.
                if contribution.resumable_visit and sample["position"] is not None:
                    document["access_scope"]["requires_composition_read"] = True
                document["evidence"][contribution.evidence_id] = sample
            elif previous is None or (not remembered and not visit):
                coverage = document["coverage"]
                new_clock_gap = (contribution.clock_domain != document["clock_domain"]
                                 and document["duration_status"] != "incomparable_clocks")
                if coverage.get("samples_truncated") and not structural and not new_clock_gap:
                    if not visit:
                        return OccurrenceChange(document, False)
                    summary_only = (not origins_changed and document["observation_state"] == "observing"
                                    and document["title"] == contribution.title)
                coverage.update(samples_truncated=True, gaps=True)
                if document["duration_status"] == "observed":
                    document["duration_status"] = "partial"
            document["title"] = contribution.title
            document["members"][contribution.member_id] = {"participant_id": contribution.participant_id,
                "closed": contribution.lifecycle == "CLOSE"}
            if visit and contribution.observation_state == "interrupted":
                self._interrupt_document(document)
            elif visit and contribution.gap and document["duration_status"] in {"observed", "partial"}:
                # A late consumer can receive a resumed visit without its interruption control.
                document["duration_status"] = "interrupted"
                summary_only = False
            # New, live evidence can resume observation even when the sample budget is full.
            self._update_timing(document, contribution, new_observation=(
                previous is None and contribution.lifecycle == "UPDATE" if visit else admitted_sample
            ))
            if visit:
                self._save_visit(connection, document, contribution, receipt[1])
                if summary_only:
                    return OccurrenceChange(document, False)
            document["status"] = "UPDATE" if document["revision"] else "OPEN"
            if all(value["closed"] for value in document["members"].values()):
                document.update(status="CLOSE", ended_at=document["last_observed_at"] if document["duration_status"] != "incomparable_clocks" else None,
                    close_reason=contribution.reason)
            self._save(connection, document, now=now, kind="ADMIT" if admitted else contribution.lifecycle,
                       evidence_id=contribution.evidence_id if previous is not None or admitted_sample else None)
            return OccurrenceChange(document, True, requested_delivery, sample_admitted=admitted_sample)

    def visit_cursor(self, *, objective_id: str, kind: str, scope: Scope, episode_id: str, member_id: str,
                     participant_id: str, category: str, clock_domain: str, now: float | None = None) -> dict | None:
        """Return minimal continuation state. Only a genuinely absent visit may start."""
        identifier = self.identifier(objective_id, episode_id)
        now = TypeAdapter(Timestamp).validate_python(time.time() if now is None else now)
        with self.notifications._lock:
            cursor = self.notifications._conn.execute(
                f"SELECT document_json, visit.sequence, visit.observed_at, visit.evidence_id {_OCCURRENCES} WHERE id=?",
                (identifier,),
            ).fetchone()
            if cursor is None:
                return None
            document = json.loads(cursor["document_json"])
            member = document.get("members", {}).get(member_id)
            if (document["status"] not in {"OPEN", "UPDATE"} or now >= document["expires_at"]
                    or not document.get("resumable_visit") or document["kind"] != kind
                    or document["scope"] != Scope.model_validate(scope).model_dump(mode="json")
                    or document["clock_domain"] != clock_domain
                    or not member or member["closed"] or member["participant_id"] != participant_id
                    or document["participants"][participant_id]["category"] != category):
                raise OccurrenceConflict("occurrence_unavailable")
            # Only a truncated visit may have a newer cursor than its retained
            # document. Never continue from an older or unrelated observation.
            sample = document["evidence"].get(cursor["evidence_id"])
            if (cursor["sequence"] is None or cursor["sequence"] < document["visit_update_sequence"]
                    or cursor["observed_at"] < document["last_observed_at"]
                    or (cursor["sequence"] != document["visit_update_sequence"]
                        and not document["coverage"].get("samples_truncated"))
                    or (sample is None and not document["coverage"].get("samples_truncated"))
                    or (sample is not None and (sample["observed_at"] != cursor["observed_at"]
                                                or sample["participant_id"] != participant_id))):
                raise OccurrenceConflict("occurrence_visit_cursor_unavailable")
            return {
                "visit_update_sequence": cursor["sequence"], "observed_at": cursor["observed_at"],
                "evidence_id": cursor["evidence_id"], "observation_state": document["observation_state"],
                "initial_inventory": document.get("initial_inventory"),
                "continuity_uncertain": document.get("continuity_uncertain"),
                "gap": document["coverage"]["gaps"],
            }

    def interrupt(self, objective_id: str, kind: str, scope: Scope, *, now: float | None = None) -> list[str]:
        now = TypeAdapter(Timestamp).validate_python(time.time() if now is None else now)
        scope = Scope.model_validate(scope).model_dump(mode="json")
        legacy_scope = {key: value for key, value in scope.items() if key != "place_fingerprint"}
        changed, cursor = [], ""
        while True:
            with self._transaction() as connection:
                rows = connection.execute(f"""SELECT id, document_json, {_VISIT_COLUMNS} {_OCCURRENCES}
                    WHERE objective_id = ? AND status IN ('OPEN', 'UPDATE') AND id > ?
                    ORDER BY id LIMIT 250""", (objective_id, cursor)).fetchall()
                for row in rows:
                    document = _read_document(row)
                    if (document["kind"] != kind or document["scope"] not in (scope, legacy_scope) or now >= document["expires_at"]
                            or document.get("observation_state") == "interrupted"):
                        continue
                    self._interrupt_document(document)
                    self._save(connection, document, now=now, kind="interrupted")
                    changed.append(document["id"])
            if not rows:
                return changed
            cursor = rows[-1]["id"]

    def _enrichment_document(self, connection, reference: OccurrenceReference, now: float):
        document = self._load(connection, reference.occurrence_id)
        if document is None or document["status"] in {"deleted", "expired"} or now >= document["expires_at"]:
            raise OccurrenceConflict("occurrence_unavailable")
        if not document["enrichment_allowed"] or document["privacy_revision"] != reference.privacy_revision:
            raise OccurrenceConflict("occurrence_privacy_changed")
        evidence = document["evidence"].get(reference.evidence_id)
        if not evidence or evidence["observed_at"] != reference.observed_at or evidence["participant_id"] != reference.participant_id:
            raise OccurrenceConflict("occurrence_enrichment_evidence_mismatch")
        return document

    def reference_allowed(self, reference: OccurrenceReference, *, now: float | None = None) -> bool:
        reference = OccurrenceReference.model_validate(reference)
        now = TypeAdapter(Timestamp).validate_python(time.time() if now is None else now)
        with self.notifications._lock:
            try:
                self._enrichment_document(self.notifications._conn, reference, now)
            except OccurrenceConflict:
                return False
            return True

    def capture_document(self, reference: OccurrenceReference, evidence: dict, *, now: float,
                         closed_member: bool = False) -> dict | None:
        """Verify the exact evidence and expected lifecycle, including on a retained receipt."""
        with self.notifications._lock:
            try:
                document = self._enrichment_document(self.notifications._conn, reference, now)
            except OccurrenceConflict:
                return None
            member = document["members"].get(evidence.get("member_id"))
            sample = document["evidence"][reference.evidence_id]
            if (
                (document["status"] == "CLOSE" if closed_member else document["status"] in {"OPEN", "UPDATE"})
                and document["observation_state"] == "observing"
                and document.get("capture_requested")
                and evidence.get("episode_id")
                and self.identifier(document["objective_id"], evidence["episode_id"]) == reference.occurrence_id
                and member and member["closed"] is closed_member and member["participant_id"] == reference.participant_id
                and document["participants"][reference.participant_id]["category"] == evidence.get("category")
                and type(evidence.get("capture_generation")) is int and type(evidence.get("frame_sequence")) is int
                and all(sample.get(key) is not None and sample[key] == evidence.get(key) for key in (
                    "camera_id", "source_id", "capture_instance", "capture_generation", "frame_sequence"))
            ):
                return document
            return None

    def enrichment_allowed(self, reference: OccurrenceReference, *, evidence: dict | None = None, now: float | None = None) -> bool:
        reference = OccurrenceReference.model_validate(reference)
        now = TypeAdapter(Timestamp).validate_python(time.time() if now is None else now)
        with self.notifications._lock:
            try:
                document = self._enrichment_document(self.notifications._conn, reference, now)
            except OccurrenceConflict:
                return False
            if evidence is not None:
                saved = document["evidence"][reference.evidence_id]
                position = evidence.get("position")
                if isinstance(position, tuple):
                    position = list(position)
                if position != saved.get("position") or any(evidence.get(key) != saved.get(key) for key in (
                    "camera_id", "source_id", "capture_instance", "capture_generation", "frame_sequence",
                    "coordinate_reference", "mapping_revision")):
                    return False
            return (len(document["enrichments"]) < self.maximum_enrichments
                    and self._message_count(self.notifications._conn, reference.occurrence_id) < self.maximum_messages)

    def enrich(self, enrichment: Enrichment, *, now: float | None = None) -> OccurrenceChange:
        enrichment = Enrichment.model_validate(enrichment)
        now = TypeAdapter(Timestamp).validate_python(time.time() if now is None else now)
        with self._transaction() as connection:
            document = self._enrichment_document(connection, enrichment, now)
            receipt = self._new_receipt(connection, document["id"], enrichment)
            if receipt is None or not self._remember(connection, document["id"], receipt):
                return OccurrenceChange(document, False)
            if len(document["enrichments"]) >= self.maximum_enrichments:
                raise OccurrenceConflict("occurrence_enrichment_capacity")
            document["enrichments"].append({"kind": enrichment.kind, "text": enrichment.text,
                "status": enrichment.status, "reason": enrichment.reason,
                **({"identity_occurrence_id": enrichment.identity_occurrence_id} if enrichment.kind == "recognition" else {}),
                "evidence_id": enrichment.evidence_id, "participant_id": enrichment.participant_id,
                "observed_at": enrichment.observed_at, "recorded_at": now})
            self._save(connection, document, now=now, kind="enrichment", evidence_id=enrichment.evidence_id)
            return OccurrenceChange(document, True)

    def get(self, identifier: str, *, read_filter: ReadFilter, now: float | None = None) -> dict | None:
        now = TypeAdapter(Timestamp).validate_python(time.time() if now is None else now)
        with self.notifications._lock:
            document = self._load(self.notifications._conn, identifier)
        if document is None or not read_filter(document):
            return None
        if document["status"] in {"deleted", "expired"} or now >= document["expires_at"]:
            return {"id": identifier, "status": document["status"] if document["status"] == "deleted" else "expired"}
        return document

    @staticmethod
    def _projection(connection, document):
        visible = document.get("show_in_app") is True or connection.execute(
            "SELECT 1 FROM occurrence_delivery WHERE occurrence_id = ?", (document["id"],)).fetchone() is not None
        return {"source": "occurrences", "occurrence_id": document["id"],
            "priority": document.get("notice_priority", "medium") if visible else "silent",
            "occurrence_revision": document["revision"], "access_scope": document["access_scope"],
            "status": "closed" if document["status"] == "CLOSE" else "interrupted" if document.get("observation_state") == "interrupted" else "open",
            "lifecycle": document["status"].lower(), "event": {
                "started_ts": document["started_at"], "ts": document["last_observed_at"],
                "duration_seconds": document["duration_seconds"], "duration_status": document["duration_status"],
                "time_basis": document["clock_domain"]},
            "data": {"occurrence": document}}

    def publish(self, identifier: str, *, now: float | None = None):
        now = TypeAdapter(Timestamp).validate_python(time.time() if now is None else now)
        with self._transaction() as connection:
            document = self._load(connection, identifier)
            if document is None or document["status"] in {"deleted", "expired"} or now >= document["expires_at"]:
                return None
            return self.notifications.upsert_for_delivery(type="occurrences.activity", title=document["title"],
                payload=self._projection(connection, document), dedupe_key="occurrence:" + identifier, now=now)

    def list(self, *, read_filter: ReadFilter, limit: int = 50, before: str | None = None,
             objective_id: str | None = None, order: Literal["newest", "oldest"] = "newest",
             in_app_only: bool = False,
             camera_id: str | None = None, area_id: str | None = None, participant_id: str | None = None,
             created_after: float | None = None, created_before: float | None = None,
             observed_after: float | None = None, observed_before: float | None = None,
             clock_domain: str | None = None,
             now: float | None = None) -> tuple[list[dict], str | None]:
        now = TypeAdapter(Timestamp).validate_python(time.time() if now is None else now)
        if order not in ("newest", "oldest"):
            raise ValueError("Invalid occurrence order")
        oldest = order == "oldest"
        if oldest and (objective_id is None or created_after is None or limit != 1 or before is not None):
            raise ValueError("Oldest requires objective_id, created_after, limit=1 and no cursor")
        for value in (created_after, created_before, observed_after, observed_before):
            if value is not None:
                TypeAdapter(Timestamp).validate_python(value)
        if created_after is not None and created_before is not None and created_before <= created_after:
            raise ValueError("Occurrence interval must have positive duration")
        if observed_after is not None or observed_before is not None:
            if clock_domain is None:
                raise ValueError("Observed interval requires its clock domain")
            if observed_after is not None and observed_before is not None and observed_before <= observed_after:
                raise ValueError("Observed interval must have positive duration")
        limit = max(1, min(limit, 250))
        where = ["status NOT IN ('deleted', 'expired')", "expires_at > ?"]
        arguments = [now]
        if objective_id is not None:
            TypeAdapter(Identifier).validate_python(objective_id)
            where.append("objective_id = ?")
            arguments.append(objective_id)
        if in_app_only:
            where.append("json_type(document_json, '$.show_in_app') = 'true'")
        for field, operator, value in (("created_at", ">=", created_after), ("created_at", "<", created_before)):
            if value is not None:
                where.append(f"{field} {operator} ?")
                arguments.append(value)
        if area_id is not None:
            TypeAdapter(Identifier).validate_python(area_id)
            where.append("EXISTS (SELECT 1 FROM json_each(document_json, '$.scope.area_ids') WHERE value = ?)")
            arguments.append(area_id)
        evidence_filters = []
        for field, value in (("camera_id", camera_id), ("participant_id", participant_id), ("clock_domain", clock_domain)):
            if value is not None:
                TypeAdapter(Identifier).validate_python(value)
                evidence_filters.append(f"json_extract(value, '$.{field}') = ?")
                arguments.append(value)
        for operator, value in ((">=", observed_after), ("<", observed_before)):
            if value is not None:
                evidence_filters.append(f"json_extract(value, '$.observed_at') {operator} ?")
                arguments.append(value)
        if evidence_filters:
            matches = "EXISTS (SELECT 1 FROM json_each(document_json, '$.evidence') WHERE " + " AND ".join(evidence_filters) + ")"
            if camera_id is not None and len(evidence_filters) == 1:
                # A view can confirm the candidate before another camera supplies OPEN.
                # More specific participant/time filters require one matching sample.
                matches = f"({matches} OR EXISTS (SELECT 1 FROM json_each(document_json, '$.origins') WHERE json_extract(value, '$[0]') = ?))"
                arguments.append(camera_id)
            where.append(matches)
        if before is not None:
            previous = self.get(before, read_filter=read_filter, now=now)
            if previous is None or previous["status"] in {"deleted", "expired"}:
                raise OccurrenceConflict("occurrence_cursor_unavailable")
            where.append("(created_at < ? OR (created_at = ? AND id < ?))")
            arguments.extend([previous["created_at"], previous["created_at"], before])
        where.append("notification_visible(document_json)")
        # Keep the first eligible occurrence even while publication is pending.
        # A projection has its own source authorization and lifetime.
        select = f"""
            SELECT json_remove(document_json, '$.members', '$.evidence', '$.enrichments') AS document_json, {_VISIT_COLUMNS},
                CASE WHEN json_type(document_json, '$.show_in_app') = 'true' THEN (
                    SELECT n.id FROM notification n
                    WHERE n.dedupe_key = 'occurrence:' || occurrence.id
                      AND n.type = 'occurrences.activity' AND n.priority_bucket IN (?, ?, ?)
                      AND CASE WHEN json_valid(n.payload_json) THEN
                          json_extract(n.payload_json, '$.source') = 'occurrences'
                          AND json_extract(n.payload_json, '$.occurrence_id') = occurrence.id
                          AND json_type(n.payload_json, '$.data.occurrence.show_in_app') = 'true'
                      ELSE 0 END
                      AND notification_visible(n.payload_json)
                ) END AS in_app_notification_id
            {_OCCURRENCES} WHERE """
        ordering = " ORDER BY created_at ASC, id ASC" if oldest else " ORDER BY created_at DESC, id DESC"
        rows = self.notifications._run_read(lambda connection: connection.execute(
            select + " AND ".join(where) + ordering + " LIMIT ?",
            [*sorted(_VISIBLE_PRIORITY_BUCKETS), *arguments, limit if oldest else limit + 1]).fetchall(), read_filter=read_filter)
        documents = []
        for row in rows:
            document = _read_document(row)
            if document.get("show_in_app") is True:
                document["in_app_notification_id"] = row["in_app_notification_id"]
            documents.append(document)
        return documents[:limit], documents[limit - 1]["id"] if len(documents) > limit else None

    def revisions(self, identifier: str) -> list[dict]:
        with self.notifications._lock:
            rows = self.notifications._conn.execute("SELECT * FROM occurrence_revision WHERE occurrence_id = ? ORDER BY revision", (identifier,)).fetchall()
        return [dict(row) for row in rows]

    def revoke_enrichment(self, identifier: str, *, expected_revision: int, now: float | None = None) -> OccurrenceChange:
        now = TypeAdapter(Timestamp).validate_python(time.time() if now is None else now)
        with self._transaction() as connection:
            document = self._load(connection, identifier)
            if document is None or document["status"] in {"deleted", "expired"} or now >= document["expires_at"]:
                raise OccurrenceConflict("occurrence_unavailable")
            if document["revision"] != expected_revision:
                raise OccurrenceConflict("occurrence_revision_changed")
            document["privacy_revision"] += 1
            document["enrichment_allowed"] = False
            document["enrichments"] = []
            self._save(connection, document, now=now, kind="enrichment_revoked")
            # Scrub private content atomically without creating a new event or unread receipt.
            rows = connection.execute("SELECT id FROM notification WHERE dedupe_key=?", ("occurrence:" + identifier,)).fetchall()
            invalidated = tuple(row["id"] for row in rows)
            connection.execute("UPDATE notification SET payload_json=?, description='', image_path=NULL, updated_at=? WHERE dedupe_key=?",
                (_json(self._projection(connection, document)), now, "occurrence:" + identifier))
            return OccurrenceChange(document, True, invalidated_notifications=invalidated)

    @staticmethod
    def _delete_notifications(connection, identifier):
        where = "CASE WHEN json_valid(payload_json) THEN json_extract(payload_json, '$.occurrence_id') = ? ELSE 0 END"
        rows = connection.execute("SELECT id FROM notification WHERE " + where, (identifier,)).fetchall()
        connection.execute("DELETE FROM notification WHERE " + where, (identifier,))
        return tuple(row["id"] for row in rows)

    def erase(self, identifier: str, *, expected_revision: int, reason: Literal["deleted", "expired"] = "deleted",
              now: float | None = None) -> OccurrenceChange:
        if reason not in {"deleted", "expired"}:
            raise ValueError("Invalid occurrence removal reason")
        now = TypeAdapter(Timestamp).validate_python(time.time() if now is None else now)
        with self._transaction() as connection:
            document = self._load(connection, identifier)
            if document is None:
                raise OccurrenceConflict("occurrence_unavailable")
            if document["revision"] != expected_revision:
                raise OccurrenceConflict("occurrence_revision_changed")
            if document["status"] in {"deleted", "expired"}:
                return OccurrenceChange(document, False)
            # Opaque deduplication keys and access scope prevent replay from resurrecting erased facts.
            tombstone = {key: document[key] for key in (
                "id", "objective_id", "access_scope", "revision", "privacy_revision")}
            tombstone.update(status=reason, privacy_revision=document["privacy_revision"] + 1,
                created_at=now, expires_at=now)
            connection.execute("DELETE FROM occurrence_revision WHERE occurrence_id = ?", (identifier,))
            connection.execute("DELETE FROM occurrence_delivery WHERE occurrence_id = ?", (identifier,))
            connection.execute("DELETE FROM occurrence_message WHERE occurrence_id = ?", (identifier,))
            invalidated = self._delete_notifications(connection, identifier)
            self._save(connection, tombstone, now=now, kind=reason)
            return OccurrenceChange(tombstone, True, invalidated_notifications=invalidated)

    def expire(self, *, now: float | None = None, limit: int = 250) -> list[OccurrenceChange]:
        now = TypeAdapter(Timestamp).validate_python(time.time() if now is None else now)
        with self.notifications._lock:
            rows = self.notifications._conn.execute("""SELECT id, revision FROM occurrence
                WHERE expires_at <= ? AND status NOT IN ('deleted', 'expired')
                ORDER BY expires_at LIMIT ?""", (now, max(1, min(limit, 250)))).fetchall()
        expired = []
        errors = []
        for row in rows:
            try:
                expired.append(self.erase(row["id"], expected_revision=row["revision"], reason="expired", now=now))
            except OccurrenceConflict:
                continue  # A concurrent revision is considered by the next bounded sweep.
            except Exception as error:
                errors.append(error)
        if errors:
            raise OccurrenceExpirationFailed(expired, errors) from errors[0]
        return expired

    def recover(self, *, now: float | None = None) -> int:
        now = TypeAdapter(Timestamp).validate_python(time.time() if now is None else now)
        with self._transaction() as connection:
            connection.execute("""UPDATE occurrence_delivery SET status = 'unknown', finished_at = ?,
                reason = 'runtime_restart' WHERE status = 'requested'""", (now,))
        recovered, cursor = 0, ""
        while True:
            changed = []
            with self._transaction() as connection:
                rows = connection.execute(f"SELECT document_json, {_VISIT_COLUMNS} {_OCCURRENCES}"
                                          " WHERE status IN ('OPEN', 'UPDATE') AND id > ? ORDER BY id LIMIT 250",
                                          (cursor,)).fetchall()
                for row in rows:
                    document = _read_document(row)
                    cursor = document["id"]
                    if document.get("resumable_visit"):
                        if document["observation_state"] != "interrupted":
                            self._interrupt_document(document)
                            document["interruption_reason"] = "runtime_restart"
                            self._save(connection, document, now=now, kind="interrupted")
                            changed.append(cursor)
                        continue
                    if "active_origins" in document:
                        document["active_origins"] = []
                    document.update(status="CLOSE", ended_at=document["last_observed_at"] if document["duration_status"] != "incomparable_clocks" else None,
                        close_reason="runtime_restart")
                    for member in document["members"].values():
                        member["closed"] = True
                    self._save(connection, document, now=now, kind="CLOSE")
                    changed.append(cursor)
            if not rows:
                return recovered
            recovered += len(changed)
            for identifier in changed:
                self.publish(identifier, now=now)

    def deliveries(self, identifier: str) -> list[dict]:
        with self.notifications._lock:
            rows = self.notifications._conn.execute("SELECT * FROM occurrence_delivery WHERE occurrence_id = ?", (identifier,)).fetchall()
        return [{**dict(row), "simulated": True} for row in rows]

    def finish_delivery(self, identifier: str, status: Literal["confirmed", "failed", "unknown"],
                        *, reason: str | None = None, now: float | None = None) -> dict:
        now = TypeAdapter(Timestamp).validate_python(time.time() if now is None else now)
        if status not in {"confirmed", "failed", "unknown"} or (reason is not None and len(reason) > 256):
            raise ValueError("Invalid simulated delivery result")
        with self._transaction() as connection:
            row = connection.execute("SELECT * FROM occurrence_delivery WHERE id = ?", (identifier,)).fetchone()
            if row is None:
                raise OccurrenceConflict("delivery_unavailable")
            if row["status"] != "requested":
                if row["status"] != status or row["reason"] != reason:
                    raise OccurrenceConflict("delivery_already_resolved")
            else:
                connection.execute("UPDATE occurrence_delivery SET status = ?, reason = ?, finished_at = ? WHERE id = ?",
                    (status, reason, now, identifier))
            return {**dict(connection.execute("SELECT * FROM occurrence_delivery WHERE id = ?", (identifier,)).fetchone()), "simulated": True}
