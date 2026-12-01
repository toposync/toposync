from __future__ import annotations

import base64
import contextlib
import hashlib
from io import BytesIO
import json
import math
import os
from pathlib import Path
import sqlite3
import tempfile
import threading
import time
from typing import Any, Callable, Iterator
import uuid

from cryptography.fernet import Fernet

from .contracts import MAX_SAMPLING_INTERVAL_SECONDS, IdentityEvidence, RecognitionDecision, RecognitionPolicy, cosine


_MAX_CONFLICT_HISTORY = 32


def _capture_keys(evidence: dict) -> tuple[tuple, tuple | None]:
    source = (evidence["camera_id"], evidence["source_id"])
    legacy = (*source, evidence["capture_id"])
    context = evidence.get("spatial_context") or {}
    coordinates = (
        context.get("capture_instance"), context.get("capture_generation"), context.get("capture_sequence"),
    )
    return legacy, (*source, *coordinates) if all(value is not None for value in coordinates) else None


def _same_capture(left, right) -> bool:
    # Older galleries may only have the timestamp or parent packet that identified the source frame.
    left_legacy, left_frame = left
    right_legacy, right_frame = right
    if left_frame is not None and right_frame is not None:
        return left_frame == right_frame
    return left_legacy == right_legacy


class IdentityConflict(ValueError):
    pass


class IdentityCapacityError(RuntimeError):
    pass


_SCHEMA = """
CREATE TABLE IF NOT EXISTS gallery (singleton INTEGER PRIMARY KEY CHECK(singleton=1), revision INTEGER NOT NULL);
INSERT OR IGNORE INTO gallery VALUES (1, 0);
CREATE TABLE IF NOT EXISTS identity (
 id TEXT PRIMARY KEY, species TEXT NOT NULL, name BLOB NOT NULL,
 merged_into TEXT REFERENCES identity(id), revision INTEGER NOT NULL DEFAULT 1
);
CREATE TABLE IF NOT EXISTS occurrence (
 id TEXT PRIMARY KEY, species TEXT NOT NULL, camera_id TEXT NOT NULL,
 decision BLOB NOT NULL, latest_at REAL NOT NULL, closed INTEGER NOT NULL DEFAULT 0
);
CREATE TABLE IF NOT EXISTS closed_occurrence (id TEXT PRIMARY KEY, closed_at REAL NOT NULL);
CREATE TABLE IF NOT EXISTS activity_reference (
 owner_id TEXT NOT NULL, occurrence_id TEXT NOT NULL, observation_id TEXT NOT NULL, reference BLOB NOT NULL,
 PRIMARY KEY(owner_id,observation_id)
);
CREATE INDEX IF NOT EXISTS activity_reference_target ON activity_reference(occurrence_id);
CREATE INDEX IF NOT EXISTS activity_reference_observation ON activity_reference(observation_id);
CREATE TABLE IF NOT EXISTS observation (
 id TEXT PRIMARY KEY, occurrence_id TEXT NOT NULL REFERENCES occurrence(id),
 species TEXT NOT NULL, space TEXT NOT NULL, quality REAL NOT NULL,
 eligible INTEGER NOT NULL, evidence BLOB NOT NULL, crop BLOB,
 identity_id TEXT REFERENCES identity(id), confirmed INTEGER NOT NULL DEFAULT 0,
 reference INTEGER NOT NULL DEFAULT 0, cluster_id TEXT, created_at REAL NOT NULL
);
CREATE TABLE IF NOT EXISTS album_favorite (
 account TEXT NOT NULL, identity_id TEXT NOT NULL REFERENCES identity(id) ON DELETE CASCADE,
 PRIMARY KEY(account, identity_id)
);
CREATE TABLE IF NOT EXISTS album_order (
 account TEXT PRIMARY KEY, ordering TEXT NOT NULL CHECK(ordering IN ('name', 'favorites_first'))
);
CREATE TABLE IF NOT EXISTS profile_portrait (
 identity_id TEXT PRIMARY KEY REFERENCES identity(id) ON DELETE CASCADE,
 observation_id TEXT NOT NULL REFERENCES observation(id) ON DELETE CASCADE
);
CREATE INDEX IF NOT EXISTS observation_gallery ON observation(species, space, reference, quality DESC);
CREATE INDEX IF NOT EXISTS observation_occurrence ON observation(occurrence_id);
CREATE INDEX IF NOT EXISTS observation_identity ON observation(identity_id);
CREATE INDEX IF NOT EXISTS observation_automatic_history ON observation(occurrence_id)
 WHERE identity_id IS NOT NULL AND confirmed=0 AND eligible=1;
CREATE TABLE IF NOT EXISTS observation_decision (
 id TEXT PRIMARY KEY REFERENCES observation(id) ON DELETE CASCADE, decision BLOB NOT NULL
);
CREATE TRIGGER IF NOT EXISTS observation_owners_delete AFTER DELETE ON observation BEGIN
 DELETE FROM activity_reference WHERE observation_id=OLD.id;
END;
CREATE TABLE IF NOT EXISTS reference_representation (
 observation_id TEXT NOT NULL REFERENCES observation(id) ON DELETE CASCADE,
 space TEXT NOT NULL, evidence BLOB, eligible INTEGER NOT NULL,
 quality REAL NOT NULL, reason TEXT NOT NULL, active INTEGER NOT NULL DEFAULT 0,
 created_at REAL NOT NULL, PRIMARY KEY(observation_id,space)
);
CREATE TABLE IF NOT EXISTS identity_camera (
 identity_id TEXT NOT NULL REFERENCES identity(id) ON DELETE CASCADE,
 camera_id TEXT NOT NULL, PRIMARY KEY(identity_id,camera_id)
);
INSERT OR IGNORE INTO identity_camera
 SELECT DISTINCT o.identity_id,c.camera_id FROM observation o JOIN occurrence c ON c.id=o.occurrence_id
 WHERE o.identity_id IS NOT NULL;
-- Legacy orphan profiles have no provable source scope: keep them administrator-only.
INSERT OR IGNORE INTO identity_camera
 SELECT id,'*' FROM identity WHERE id NOT IN (SELECT identity_id FROM identity_camera);
WITH RECURSIVE ancestors(source_id,target_id) AS (
 SELECT id,merged_into FROM identity WHERE merged_into IS NOT NULL
 UNION
 SELECT a.source_id,i.merged_into FROM ancestors a JOIN identity i ON i.id=a.target_id WHERE i.merged_into IS NOT NULL
)
INSERT OR IGNORE INTO identity_camera
 SELECT a.target_id,c.camera_id FROM ancestors a JOIN identity_camera c ON c.identity_id=a.source_id;
CREATE TRIGGER IF NOT EXISTS identity_camera_insert AFTER INSERT ON observation
 WHEN NEW.identity_id IS NOT NULL BEGIN
 INSERT OR IGNORE INTO identity_camera SELECT NEW.identity_id,camera_id FROM occurrence WHERE id=NEW.occurrence_id;
END;
CREATE TRIGGER IF NOT EXISTS identity_camera_update AFTER UPDATE OF identity_id ON observation
 WHEN NEW.identity_id IS NOT NULL BEGIN
 INSERT OR IGNORE INTO identity_camera SELECT NEW.identity_id,camera_id FROM occurrence WHERE id=NEW.occurrence_id;
END;

CREATE TABLE IF NOT EXISTS retention_policy (
 singleton INTEGER PRIMARY KEY CHECK(singleton=1), enabled INTEGER NOT NULL DEFAULT 0
);
INSERT OR IGNORE INTO retention_policy VALUES(1,0);
-- Only opaque observation keys survive erasure, to reject delayed duplicate packets.
CREATE TABLE IF NOT EXISTS erased_observation (id TEXT PRIMARY KEY);
-- Opaque replay keys survive erasure alongside erased_observation; no photo or vector is stored here.
CREATE TABLE IF NOT EXISTS observation_capture (
 stored_id TEXT PRIMARY KEY, frame_id TEXT, legacy_id TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS observation_capture_frame ON observation_capture(frame_id);
CREATE INDEX IF NOT EXISTS observation_capture_legacy ON observation_capture(legacy_id);
CREATE TABLE IF NOT EXISTS occurrence_retention (
 id TEXT PRIMARY KEY REFERENCES occurrence(id) ON DELETE CASCADE, received_at REAL NOT NULL
);
-- Older databases have no trustworthy local receipt clock. Start their history window now.
INSERT OR IGNORE INTO occurrence_retention SELECT id,CAST(strftime('%s','now') AS REAL) FROM occurrence;
CREATE TRIGGER IF NOT EXISTS occurrence_retention_insert AFTER INSERT ON occurrence BEGIN
 INSERT INTO occurrence_retention VALUES(NEW.id,CAST(strftime('%s','now') AS REAL));
END;
CREATE TRIGGER IF NOT EXISTS occurrence_retention_update AFTER UPDATE OF latest_at ON occurrence BEGIN
 UPDATE occurrence_retention SET received_at=CAST(strftime('%s','now') AS REAL) WHERE id=NEW.id;
END;
CREATE INDEX IF NOT EXISTS observation_retention ON observation(reference,created_at);
CREATE INDEX IF NOT EXISTS occurrence_retention_age ON occurrence_retention(received_at);

CREATE TABLE IF NOT EXISTS rejection (
 occurrence_id TEXT NOT NULL REFERENCES occurrence(id), identity_id TEXT NOT NULL REFERENCES identity(id),
 PRIMARY KEY (occurrence_id, identity_id)
);
CREATE TABLE IF NOT EXISTS feedback (
 id TEXT PRIMARY KEY, request_key TEXT NOT NULL UNIQUE, request_hash TEXT NOT NULL,
 actor TEXT NOT NULL, action TEXT NOT NULL, revision INTEGER NOT NULL, created_at REAL NOT NULL,
 changes BLOB NOT NULL, result BLOB NOT NULL, undone INTEGER NOT NULL DEFAULT 0
);
"""


def _json(value: Any) -> bytes:
    return json.dumps(value, ensure_ascii=False, separators=(",", ":"), sort_keys=True).encode()


def _allows_continuity(status: str, reason: str) -> bool:
    return status in {"pending", "unobservable"} and reason not in {
        "ambiguous_face_association", "original_frame_required",
    }


class IdentityStore:
    """Uma galeria por escopo autorizado; criação ocorre somente após ativação."""

    def __init__(self, directory: Path, *, scope: str, max_observations: int = 10000,
                 activity_authorized: Callable[[dict], bool] | None = None):
        if not scope or len(scope) > 512:
            raise ValueError("an explicit authorization scope is required")
        self.scope = scope
        self.max_observations = max_observations
        self.activity_authorized = activity_authorized
        self._activity_cursor = ""
        self._policy_owners: dict[tuple[str, str], dict[object, RecognitionPolicy]] = {}
        self._settled_clusters: dict[tuple[str, str], tuple[RecognitionPolicy, int, tuple[str, ...]]] = {}
        self.maintenance_error: str | None = None
        self.directory = directory / hashlib.sha256(scope.encode()).hexdigest()[:32]
        self.directory.mkdir(parents=True, exist_ok=True, mode=0o700)
        self.directory.chmod(0o700)
        key_path = self.directory / "gallery.key"
        database_path = self.directory / "gallery.sqlite3"
        # Chave perdida não pode ser substituída silenciosamente ao reiniciar.
        if database_path.exists() and not key_path.exists():
            raise IdentityConflict("gallery encryption key is missing; restore its backup")
        if not key_path.exists():
            try:
                descriptor = os.open(key_path, os.O_CREAT | os.O_EXCL | os.O_WRONLY, 0o600)
            except FileExistsError:
                pass
            else:
                with os.fdopen(descriptor, "wb") as stream:
                    stream.write(Fernet.generate_key())
                    stream.flush()
                    os.fsync(stream.fileno())
        self._cipher = Fernet(key_path.read_bytes())
        self._lock = threading.RLock()
        self._connection = sqlite3.connect(
            database_path, isolation_level=None, check_same_thread=False
        )
        self._connection.row_factory = sqlite3.Row
        self._connection.execute("PRAGMA foreign_keys=ON")
        self._connection.execute("PRAGMA busy_timeout=5000")
        self._connection.execute("PRAGMA secure_delete=ON")
        self._connection.execute("PRAGMA journal_mode=WAL")
        self._connection.execute("PRAGMA synchronous=FULL")
        version = self._connection.execute("PRAGMA user_version").fetchone()[0]
        if version not in (0, 1):
            self._connection.close()
            raise IdentityConflict("unsupported gallery schema; restore a compatible backup")
        self._connection.executescript(
            "BEGIN IMMEDIATE;" + _SCHEMA + "PRAGMA user_version=1; COMMIT;"
        )
        self._connection.create_function("observation_available", 3, self._observation_available)
        self._connection.execute("CREATE TEMP VIEW available_observation AS SELECT rowid,* FROM observation "
                                 "WHERE observation_available(id,reference,created_at)")
        # Backfill only rows written by older binaries. Public IDs and existing references stay intact.
        with self._transaction() as db:
            legacy_rows = db.execute(
                "SELECT id,evidence FROM observation WHERE NOT EXISTS "
                "(SELECT 1 FROM observation_capture WHERE stored_id=observation.id)")
            for row in legacy_rows:
                evidence = IdentityEvidence.model_validate(self._open(row["evidence"]))
                self._index_capture(db, evidence, row["id"])
        database_path.chmod(0o600)

    def _observation_available(self, identifier: str, reference: int, created_at: float) -> bool:
        # Reads must fail closed before the bounded physical purge catches up.
        if self._connection.execute("SELECT enabled FROM retention_policy").fetchone()[0]:
            if created_at <= time.time() - (365 if reference else 7) * 86400:
                return False
        if reference:
            return True
        owners = self._connection.execute("SELECT owner_id,reference FROM activity_reference WHERE observation_id=?", (identifier,)).fetchall()
        if any(owner['owner_id'] == 'independent' for owner in owners):
            return True
        return not owners or self.activity_authorized is not None and any(
            self.activity_authorized(self._open(owner['reference'])) for owner in owners)

    def close(self) -> None:
        with self._lock:
            self._connection.close()

    def backup_to(self, destination: Path) -> dict:
        """Consistent encrypted snapshot into a new private directory.

        The key is included for recovery. Protect the whole directory like the
        live gallery. A failed backup remains incomplete, without a manifest.
        """
        destination.mkdir(parents=True, exist_ok=False, mode=0o700)
        destination.chmod(0o700)
        with self._lock:
            database = destination / "gallery.sqlite3"
            descriptor = os.open(database, os.O_CREAT | os.O_EXCL | os.O_WRONLY, 0o600)
            os.close(descriptor)
            backup = sqlite3.connect(database)
            try:
                self._connection.backup(backup)
                if backup.execute("PRAGMA integrity_check").fetchone()[0] != "ok":
                    raise IdentityConflict("backup integrity check failed")
                if backup.execute("PRAGMA foreign_key_check").fetchone() is not None:
                    raise IdentityConflict("backup foreign key check failed")
                version = backup.execute("PRAGMA user_version").fetchone()[0]
                revision = backup.execute("SELECT revision FROM gallery").fetchone()[0]
            finally:
                backup.close()
            self._write_private_file(
                destination / "gallery.key", (self.directory / "gallery.key").read_bytes()
            )
            manifest = {
                "format": "toposync-identity-backup-v1",
                "schema_version": version,
                "scope_hash": self.directory.name,
                "gallery_revision": revision,
                "created_at": time.time(),
                "sha256": {
                    name: self._file_hash(destination / name)
                    for name in ("gallery.sqlite3", "gallery.key")
                },
            }
            # Completion marker written last; never treat partial files as a backup.
            self._write_private_file(destination / "manifest.json", _json(manifest))
        return manifest

    @staticmethod
    def _write_private_file(path: Path, data: bytes) -> None:
        descriptor = os.open(path, os.O_CREAT | os.O_EXCL | os.O_WRONLY, 0o600)
        with os.fdopen(descriptor, "wb") as stream:
            stream.write(data)
            stream.flush()
            os.fsync(stream.fileno())

    @staticmethod
    def _file_hash(path: Path) -> str:
        digest = hashlib.sha256()
        with path.open("rb") as stream:
            for chunk in iter(lambda: stream.read(1024 * 1024), b""):
                digest.update(chunk)
        return digest.hexdigest()

    @classmethod
    def restore_backup(cls, backup: Path, directory: Path, *, scope: str) -> "IdentityStore":
        """Restore into a fresh scope directory; never replace a running gallery."""
        scope_hash = hashlib.sha256(scope.encode()).hexdigest()[:32]
        try:
            manifest_path = backup / "manifest.json"
            if manifest_path.is_symlink() or manifest_path.stat().st_size > 8192:
                raise ValueError("invalid backup manifest")
            manifest = json.loads(manifest_path.read_bytes())
            if (
                manifest.get("format") != "toposync-identity-backup-v1"
                or manifest.get("scope_hash") != scope_hash
                or manifest.get("schema_version") != 1
            ):
                raise ValueError("incompatible backup")
            for name in ("gallery.sqlite3", "gallery.key"):
                path = backup / name
                if (
                    path.is_symlink()
                    or not path.is_file()
                    or cls._file_hash(path) != manifest["sha256"][name]
                ):
                    raise ValueError("backup file integrity failed")
            cipher = Fernet((backup / "gallery.key").read_bytes())
            connection = sqlite3.connect(
                (backup / "gallery.sqlite3").resolve().as_uri() + "?mode=ro", uri=True
            )
            try:
                if connection.execute("PRAGMA integrity_check").fetchone()[0] != "ok":
                    raise ValueError("backup database integrity failed")
                if connection.execute("PRAGMA foreign_key_check").fetchone() is not None:
                    raise ValueError("backup foreign key integrity failed")
                if connection.execute("PRAGMA user_version").fetchone()[0] != 1:
                    raise ValueError("unsupported backup schema")
                if (
                    connection.execute("SELECT revision FROM gallery").fetchone()[0]
                    != manifest["gallery_revision"]
                ):
                    raise ValueError("backup revision differs")
                for table, columns in (
                    ("activity_reference", ("reference",)),
                    ("identity", ("name",)),
                    ("observation", ("evidence", "crop")),
                    ("occurrence", ("decision",)),
                    ("observation_decision", ("decision",)),
                    ("feedback", ("changes", "result")),
                    ("reference_representation", ("evidence",)),
                ):
                    if (
                        table in {"activity_reference", "reference_representation", "observation_decision"}
                        and connection.execute(
                            "SELECT 1 FROM sqlite_master WHERE type='table' AND name=?", (table,)
                        ).fetchone()
                        is None
                    ):
                        continue
                    for row in connection.execute(f"SELECT {','.join(columns)} FROM {table}"):
                        for value in row:
                            if value is not None:
                                cipher.decrypt(value)
            finally:
                connection.close()
        except Exception as exc:
            raise IdentityConflict("backup is incomplete, incompatible or damaged") from exc
        target = directory / scope_hash
        directory.mkdir(parents=True, exist_ok=True, mode=0o700)
        if os.path.lexists(target):
            raise FileExistsError(target)
        with tempfile.TemporaryDirectory(dir=directory, prefix=".restore-") as staging:
            staged = Path(staging) / scope_hash
            staged.mkdir(mode=0o700)
            for name in ("gallery.sqlite3", "gallery.key"):
                descriptor = os.open(staged / name, os.O_CREAT | os.O_EXCL | os.O_WRONLY, 0o600)
                with os.fdopen(descriptor, "wb") as output, (backup / name).open("rb") as source:
                    for chunk in iter(lambda: source.read(1024 * 1024), b""):
                        output.write(chunk)
                    output.flush()
                    os.fsync(output.fileno())
                if cls._file_hash(staged / name) != manifest["sha256"][name]:
                    raise IdentityConflict("backup changed during recovery")
            # Verify schema initialization and key loading before publishing the complete directory.
            cls(Path(staging), scope=scope).close()
            if os.path.lexists(target):
                raise FileExistsError(target)
            staged.rename(target)
        return cls(directory, scope=scope)

    def _seal(self, value: Any) -> bytes:
        return self._cipher.encrypt(_json(value))

    def _open(self, value: bytes) -> Any:
        return json.loads(self._cipher.decrypt(value))

    @contextlib.contextmanager
    def _transaction(self, *, immediate: bool = True) -> Iterator[sqlite3.Connection]:
        with self._lock:
            self._connection.execute("BEGIN IMMEDIATE" if immediate else "BEGIN")
            try:
                yield self._connection
                self._connection.execute("COMMIT")
            except BaseException:
                self._connection.execute("ROLLBACK")
                raise

    @property
    def revision(self) -> int:
        with self._lock:
            return self._connection.execute("SELECT revision FROM gallery").fetchone()[0]

    def _identity(self, connection, identity_id: str):
        row = connection.execute("SELECT * FROM identity WHERE id=?", (identity_id,)).fetchone()
        if row is None or row["merged_into"] is not None:
            raise IdentityConflict("identity does not exist or has been merged")
        return row

    def list_identities(
        self, *, species: str | None = None, search: str = "", identity_ids: set[str] | None = None
    ) -> list[dict]:
        parameters = sorted(identity_ids) if identity_ids is not None else []
        if identity_ids is not None and not parameters:
            return []
        if len(parameters) > 32:
            raise ValueError("identity summary selection exceeds budget")
        query = "SELECT * FROM identity WHERE merged_into IS NULL"
        if identity_ids is not None:
            query += " AND id IN (" + ",".join("?" for _ in parameters) + ")"
        with self._lock:
            rows = self._connection.execute(query + " ORDER BY id", parameters).fetchall()
            result = []
            for row in rows:
                name = self._open(row["name"])
                if (
                    species and row["species"] != species
                ) or search.casefold() not in name.casefold():
                    continue
                counts = self._connection.execute(
                    "SELECT count(DISTINCT occurrence_id), sum(reference) FROM available_observation WHERE identity_id=?",
                    (row["id"],),
                ).fetchone()
                representative = self._connection.execute(
                    "SELECT o.id, p.observation_id IS NOT NULL AS selected FROM available_observation o "
                    "LEFT JOIN profile_portrait p ON p.identity_id=o.identity_id AND p.observation_id=o.id "
                    "WHERE o.identity_id=? AND o.confirmed=1 AND o.crop IS NOT NULL "
                    "ORDER BY selected DESC, o.reference DESC, o.quality DESC, o.id LIMIT 1",
                    (row["id"],),
                ).fetchone()
                result.append(
                    {
                        "representative_id": representative["id"] if representative else None,
                        "portrait_selected": bool(representative and representative["selected"]),
                        "id": row["id"],
                        "species": row["species"],
                        "name": name,
                        "revision": row["revision"],
                        "occurrences": counts[0],
                        "references": counts[1] or 0,
                    }
                )
            return sorted(result, key=lambda item: (item["name"].casefold(), item["id"]))

    def album_preferences(self, account: str) -> tuple[str, set[str]]:
        with self._lock:
            order = self._connection.execute(
                "SELECT ordering FROM album_order WHERE account=?", (account,)
            ).fetchone()
            favorites = self._connection.execute(
                "SELECT identity_id FROM album_favorite WHERE account=?", (account,)
            ).fetchall()
            return (order[0] if order else "name"), {row[0] for row in favorites}

    def prune_album_preferences(self, installation: str, local_user_exists: Callable[[str], bool]) -> None:
        with self._lock:
            accounts = [row[0] for row in self._connection.execute(
                "SELECT account FROM album_order UNION SELECT account FROM album_favorite"
            )]
        obsolete = []
        for account in accounts:
            namespace, kind, user_id = account.split(":", 2)
            if namespace != installation or (kind == "local" and not local_user_exists(user_id)):
                obsolete.append((account,))
        if obsolete:
            with self._transaction() as db:
                db.executemany("DELETE FROM album_order WHERE account=?", obsolete)
                db.executemany("DELETE FROM album_favorite WHERE account=?", obsolete)

    def set_album_order(self, account: str, order: str) -> None:
        with self._transaction() as db:
            db.execute(
                "INSERT INTO album_order(account,ordering) VALUES (?,?) "
                "ON CONFLICT(account) DO UPDATE SET ordering=excluded.ordering",
                (account, order),
            )

    def set_favorite(self, account: str, identity_id: str, favorite: bool, *,
                     authorize_cameras: Callable[[set[str]], None]) -> None:
        with self._transaction() as db:
            authorize_cameras(self.camera_ids(identity_id=identity_id))
            if not db.execute(
                "SELECT 1 FROM identity WHERE id=? AND merged_into IS NULL", (identity_id,)
            ).fetchone():
                raise KeyError(identity_id)
            if favorite:
                db.execute("INSERT OR IGNORE INTO album_favorite VALUES (?,?)", (account, identity_id))
            else:
                db.execute("DELETE FROM album_favorite WHERE account=? AND identity_id=?", (account, identity_id))

    def set_portrait(
        self, identity_id: str, observation_id: str | None, *, previous_observation_id: str | None,
        expected_revision: int, authorize_cameras: Callable[[set[str]], None],
    ) -> None:
        # This display preference is independent of the revision used by recognition.
        with self._transaction() as connection:
            cameras = self.camera_ids(identity_id=identity_id)
            if observation_id is not None:
                cameras.update(self.camera_ids(observation_id=observation_id))
            authorize_cameras(cameras)
            self._identity(connection, identity_id)
            if observation_id is not None and not connection.execute(
                "SELECT 1 FROM available_observation WHERE id=? AND identity_id=? AND confirmed=1 AND crop IS NOT NULL",
                (observation_id, identity_id),
            ).fetchone():
                raise IdentityConflict("portrait requires an available confirmed photo of this profile")
            current = connection.execute(
                "SELECT o.id FROM profile_portrait p LEFT JOIN available_observation o ON o.id=p.observation_id "
                "AND o.identity_id=p.identity_id AND o.confirmed=1 AND o.crop IS NOT NULL WHERE p.identity_id=?",
                (identity_id,),
            ).fetchone()
            selected = current["id"] if current else None
            if observation_id == selected and (observation_id is not None or current is None):
                return
            if self.revision != expected_revision or selected != previous_observation_id:
                raise IdentityConflict("profile changed; reload before editing")
            if observation_id is None:
                connection.execute("DELETE FROM profile_portrait WHERE identity_id=?", (identity_id,))
            else:
                connection.execute(
                    "INSERT INTO profile_portrait(identity_id,observation_id) VALUES(?,?) "
                    "ON CONFLICT(identity_id) DO UPDATE SET observation_id=excluded.observation_id",
                    (identity_id, observation_id),
                )

    def _diagnostic_expired(self, decision: RecognitionDecision) -> bool:
        return not decision.embedding_space and decision.observation_id is None and bool(
            self._connection.execute(
                "SELECT 1 FROM occurrence_retention,retention_policy "
                "WHERE id=? AND enabled=1 AND received_at<?",
                (decision.occurrence_id, time.time() - 90 * 86400),
            ).fetchone()
        )

    def _continuity_supported(self, current: RecognitionDecision) -> bool:
        if current.provenance != "continuity":
            return True
        # A retained low-quality crop cannot replace the unavailable capture that supplied its name.
        row = self._connection.execute(
            "SELECT d.decision FROM available_observation o JOIN observation_decision d ON d.id=o.id "
            "WHERE o.occurrence_id=? AND o.identity_id=? AND o.confirmed=0 AND o.eligible=1 "
            "AND o.rowid<=(SELECT rowid FROM observation WHERE id=?) ORDER BY o.rowid DESC LIMIT 1",
            (current.occurrence_id, current.identity_id, current.observation_id),
        ).fetchone()
        if not row:
            return False
        saved = RecognitionDecision.model_validate(self._open(row["decision"]))
        return (
            saved.provenance == "automatic" and saved.identity_id == current.identity_id
            and saved.evidence_at == current.evidence_at and saved.policy_fingerprint == current.policy_fingerprint
            and saved.gallery_revision == current.gallery_revision
        )

    def decision(self, occurrence_id: str) -> RecognitionDecision | None:
        with self._lock:
            current = self._stored_decision(occurrence_id)
            if current and self._diagnostic_expired(current):
                return None
            return self._available_decision(current) if current else None

    def _available_decision(self, current: RecognitionDecision) -> RecognitionDecision | None:
        if current.observation_id and not self._connection.execute(
            "SELECT 1 FROM available_observation WHERE id=?", (current.observation_id,)
        ).fetchone():
            return None
        if not self._continuity_supported(current):
            return current.model_copy(update={"status": "unobservable", "provenance": "none",
                "identity_id": None, "candidate_ids": (), "reason": "evidence_unavailable"})
        return current

    def _stored_decision(self, occurrence_id: str) -> RecognitionDecision | None:
        with self._lock:
            row = self._connection.execute(
                "SELECT decision FROM occurrence WHERE id=?", (occurrence_id,)
            ).fetchone()
            return self._read_occurrence_decision(row[0]) if row else None

    def _read_occurrence_decision(self, sealed: bytes) -> RecognitionDecision:
        decision = RecognitionDecision.model_validate(self._open(sealed))
        # A historical prediction can outlive a profile created by a reversible identification.
        # Resolve its few IDs without scanning every stored visit when that action is undone.
        identifiers = set(decision.candidate_ids)
        if decision.identity_id is not None:
            identifiers.add(decision.identity_id)
        if not identifiers:
            return decision
        placeholders = ",".join("?" for _ in identifiers)
        # An unassigned visit can suggest a profile without owning an observation
        # attached to it. Follow only the IDs in this decision, including legacy merges.
        active = dict(self._connection.execute(
            f"WITH RECURSIVE chain(original,id,merged_into) AS ("
            f"SELECT id,id,merged_into FROM identity WHERE id IN ({placeholders}) "
            "UNION SELECT c.original,i.id,i.merged_into FROM chain c "
            "JOIN identity i ON i.id=c.merged_into) "
            "SELECT original,id FROM chain WHERE merged_into IS NULL AND (original IS ? OR NOT EXISTS ("
            "SELECT 1 FROM rejection r WHERE r.occurrence_id=? AND r.identity_id=chain.id))",
            (*identifiers, decision.identity_id if decision.provenance == "human" else None, decision.occurrence_id),
        ))
        if len(active) == len(identifiers) and all(key == value for key, value in active.items()):
            return decision
        remaining = tuple(dict.fromkeys(active[item] for item in decision.candidate_ids if item in active))
        updates = {
            "candidate_ids": remaining,
            "identity_id": active.get(decision.identity_id),
            "revision": decision.revision + len(identifiers - active.keys()),
        }
        if (decision.identity_id is not None and decision.identity_id not in active) or decision.status == "suggested":
            updates.update(identity_id=None, provenance="none", status="suggested" if remaining else "unknown",
                           reason="confirmation_required" if remaining else "no_match")
        return decision.model_copy(update=updates)

    def validated_decision(
        self,
        occurrence_id: str,
        *,
        decision_revision: int,
        observed_at: float,
        max_age_seconds: float,
    ) -> RecognitionDecision | None:
        """Read a consumer decision and its invalidation state under one lock.

        Media time is compared with evidence time, never with wall-clock time.
        Refreshing a packet must not renew automatic identity continuity.
        """
        with self._lock:
            current = self.decision(occurrence_id)
            if current is None or current.revision != decision_revision:
                return None
            return self._validated_decision(current, observed_at=observed_at, max_age_seconds=max_age_seconds)

    def _validated_decision(self, current, *, observed_at, max_age_seconds, policies=None):
        with self._lock:
            if current.gallery_revision != self.revision or not self._continuity_supported(current):
                return None
            if current.identity_id and current.provenance != "human":
                if self._connection.execute('SELECT enabled FROM retention_policy').fetchone()[0] and self._connection.execute(
                    'SELECT 1 FROM observation WHERE reference=1 AND created_at<=? LIMIT 1', (time.time() - 365 * 86400,)).fetchone():
                    return None
                row = self._connection.execute(
                    "SELECT species FROM occurrence WHERE id=?", (current.occurrence_id,)
                ).fetchone()
                key = (row["species"], current.embedding_space)
                policy = self._active_policy(key) if policies is None else policies.get(key)
                if (
                    policy is None
                    or not policy.automatic_enabled
                    or current.policy_fingerprint != policy.fingerprint()
                    or not 0
                    <= observed_at - current.evidence_at
                    <= min(max_age_seconds, policy.continuity_seconds)
                ):
                    return None
            return current

    def activity_participants(self, document: dict, *, authorize_cameras: Callable[[set[str]], bool | None], policies=None) -> dict:
        """Resolve current names only through retained captures owned by this activity."""
        result = {key: {"status": "unknown"} for key in document["participants"]}
        with self._lock:
            if self.activity_authorized is None or not document["enrichment_allowed"]:
                return result
            rows = self._connection.execute(
                "SELECT occurrence_id,observation_id,reference FROM activity_reference WHERE owner_id=?",
                (document["id"],)).fetchall()
            references = [(row, self._open(row["reference"])) for row in rows]
            candidates = {}
            conflicts = set()
            for item in document["enrichments"]:
                target = item.get("identity_occurrence_id")
                if item["kind"] != "recognition" or not target:
                    continue
                reference = {"occurrence_id": document["id"], "privacy_revision": document["privacy_revision"],
                    "participant_id": item["participant_id"], "evidence_id": item["evidence_id"], "observed_at": item["observed_at"]}
                owned = {row["observation_id"] for row, saved in references if row["occurrence_id"] == target and saved == reference}
                if not owned or not self.activity_authorized(reference):
                    continue
                for observation_id in owned:
                    saved = self._connection.execute(
                        "SELECT o.identity_id,o.confirmed,d.decision,c.camera_id FROM available_observation o JOIN occurrence c ON c.id=o.occurrence_id "
                        "LEFT JOIN observation_decision d ON d.id=o.id WHERE o.id=?", (observation_id,)).fetchone()
                    sample = document["evidence"].get(item["evidence_id"])
                    if saved is None or not sample or sample["camera_id"] != saved["camera_id"]:
                        continue
                    if saved['confirmed']:
                        current = RecognitionDecision(occurrence_id=target, observation_id=observation_id,
                            identity_id=saved['identity_id'], status='recognized' if saved['identity_id'] else 'unknown',
                            provenance='human', evidence_at=item['observed_at'], gallery_revision=self.revision,
                            revision=self.revision, reason='confirmed' if saved['identity_id'] else 'human_unassigned')
                    elif saved['decision'] is not None:
                        current = RecognitionDecision.model_validate(self._open(saved['decision']))
                        if current.provenance == 'human' or current.identity_id != saved['identity_id']:
                            continue
                        camera_policies = policies.get(saved["camera_id"], {}) if policies is not None else None
                        current = self._validated_decision(current, observed_at=item['observed_at'], max_age_seconds=0, policies=camera_policies)
                    else:
                        continue
                    if current is not None and current.reason == 'identity_conflict':
                        conflicts.add(item['participant_id'])
                    if current is None or current.status != "recognized" or current.identity_id is None:
                        continue
                    identity = self._identity(self._connection, current.identity_id)
                    if authorize_cameras(self.camera_ids(identity_id=current.identity_id)) is False:
                        continue
                    candidates.setdefault(item["participant_id"], {})[current.identity_id] = {
                        "status": "recognized", "identity_id": current.identity_id,
                        "name": self._open(identity["name"]), "provenance": current.provenance,
                        "gallery_revision": self.revision, "decision_revision": current.revision,
                        "evidence_id": item["evidence_id"], "observed_at": item["observed_at"]}
            for key, identities in candidates.items():
                result[key] = next(iter(identities.values())) if len(identities) == 1 and key not in conflicts else {
                    "status": "unknown", "reason": "conflicting_identities"}
            if not all(self.activity_authorized(saved) for _, saved in references):
                return {key: {"status": "unknown"} for key in document["participants"]}
            return result

    def inspection_identity(self, occurrence_id: str, *, decision_revision: int, observed_at: float,
                            camera_id: str | None, authorize_cameras: Callable) -> dict | None:
        """Return only a current authorized name; never candidates, vectors or a fake probability."""
        with self._lock:
            row = self._connection.execute("SELECT camera_id FROM occurrence WHERE id=?", (occurrence_id,)).fetchone()
            if row is None or row["camera_id"] != camera_id:
                return None
            current = self.validated_decision(occurrence_id, decision_revision=decision_revision,
                observed_at=observed_at, max_age_seconds=10)
            if current is None:
                return None
            result = {"status": current.status, "provenance": current.provenance,
                      "decision_revision": current.revision, "gallery_revision": self.revision}
            if current.identity_id is not None:
                if authorize_cameras(self.camera_ids(identity_id=current.identity_id)) is False:
                    return None
                identity = self._identity(self._connection, current.identity_id)
                result["name"] = self._open(identity["name"])[:64]
            return result

    def activity_artifacts(self, document: dict) -> dict:
        with self._lock:
            enabled = bool(self._connection.execute('SELECT enabled FROM retention_policy').fetchone()[0])
            artifacts = []
            if document['enrichment_allowed'] and self.activity_authorized is not None:
                rows = self._connection.execute('SELECT r.reference,o.id,o.reference AS human_reference,o.created_at,c.camera_id,'
                    'o.crop IS NOT NULL AS has_image FROM activity_reference r '
                    'JOIN available_observation o ON o.id=r.observation_id JOIN occurrence c ON c.id=o.occurrence_id '
                    'WHERE r.owner_id=? ORDER BY o.id', (document['id'],)).fetchall()
                for row in rows:
                    reference = self._open(row['reference'])
                    sample = document['evidence'].get(reference.get('evidence_id'))
                    if not sample or sample['camera_id'] != row['camera_id'] or sample['participant_id'] != reference.get('participant_id') or not self.activity_authorized(reference):
                        continue
                    expires_at = document['expires_at']
                    if enabled:
                        expires_at = min(expires_at, row['created_at'] + (365 if row['human_reference'] else 7) * 86400)
                    artifacts.append({'id': row['id'], 'evidence_id': reference['evidence_id'],
                        'participant_id': reference['participant_id'], 'has_image': bool(row['has_image']),
                        'expires_at': expires_at})
            return {'state': 'retained' if artifacts else 'not_retained', 'artifacts': artifacts,
                'gallery_retention': {'enabled': enabled, 'transient_days': 7, 'reference_days': 365, 'curation_history_days': 90},
                'independent_uses': 'retained_by_their_own_policy', 'maintenance_error': self.maintenance_error}

    def observation_context(self, observation_id: str) -> dict | None:
        with self._lock:
            row = self._connection.execute(
                "SELECT evidence FROM available_observation WHERE id=?", (observation_id,)
            ).fetchone()
            if row is None:
                raise KeyError(observation_id)
            evidence = IdentityEvidence.model_validate(self._open(row["evidence"]))
            return evidence.spatial_context.model_dump() if evidence.spatial_context else None

    def observations(self, *, identity_id: str | None = None, limit: int = 100) -> list[dict]:
        if not 1 <= limit <= 500:
            raise ValueError("limit must be between 1 and 500")
        with self._lock:
            rows = self._connection.execute(
                "SELECT id, occurrence_id, species, quality, eligible, identity_id, confirmed, reference, cluster_id "
                "FROM available_observation WHERE (? IS NULL OR identity_id=?) ORDER BY created_at DESC LIMIT ?",
                (identity_id, identity_id, limit),
            ).fetchall()
            return [dict(row) for row in rows]

    def observation_page(
        self,
        *,
        identity_id: str | None = None,
        species: str | None = None,
        unassigned: bool = False,
        limit: int = 100,
        cursor: str | None = None,
        principal: str,
        can_read_camera: Callable[[str], bool],
    ) -> dict:
        """Stable insertion-order pages, filtered by current access before pagination.

        The encrypted cursor binds the user, selection and gallery revision. New
        frames wait for a refresh; a curation change invalidates the selection.
        No image or vector is loaded while scanning the bounded gallery.
        """
        if not 1 <= limit <= 100:
            raise ValueError("invalid page size")
        selection = [principal, identity_id, species, unassigned]
        with self._lock:
            revision = self.revision
            maximum = self._connection.execute(
                "SELECT coalesce(max(rowid),0) FROM observation"
            ).fetchone()[0]
            before = maximum + 1
            if cursor:
                try:
                    token = self._open(cursor.encode("ascii"))
                    if token["purpose"] != "observation-page" or token["selection"] != selection:
                        raise ValueError("cursor selection differs")
                    if token["revision"] != revision:
                        raise IdentityConflict("Gallery changed; refresh the photos")
                    maximum, before = token["maximum"], token["before"]
                    if (
                        type(maximum) is not int
                        or type(before) is not int
                        or not 0 < before <= maximum + 1
                    ):
                        raise ValueError("invalid cursor position")
                except IdentityConflict:
                    raise
                except Exception as exc:
                    raise ValueError("invalid page cursor") from exc
            rows = self._connection.execute(
                "SELECT o.rowid AS position,o.id,o.occurrence_id,o.species,o.quality,o.eligible,"
                "o.identity_id,o.confirmed,o.reference,o.cluster_id,c.camera_id,o.crop IS NOT NULL AS has_image "
                "FROM available_observation o JOIN occurrence c ON c.id=o.occurrence_id "
                "WHERE o.rowid<=? AND o.rowid<? AND (? IS NULL OR o.identity_id=?) "
                "AND (? IS NULL OR o.species=?) AND (?=0 OR o.identity_id IS NULL) "
                "ORDER BY o.rowid DESC",
                (maximum, before, identity_id, identity_id, species, species, unassigned),
            )
            access: dict[str, bool] = {}
            result = []
            next_cursor = None
            position = before
            for row in rows:
                camera = row["camera_id"]
                if camera not in access:
                    access[camera] = can_read_camera(camera)
                if not access[camera]:
                    continue
                if len(result) == limit:
                    next_cursor = self._seal(
                        {
                            "purpose": "observation-page",
                            "selection": selection,
                            "revision": revision,
                            "maximum": maximum,
                            "before": position,
                        }
                    ).decode("ascii")
                    break
                position = row["position"]
                item = {key: row[key] for key in row.keys() if key not in {"position", "camera_id"}}
                item["has_image"] = bool(row["has_image"])
                result.append(item)
            return {"observations": result, "revision": revision, "next_cursor": next_cursor}

    def history_scope(
        self, identity_id: str, *, association: str = "human",
        authorize_cameras: Callable[[set[str]], None],
    ) -> dict:
        """Current accepted decisions, never candidate proximity or historical assignments.

        A shared transaction keeps decisions, conservative access scope and revision
        coherent even when another connection curates the gallery during this read.
        Only decision metadata is decrypted, never crops or embedding evidence.
        """
        if association not in {"human", "recognized"}:
            raise ValueError("Invalid identity association selection")
        with self._transaction() as connection:
            authorized = self.camera_ids(identity_id=identity_id)
            authorize_cameras(authorized)
            identity = self._identity(connection, identity_id)
            occurrences = []
            for row in connection.execute("SELECT id,camera_id,decision FROM occurrence ORDER BY id"):
                decision = self.decision(row["id"])
                if (decision is None or decision.status != "recognized" or decision.identity_id != identity_id
                        or association == "human" and decision.provenance != "human"):
                    continue
                if row["camera_id"] not in authorized:
                    authorize_cameras({row["camera_id"]})
                    authorized.add(row["camera_id"])
                occurrences.append({"occurrence_id": row["id"], "camera_id": row["camera_id"], "provenance": decision.provenance,
                                    "decision_revision": decision.revision, "evidence_at": decision.evidence_at})
            return {"identity_id": identity_id, "species": identity["species"], "association": association,
                    "revision": self.revision, "occurrences": occurrences}

    def occurrence_summary(self, occurrence_id: str, *, authorize_cameras: Callable[[set[str]], None]) -> dict | None:
        """Read the name and its camera permissions from the same SQLite snapshot."""
        with self._transaction(immediate=False) as connection:
            item = self._summary_member(connection, occurrence_id, authorize_cameras)
            return {"name": item["name"], "closed": item["closed"]} if item else None

    def _summary_member(self, connection, occurrence_id, authorize_cameras):
        decision = self.decision(occurrence_id)
        if decision is None:
            return None
        row = connection.execute("SELECT camera_id,species,closed FROM occurrence WHERE id=?", (occurrence_id,)).fetchone()
        authorize_cameras({row["camera_id"]})
        name = None
        if decision.identity_id:
            authorize_cameras(self.camera_ids(identity_id=decision.identity_id))
            name = self._open(self._identity(connection, decision.identity_id)["name"])
        return {"name": name, "closed": bool(row["closed"]), "camera_id": row["camera_id"], "species": row["species"], "status": decision.status}

    def group_summary(self, members: dict[str, str], camera_id: str, *, authorize_cameras: Callable[[set[str]], None]) -> dict | None:
        names = []
        remaining: dict[str, int] = {}
        closed = True
        with self._transaction(immediate=False) as connection:
            for occurrence_id, species in members.items():
                item = self._summary_member(connection, occurrence_id, authorize_cameras)
                if item is None or item["species"] != species or item["camera_id"] != camera_id:
                    return None
                closed = closed and item["closed"]
                if item["name"]:
                    names.append(item["name"])
                elif item["status"] in {"suggested", "unknown"}:
                    remaining[species] = remaining.get(species, 0) + 1
                else:
                    return None
        return {"names": names, "remaining": remaining, "closed": closed}

    def occurrence_details(self, occurrence_id: str) -> dict | None:
        with self._lock:
            row = self._connection.execute(
                "SELECT * FROM occurrence WHERE id=?", (occurrence_id,)
            ).fetchone()
            if row is None:
                return None
            decision = self.decision(occurrence_id)
            if decision is None:
                return None
            observations = [
                {**item, "has_image": bool(item["has_image"])}
                for item in self._connection.execute(
                    "SELECT id,quality,eligible,identity_id,confirmed,reference,cluster_id,crop IS NOT NULL AS has_image "
                    "FROM available_observation "
                    "WHERE occurrence_id=? ORDER BY quality DESC,id",
                    (occurrence_id,),
                )
            ]
            return {
                "id": row["id"],
                "species": row["species"],
                "camera_id": row["camera_id"],
                "closed": bool(row["closed"]),
                "decision": decision.model_dump(),
                "observations": observations,
                "revision": self.revision,
            }

    def camera_ids(
        self, *, identity_id: str | None = None, observation_id: str | None = None
    ) -> set[str]:
        with self._lock:
            if identity_id is not None:
                cameras = {
                    row[0]
                    for row in self._connection.execute(
                        "SELECT camera_id FROM identity_camera WHERE identity_id=?", (identity_id,)
                    )
                }
                # A profile without provenance is never implicitly visible to all cameras.
                return cameras or {"*"}
            cameras = {
                row[0]
                for row in self._connection.execute(
                    "SELECT DISTINCT c.camera_id FROM observation o JOIN occurrence c ON c.id=o.occurrence_id "
                    "WHERE (? IS NULL OR o.id=?)",
                    (observation_id, observation_id),
                )
            }
            if observation_id is None:
                cameras.update(
                    row[0]
                    for row in self._connection.execute(
                        "SELECT camera_id FROM identity_camera UNION SELECT camera_id FROM occurrence"
                    )
                )
            return cameras

    def curation_camera_ids(self, values: dict) -> set[str]:
        """Resolve the full mutation scope for both API reads and curation transactions."""
        with self._lock:
            cameras: set[str] = set()
            identities = {
                values[key] for key in ("identity_id", "source_id", "target_id") if values.get(key)
            }
            for observation_id in values.get("observation_ids", []):
                cameras.update(self.camera_ids(observation_id=observation_id))
                # Assign/unassign can refresh the entire occurrence decision.
                identities.update(
                    row[0]
                    for row in self._connection.execute(
                        "SELECT DISTINCT identity_id FROM observation WHERE identity_id IS NOT NULL AND occurrence_id "
                        "IN (SELECT occurrence_id FROM observation WHERE id=?)",
                        (observation_id,),
                    )
                )
            for identity_id in identities:
                cameras.update(self.camera_ids(identity_id=identity_id))
            return cameras

    def history(self, *, limit: int = 30) -> list[dict]:
        with self._lock:
            return [
                dict(row)
                for row in self._connection.execute(
                    "SELECT id,actor,action,revision,created_at,undone FROM feedback ORDER BY revision DESC LIMIT ?",
                    (max(1, min(100, limit)),),
                )
            ]

    def image(self, observation_id: str) -> bytes | None:
        with self._lock:
            row = self._connection.execute(
                "SELECT crop FROM available_observation WHERE id=?", (observation_id,)
            ).fetchone()
            if row is None:
                raise KeyError(observation_id)
            return self._cipher.decrypt(row[0]) if row[0] else None

    def _cluster_plan(
        self, rows: list[dict], policy: RecognitionPolicy, batch_size: int
    ) -> tuple[list[dict], dict[str, str | None], int]:
        """CPU work runs outside SQLite transactions and the gallery lock."""
        import numpy as np

        vectors = {}
        captures = {}
        feature_count = 0
        for row in rows:
            evidence = self._open(row["evidence"])
            captures[row["id"]] = _capture_keys(evidence)
            vector = evidence["vector"]
            feature_count += len(vector)
            if feature_count > 8 * 1024 * 1024:
                raise IdentityCapacityError("clustering feature memory budget reached")
            vectors[row["id"]] = np.asarray(vector, dtype=np.float64)
        threshold = policy.clustering_similarity

        def group_score(row, members, best_score=-2.0):
            vector = vectors[row["id"]]
            score = 1.0
            for member in members:
                other = vectors[member["id"]]
                if other.size != vector.size:
                    return -2.0
                if threshold == 1.0:
                    if not np.array_equal(vector, other):
                        return -2.0
                else:
                    score = min(score, max(-1.0, float(vector @ other)))
                    # Another member can only reduce the complete-link score.
                    if score < threshold or score <= best_score:
                        break
                if row["occurrence_id"] != member["occurrence_id"] and _same_capture(
                    captures[row["id"]], captures[member["id"]]
                ):
                    return -2.0
            return score

        groups: list[list[dict]] = []
        stored: dict[str, list[dict]] = {}
        pending = []
        assignments: dict[str, str | None] = {}
        for row in rows:
            if row["cluster_id"]:
                stored.setdefault(row["cluster_id"], []).append(row)
            else:
                pending.append(row)
        for cluster_id, members in sorted(stored.items()):
            members.sort(key=lambda row: row["id"])
            # Check distinct pairs. A singleton is valid at every threshold.
            valid = len(members) <= 32 and all(
                group_score(member, members[:index]) >= threshold
                for index, member in enumerate(members) if index
            )
            if valid:
                groups.append(members)
            else:
                pending.extend(members)
                assignments.update((row["id"], None) for row in members)
        pending.sort(key=lambda row: (row["created_at"], row["id"]))
        selected = pending[:batch_size]
        for row in selected:
            best_group = None
            best_score = -2.0
            for group in groups:
                if len(group) >= 32:
                    continue
                score = group_score(row, group, best_score)
                if score >= threshold and score > best_score:
                    best_group, best_score = group, score
            if best_group is None:
                groups.append([row])
            else:
                best_group.append(row)
        proposals = []
        for group in groups:
            members = sorted(row["id"] for row in group)
            cluster_id = hashlib.sha256(
                _json([self.scope, policy.calibration_revision, members])
            ).hexdigest()
            assignments.update((member, cluster_id) for member in members)
            proposals.append(
                {
                    "id": cluster_id,
                    "observation_ids": members,
                    "occurrences": len({row["occurrence_id"] for row in group}),
                }
            )
        return (
            sorted(proposals, key=lambda item: item["id"]),
            assignments,
            len(pending) - len(selected),
        )

    def cluster_unknowns(self, policy: RecognitionPolicy, *, batch_size: int = 128, require_active: bool = False, skip_settled: bool = False) -> dict:
        if not 1 <= batch_size <= 128:
            raise ValueError("clustering batch must contain at most 128 observations")
        selection = (
            " WHERE o.identity_id IS NULL AND o.confirmed=0 AND o.eligible=1 AND o.species=? AND o.space=? "
            "ORDER BY o.created_at,o.id LIMIT ?"
        )
        query = (
            "SELECT o.id,o.occurrence_id,o.evidence,o.cluster_id,o.created_at,d.decision "
            "FROM available_observation o LEFT JOIN observation_decision d ON d.id=o.id" + selection
        )
        key = (policy.species, policy.embedding_space)
        parameters = (*key, self.max_observations + 1)
        with self._lock:
            revision = self.revision
            if require_active and self._active_policy(key) != policy:
                raise IdentityConflict("calibration changed while clustering")
            if skip_settled and key in self._settled_clusters:
                # The visible set can change through expiration or activity revocation without a gallery edit.
                ids = tuple(row[0] for row in self._connection.execute(
                    "SELECT o.id FROM available_observation o" + selection, parameters))
                if self._settled_clusters[key] == (policy, revision, ids):
                    return {"processed": 0, "limited": False, "revision": revision}
            rows = [dict(row) for row in self._connection.execute(query, parameters)]
        if len(rows) > self.max_observations:
            raise IdentityCapacityError("clustering observation budget reached")
        scanned_ids = tuple(row["id"] for row in rows) if skip_settled else ()
        if require_active:
            fingerprint = policy.fingerprint()
            rows = [row for row in rows if row["decision"] is not None
                    and self._open(row["decision"]).get("policy_fingerprint") == fingerprint]
        proposals, assignments, pending = self._cluster_plan(rows, policy, batch_size)
        changes = [
            (assignments[row["id"]], row["id"])
            for row in rows
            if row["id"] in assignments and row["cluster_id"] != assignments[row["id"]]
        ]
        with self._transaction() as connection:
            # Ingestion does not change the gallery revision. Check snapshot members
            # as well; new observations can safely wait until the next bounded batch.
            current = {row["id"]: dict(row) for row in connection.execute(query, parameters)}
            if require_active and self._active_policy((policy.species, policy.embedding_space)) != policy:
                raise IdentityConflict("calibration changed while clustering")
            if self.revision != revision or any(current.get(row["id"]) != row for row in rows):
                raise IdentityConflict(
                    "gallery changed while clustering; retry on next maintenance"
                )
            if changes:
                connection.executemany("UPDATE observation SET cluster_id=? WHERE id=?", changes)
                self._advance_maintenance_revision(connection, references_removed=False)
            if skip_settled and not pending:
                self._settled_clusters[key] = (policy, self.revision, scanned_ids)
            return {
                "clusters": proposals,
                "limited": pending > 0,
                "processed": len(rows),
                "revision": self.revision,
            }

    def _active_policy(self, key: tuple[str, str]) -> RecognitionPolicy | None:
        owners = self._policy_owners.get(key, {})
        first = next(iter(owners.values()), None)
        return first if all(policy == first for policy in owners.values()) else None

    def register_policy(self, policy: RecognitionPolicy, *, owner: object = None) -> None:
        with self._lock:
            key = (policy.species, policy.embedding_space)
            if not policy.calibrated_without_illumination_metadata:
                self._remove_policy_owner(key, owner)
                return
            if key not in self._policy_owners and len(self._policy_owners) >= 16:
                raise IdentityCapacityError("active calibration profile budget reached")
            self._policy_owners.setdefault(key, {})[owner] = policy

    def _remove_policy_owner(self, key: tuple[str, str], owner: object) -> None:
        owners = self._policy_owners.get(key)
        if owners is not None:
            owners.pop(owner, None)
            if not owners:
                del self._policy_owners[key]
                self._settled_clusters.pop(key, None)

    def unregister_policies(self, owner: object) -> None:
        with self._lock:
            for key in tuple(self._policy_owners):
                self._remove_policy_owner(key, owner)

    def cluster_pending(self) -> dict:
        with self._lock:
            policies = [policy for key in self._policy_owners if (policy := self._active_policy(key))]
        processed = 0
        for policy in policies:
            result = self.cluster_unknowns(policy, batch_size=128, require_active=True, skip_settled=True)
            processed += result["processed"]
        self.maintenance_error = None
        return {"profiles": len(policies), "processed": processed}

    def retention_preview(self, *, now: float | None = None) -> dict:
        """Preview the fixed policy without deleting data."""
        now = time.time() if now is None else now
        with self._lock:
            transient = self._connection.execute(
                "SELECT count(*),coalesce(sum(length(evidence)+coalesce(length(crop),0)),0) FROM observation WHERE reference=0 AND created_at<?",
                (now - 7 * 86400,),
            ).fetchone()
            references = self._connection.execute(
                "SELECT count(*),coalesce(sum(length(evidence)+coalesce(length(crop),0)),0) FROM observation WHERE reference=1 AND created_at<?",
                (now - 365 * 86400,),
            ).fetchone()
            history = self._connection.execute(
                "SELECT count(*) FROM feedback WHERE created_at<?", (now - 90 * 86400,)
            ).fetchone()[0]
            return {
                "enabled": bool(self._connection.execute("SELECT enabled FROM retention_policy").fetchone()[0]),
                "revision": self.revision,
                "batch_limit": 128,
                "proposed_days": {"transient": 7, "references": 365, "history": 90},
                "eligible_observations": transient[0],
                "eligible_references": references[0],
                "eligible_history": history,
                "eligible_occurrences": self._connection.execute(
                    "SELECT count(*) FROM occurrence_retention r WHERE received_at<? "
                    "AND NOT EXISTS(SELECT 1 FROM observation o WHERE o.occurrence_id=r.id)",
                    (now - 90 * 86400,),
                ).fetchone()[0],
                "encrypted_bytes": transient[1] + references[1],
                "maintenance_error": self.maintenance_error,
            }

    def configure_retention(
        self, *, enabled: bool, expected_revision: int,
        authorize_cameras: Callable[[set[str]], None] | None = None,
    ) -> dict:
        with self._transaction() as connection:
            if authorize_cameras is not None:
                authorize_cameras(self.camera_ids())
            if self.revision != expected_revision:
                raise IdentityConflict("gallery revision changed; review retention again")
            current = bool(connection.execute("SELECT enabled FROM retention_policy").fetchone()[0])
            if current != enabled:
                connection.execute("UPDATE retention_policy SET enabled=?", (int(enabled),))
                connection.execute("UPDATE gallery SET revision=revision+1")
            return self.retention_preview()

    def maintain(self) -> dict:
        # Expire first: clustering must not keep evidence past an enabled policy.
        retention = self.apply_retention()
        clustering = self.cluster_pending()
        return {"retention": retention, "clustering": clustering}

    def _advance_maintenance_revision(self, connection, *, references_removed: bool) -> None:
        previous = self.revision
        connection.execute('UPDATE gallery SET revision=revision+1')
        if not references_removed:
            # Maintenance must not invalidate recognition against unchanged references.
            for table in ('occurrence', 'observation_decision'):
                for row in connection.execute(f'SELECT id,decision FROM {table}').fetchall():
                    current = RecognitionDecision.model_validate(self._open(row['decision']))
                    if current.gallery_revision == previous:
                        connection.execute(f'UPDATE {table} SET decision=? WHERE id=?',
                            (self._seal(current.model_copy(update={'gallery_revision': previous + 1}).model_dump()), row['id']))

    def apply_retention(self, *, now: float | None = None) -> dict:
        """Bound each category to 128 records per maintenance cycle (once a minute)."""
        now = time.time() if now is None else now
        counts = {"observations": 0, "history": 0, "occurrences": 0}
        with self._transaction() as connection:
            if not connection.execute("SELECT enabled FROM retention_policy").fetchone()[0]:
                return {"enabled": False, **counts, "revision": self.revision}
            rows = connection.execute(
                "SELECT id,occurrence_id,reference FROM observation "
                "WHERE (reference=0 AND created_at<?) OR (reference=1 AND created_at<?) "
                "ORDER BY created_at,id LIMIT 128", (now - 7 * 86400, now - 365 * 86400),
            ).fetchall()
            for row in rows:
                connection.execute("INSERT OR IGNORE INTO erased_observation VALUES(?)", (row["id"],))
                connection.execute("DELETE FROM observation WHERE id=?", (row["id"],))
            counts["observations"] = len(rows)
            # Retain a minimal historical decision, but never point at a deleted photo.
            for occurrence_id in {row["occurrence_id"] for row in rows}:
                current = self._stored_decision(occurrence_id)
                if current and current.observation_id and not connection.execute(
                    "SELECT 1 FROM observation WHERE id=?", (current.observation_id,),
                ).fetchone():
                    updated = current.model_copy(update={
                        "observation_id": None, "candidate_ids": (),
                        "revision": current.revision + 1, "gallery_revision": self.revision + 1,
                        **({} if current.provenance == "human" else {
                            "identity_id": None, "status": "unobservable", "provenance": "none",
                            "reason": "evidence_expired",
                        }),
                    })
                    connection.execute("UPDATE occurrence SET decision=? WHERE id=?",
                                       (self._seal(updated.model_dump()), occurrence_id))
            counts["history"] = connection.execute(
                "DELETE FROM feedback WHERE id IN (SELECT id FROM feedback WHERE created_at<? "
                "ORDER BY created_at,id LIMIT 128)", (now - 90 * 86400,),
            ).rowcount
            occurrences = connection.execute(
                "SELECT id FROM occurrence_retention r WHERE received_at<? "
                "AND NOT EXISTS(SELECT 1 FROM observation o WHERE o.occurrence_id=r.id) "
                "ORDER BY received_at,id LIMIT 128", (now - 90 * 86400,),
            ).fetchall()
            for row in occurrences:
                # Keep lifecycle tombstones: old OPEN packets cannot recreate erased history.
                connection.execute("INSERT OR IGNORE INTO closed_occurrence VALUES(?,?)", (row["id"], now))
                connection.execute("DELETE FROM rejection WHERE occurrence_id=?", (row["id"],))
                connection.execute("DELETE FROM occurrence WHERE id=?", (row["id"],))
            counts["occurrences"] = len(occurrences)
            if any(counts.values()):
                self._advance_maintenance_revision(connection, references_removed=any(row['reference'] for row in rows))
            revision = self.revision
        if any(counts.values()):
            with self._lock:
                self._connection.execute("PRAGMA wal_checkpoint(TRUNCATE)")
        return {"enabled": True, **counts, "revision": revision}

    def _rank(self, connection, evidence: IdentityEvidence) -> tuple[list[tuple[str, float]], list[tuple[str, float]]]:
        rows = connection.execute(
            "SELECT o.id,o.identity_id,o.occurrence_id,d.identity_id IS NOT NULL AS dismissed,"
            "CASE WHEN r.observation_id IS NULL THEN o.evidence ELSE r.evidence END AS evidence,"
            "CASE WHEN r.observation_id IS NULL THEN o.quality ELSE r.quality END AS matching_quality "
            "FROM available_observation o JOIN identity i ON i.id=o.identity_id "
            "LEFT JOIN reference_representation r ON r.observation_id=o.id AND r.space=? AND r.active=1 AND o.space<>r.space "
            "LEFT JOIN rejection d ON d.occurrence_id=? AND d.identity_id=o.identity_id "
            "WHERE o.reference=1 AND o.confirmed=1 AND o.species=? AND (o.space=? OR (r.eligible=1 AND r.evidence IS NOT NULL)) "
            "AND i.merged_into IS NULL AND o.occurrence_id<>? "
            "ORDER BY matching_quality DESC,o.id",
            (
                evidence.embedding_space,
                evidence.occurrence_id,
                evidence.species,
                evidence.embedding_space,
                evidence.occurrence_id,
            ),
        ).fetchmany(4097)
        if len(rows) > 4096:
            raise IdentityCapacityError("reference gallery exceeds the configured search budget")
        scores: dict[str, float] = {}
        dismissed = {row["identity_id"] for row in rows if row["dismissed"]}
        events: dict[str, set[str]] = {}
        capture = _capture_keys(evidence.model_dump(exclude={"vector"}))
        for row in rows:
            identity_id = row["identity_id"]
            represented = events.setdefault(identity_id, set())
            if row["occurrence_id"] in represented or len(represented) >= 8:
                continue
            stored = self._open(row["evidence"])
            # Two tracks from one image cannot provide independent reference evidence for each other.
            if _same_capture(_capture_keys(stored), capture):
                continue
            represented.add(row["occurrence_id"])
            reference = IdentityEvidence.model_validate(stored)
            score = cosine(evidence.vector, reference.vector)
            scores[identity_id] = max(scores.get(identity_id, -1.0), score)
        # Stable sort retains the reference quality and observation order for equal scores.
        visual_ranking = sorted(scores.items(), key=lambda item: item[1], reverse=True)
        choices = [item for item in visual_ranking if item[0] not in dismissed] if dismissed else visual_ranking
        return visual_ranking, choices

    def _earlier_match_conflict(self, connection, current: RecognitionDecision, leaders: set[str]) -> str | None:
        # Only a retained match in this uninterrupted comparison context can veto a new name.
        row = connection.execute(
            "SELECT o.rowid,o.identity_id,d.decision FROM available_observation o "
            "LEFT JOIN observation_decision d ON d.id=o.id "
            "WHERE o.occurrence_id=? AND o.identity_id IS NOT NULL AND o.confirmed=0 AND o.eligible=1 "
            "ORDER BY o.rowid DESC LIMIT 1",
            (current.occurrence_id,),
        ).fetchone()
        if row is None or row["identity_id"] in leaders:
            return None
        if row["decision"] is None:
            return "confirmation_required"
        saved = RecognitionDecision.model_validate(self._open(row["decision"]))
        if (
            saved.identity_id != row["identity_id"] or saved.provenance != "automatic"
            or saved.gallery_revision != current.gallery_revision
            or saved.policy_fingerprint != current.policy_fingerprint
        ):
            return None
        # A temporary policy change starts a new history even when the original policy returns.
        # A long ambiguous history can still offer the current candidates for human review.
        intervening = connection.execute(
            "SELECT CASE WHEN observation_available(o.id,o.reference,o.created_at) THEN d.decision END AS decision "
            "FROM observation o LEFT JOIN observation_decision d ON d.id=o.id "
            "WHERE o.occurrence_id=? AND o.rowid>? ORDER BY o.rowid DESC LIMIT ?",
            (current.occurrence_id, row["rowid"], _MAX_CONFLICT_HISTORY + 1),
        )
        for index, item in enumerate(intervening):
            if index == _MAX_CONFLICT_HISTORY or item["decision"] is None:
                return "confirmation_required"
            decision = RecognitionDecision.model_validate(self._open(item["decision"]))
            if decision.gallery_revision != current.gallery_revision or decision.policy_fingerprint != current.policy_fingerprint:
                return None
        return "identity_conflict"

    def _retain_activity_reference(self, connection, reference, occurrence_id, observation_id):
        if reference is None:
            # The same capture can also belong to an authorized flow without an activity.
            connection.execute("INSERT OR IGNORE INTO activity_reference VALUES('independent',?,?,?)",
                (occurrence_id, observation_id, self._seal({})))
            return
        owner = reference["occurrence_id"]
        if owner == 'independent':
            raise ValueError('reserved activity owner')
        if connection.execute("SELECT count(*) FROM activity_reference WHERE owner_id=?", (owner,)).fetchone()[0] >= 512 and not connection.execute(
            "SELECT 1 FROM activity_reference WHERE owner_id=? AND observation_id=?", (owner, observation_id)).fetchone():
            raise IdentityCapacityError("activity reference capacity reached")
        connection.execute("INSERT INTO activity_reference VALUES(?,?,?,?) ON CONFLICT(owner_id,observation_id) DO UPDATE SET reference=excluded.reference",
                           (owner, occurrence_id, observation_id, self._seal(reference)))

    def _index_capture(self, db, evidence: IdentityEvidence, stored_id: str) -> None:
        legacy = evidence.observation_id(self.scope, legacy=True)
        frame = evidence.observation_id(self.scope)
        db.execute("INSERT INTO observation_capture VALUES(?,?,?)",
                   (stored_id, frame if frame != legacy else None, legacy))

    def _capture_id(self, db, evidence: IdentityEvidence) -> str:
        legacy = evidence.observation_id(self.scope, legacy=True)
        frame = evidence.observation_id(self.scope)
        column = "legacy_id" if frame == legacy else "frame_id"
        row = db.execute(
            f"SELECT c.stored_id FROM observation_capture c LEFT JOIN erased_observation e ON e.id=c.stored_id "
            f"WHERE c.{column}=? ORDER BY e.id IS NULL,c.stored_id LIMIT 1", (frame,)).fetchone()
        if row:
            return row[0]
        if frame != legacy:
            # Older erasures have no frame metadata. Do not recreate their original capture token.
            if db.execute("SELECT 1 FROM erased_observation WHERE id=? AND NOT EXISTS "
                          "(SELECT 1 FROM observation_capture WHERE stored_id=? AND frame_id IS NOT NULL)",
                          (legacy, legacy)).fetchone():
                return legacy
            if db.execute("UPDATE observation_capture SET frame_id=? WHERE stored_id=? AND frame_id IS NULL",
                          (frame, legacy)).rowcount:
                return legacy
        return frame

    def observe(
        self,
        evidence: IdentityEvidence,
        policy: RecognitionPolicy | None,
        *,
        crop: bytes | None = None,
        expected_gallery_revision: int | None = None,
        activity_reference: dict | None = None,
    ) -> RecognitionDecision:
        if policy is not None and (
            policy.species != evidence.species or policy.embedding_space != evidence.embedding_space
        ):
            raise ValueError("policy and evidence use incompatible species or embedding spaces")
        if crop is not None and len(crop) > 1024 * 1024:
            raise ValueError("retained crop exceeds one megabyte")
        if crop is not None:
            from PIL import Image, ImageOps

            try:
                with Image.open(BytesIO(crop)) as image:
                    if image.format != "JPEG" or not 1 <= min(image.size) or max(image.size) > 1024:
                        raise ValueError("crop must be a JPEG up to 1024 pixels per side")
                    # A remote JPEG may contain location, camera or author metadata.
                    # Rebuild from pixels rather than retaining EXIF, comments or profiles.
                    oriented = ImageOps.exif_transpose(image).convert("RGB")
                    sanitized = Image.frombytes("RGB", oriented.size, oriented.tobytes())
                    output = BytesIO()
                    sanitized.save(output, format="JPEG", quality=85)
                    crop = output.getvalue()
                    if len(crop) > 1024 * 1024:
                        raise ValueError("sanitized crop exceeds one megabyte")
            except Exception as exc:
                raise ValueError("invalid retained crop") from exc
        with self._transaction() as connection:
            observation_id = self._capture_id(connection, evidence)
            gallery_revision = self.revision
            if activity_reference is not None:
                if self.activity_authorized is None or not self.activity_authorized(activity_reference):
                    raise IdentityConflict("activity evidence is no longer authorized")
            if (
                expected_gallery_revision is not None
                and expected_gallery_revision != gallery_revision
            ):
                raise IdentityConflict("gallery changed while inference was running")
            previous = connection.execute(
                "SELECT * FROM occurrence WHERE id=?", (evidence.occurrence_id,)
            ).fetchone()
            if previous:
                self._check_occurrence_source(previous, evidence.species, evidence.camera_id)
            current = (
                self._read_occurrence_decision(previous["decision"]).for_policy(policy.fingerprint() if policy else "")
                if previous
                else None
            )
            if current and current.identity_id and current.provenance != "human":
                visible = self._available_decision(current)
                current = visible or current.model_copy(update={"status": "unobservable", "provenance": "none",
                    "identity_id": None, "candidate_ids": (), "observation_id": None, "reason": "evidence_unavailable"})
            if current and self._diagnostic_expired(current):
                return RecognitionDecision(status="unobservable", occurrence_id=evidence.occurrence_id,
                                           reason="evidence_expired", gallery_revision=gallery_revision)
            if connection.execute(
                "SELECT 1 FROM closed_occurrence WHERE id=?", (evidence.occurrence_id,)
            ).fetchone():
                return current or RecognitionDecision(
                    status="unobservable",
                    occurrence_id=evidence.occurrence_id,
                    reason="occurrence_closed",
                    gallery_revision=gallery_revision,
                )
            if connection.execute("SELECT 1 FROM erased_observation WHERE id=?", (observation_id,)).fetchone():
                return current or RecognitionDecision(
                    status="unobservable", occurrence_id=evidence.occurrence_id,
                    reason="evidence_expired", gallery_revision=gallery_revision,
                )
            if connection.execute(
                "SELECT 1 FROM observation WHERE id=?", (observation_id,)
            ).fetchone():
                if not connection.execute("SELECT 1 FROM available_observation WHERE id=?", (observation_id,)).fetchone():
                    return RecognitionDecision(status='unobservable', occurrence_id=evidence.occurrence_id,
                        reason='evidence_unavailable', gallery_revision=gallery_revision)
                if not connection.execute("SELECT 1 FROM activity_reference WHERE observation_id=?", (observation_id,)).fetchone():
                    self._retain_activity_reference(connection, None, evidence.occurrence_id, observation_id)
                self._retain_activity_reference(connection, activity_reference, evidence.occurrence_id, observation_id)
                return current
            if previous and (previous["closed"] or evidence.observed_at < previous["latest_at"]):
                return current
            if (
                connection.execute("SELECT count(*) FROM observation").fetchone()[0]
                >= self.max_observations
            ):
                raise IdentityCapacityError("observation retention budget reached")
            human_reviewed = current is not None and current.provenance == "human"
            visual_ranking, ranked = (
                self._rank(connection, evidence)
                if evidence.reference_eligible and policy is not None and not human_reviewed
                else ([], [])
            )
            top_score = ranked[0][1] if ranked else None
            leaders = {identity for identity, score in ranked if score == top_score}
            candidates = tuple(
                identity_id
                for identity_id, score in ranked[:3]
                if policy is not None and score >= policy.suggestion_similarity
            )
            status, identity_id, provenance, reason = "unknown", None, "none", "no_match"
            if evidence.status != "ready":
                status, reason = evidence.status, evidence.reason
            elif not evidence.reference_eligible:
                status, reason = "unobservable", "insufficient_quality"
            elif policy is None:
                status, reason = "unavailable", "calibration_required"
            elif candidates:
                status, reason = "suggested", "confirmation_required"
                # Dismissing an option does not add visual evidence for another identity.
                best_identity, best_score = visual_ranking[0]
                margin = best_score - (visual_ranking[1][1] if len(visual_ranking) > 1 else -1.0)
                if (
                    policy.automatic_enabled
                    and candidates[0] == best_identity
                    and (len(visual_ranking) == 1 or margin > 0)
                    and best_score >= policy.acceptance_similarity
                    and margin >= policy.competitor_margin
                ):
                    status, identity_id, provenance, reason = (
                        "recognized",
                        best_identity,
                        "automatic",
                        "matched_reference",
                    )
            if human_reviewed:
                current = current.for_new_frame()
                status, identity_id, provenance, reason = (
                    current.status,
                    current.identity_id,
                    "human",
                    current.reason,
                )
            elif policy is not None and current:
                strong_leader = bool(candidates and ranked[0][1] >= policy.acceptance_similarity)
                same_context = (
                    current.gallery_revision == gallery_revision and current.policy_fingerprint == policy.fingerprint()
                )
                conflict = None
                if same_context and strong_leader and current.reason != "identity_conflict":
                    if current.identity_id:
                        if current.identity_id not in leaders:
                            conflict = "identity_conflict"
                    else:
                        conflict = self._earlier_match_conflict(connection, current, leaders)
                if conflict == "identity_conflict":
                    status, identity_id, provenance, reason = "unobservable", None, "none", conflict
                elif conflict == "confirmation_required":
                    status, identity_id, provenance, reason = "suggested", None, "none", conflict
                elif (
                    same_context and current.identity_id and identity_id is None
                    and _allows_continuity(status, reason)
                    and evidence.observed_at - current.evidence_at <= policy.continuity_seconds
                ):
                    status, identity_id, provenance, reason = (
                        "recognized",
                        current.identity_id,
                        "continuity",
                        "same_occurrence",
                    )
            if current and current.reason == "identity_conflict" and current.provenance != "human":
                status, identity_id, provenance, reason = (
                    "unobservable",
                    None,
                    "none",
                    "identity_conflict",
                )
            evidence_at = evidence.observed_at
            if provenance == "continuity" and current:
                evidence_at = current.evidence_at
            decision = RecognitionDecision(
                evidence_at=evidence_at,
                status=status,
                occurrence_id=evidence.occurrence_id,
                observation_id=observation_id,
                identity_id=identity_id,
                candidate_ids=candidates,
                provenance=provenance,
                reason=reason,
                revision=(current.revision + 1 if current else 1),
                gallery_revision=gallery_revision,
                embedding_space=evidence.embedding_space,
                policy_fingerprint=policy.fingerprint() if policy is not None else "",
            )
            connection.execute(
                "INSERT INTO occurrence(id,species,camera_id,decision,latest_at) VALUES(?,?,?,?,?) "
                "ON CONFLICT(id) DO UPDATE SET decision=excluded.decision, latest_at=excluded.latest_at",
                (
                    evidence.occurrence_id,
                    evidence.species,
                    evidence.camera_id,
                    self._seal(decision.model_dump()),
                    evidence.observed_at,
                ),
            )
            connection.execute(
                "INSERT INTO observation(id,occurrence_id,species,space,quality,eligible,evidence,crop,identity_id,created_at) "
                "VALUES(?,?,?,?,?,?,?,?,?,?)",
                (
                    observation_id,
                    evidence.occurrence_id,
                    evidence.species,
                    evidence.embedding_space,
                    evidence.quality,
                    int(evidence.reference_eligible),
                    self._seal(evidence.model_dump()),
                    self._cipher.encrypt(crop) if crop else None,
                    identity_id,
                    time.time(),
                ),
            )
            self._index_capture(connection, evidence, observation_id)
            connection.execute('INSERT INTO observation_decision(id,decision) VALUES(?,?)',
                (observation_id, self._seal(decision.model_dump())))
            self._retain_activity_reference(connection, activity_reference, evidence.occurrence_id, observation_id)
            return decision

    @staticmethod
    def _check_occurrence_source(row, species: str | None, camera_id: str | None) -> None:
        if (species is not None or camera_id is not None) and (
            row["species"] != species or row["camera_id"] != camera_id
        ):
            raise IdentityConflict("occurrence provenance changed")

    def no_evidence(
        self,
        occurrence_id: str,
        *,
        observed_at: float,
        status: str,
        reason: str,
        continuity_seconds: float = 10,
        sampling_interval_seconds: float = 0,
        species: str | None = None,
        camera_id: str | None = None,
        expected_policy_fingerprint: str | None = None,
    ) -> RecognitionDecision | None:
        with self._transaction() as connection:
            if not math.isfinite(observed_at) or len(reason) > 128:
                raise ValueError("invalid occurrence diagnostic")
            row = connection.execute(
                "SELECT species,camera_id,closed,latest_at FROM occurrence WHERE id=?", (occurrence_id,)
            ).fetchone()
            if row is None:
                if species not in {"person", "cat", "dog"} or not camera_id or status not in {"unavailable", "unobservable"}:
                    return None
                if not isinstance(camera_id, str) or len(camera_id) > 512 or not 0 < len(occurrence_id) <= 512 or not reason:
                    raise ValueError("invalid occurrence diagnostic")
                if connection.execute("SELECT 1 FROM closed_occurrence WHERE id=?", (occurrence_id,)).fetchone():
                    return None
                count = connection.execute(
                    "SELECT count(*) FROM occurrence c WHERE NOT EXISTS "
                    "(SELECT 1 FROM observation o WHERE o.occurrence_id=c.id)"
                ).fetchone()[0]
                if count >= self.max_observations:
                    raise IdentityCapacityError("occurrence diagnostic budget reached")
                diagnostic = RecognitionDecision(
                    status=status, occurrence_id=occurrence_id, reason=reason, gallery_revision=self.revision,
                )
                connection.execute(
                    "INSERT INTO occurrence(id,species,camera_id,decision,latest_at) VALUES(?,?,?,?,?)",
                    (occurrence_id, species, camera_id, self._seal(diagnostic.model_dump()), observed_at),
                )
                return diagnostic
            self._check_occurrence_source(row, species, camera_id)
            current = self.decision(occurrence_id)
            if current is None:
                return None
            if current.provenance == "human":
                if row["closed"] or observed_at < row["latest_at"]:
                    return current
                projected = current.for_new_frame() if observed_at > row["latest_at"] else current
                if projected is not current:
                    current = projected.model_copy(update={"revision": current.revision + 1, "gallery_revision": self.revision})
                    connection.execute(
                        "UPDATE occurrence SET decision=?,latest_at=? WHERE id=?",
                        (self._seal(current.model_dump()), observed_at, occurrence_id),
                    )
                elif current.reason == "partially_reviewed" and observed_at > row["latest_at"]:
                    connection.execute("UPDATE occurrence SET latest_at=? WHERE id=?", (observed_at, occurrence_id))
                if current.reason == "partially_reviewed" and status in {"unavailable", "unobservable"}:
                    return current.model_copy(update={"status": status, "reason": reason})
                return current
            if expected_policy_fingerprint is not None:
                projected = current.for_policy(expected_policy_fingerprint)
                if projected is not current:
                    return projected
            if row["closed"] or observed_at < row["latest_at"]:
                return current
            if not current.embedding_space and current.observation_id is None:
                # With no comparison yet, a skipped frame cannot replace the last diagnostic.
                if status == "pending" or (current.status == status and current.reason == reason):
                    if observed_at > row["latest_at"]:
                        connection.execute("UPDATE occurrence SET latest_at=? WHERE id=?", (observed_at, occurrence_id))
                    return current
            policy_current = (
                expected_policy_fingerprint is None
                or current.policy_fingerprint == expected_policy_fingerprint
            )
            age = observed_at - current.evidence_at
            recent_no_match = (
                current.status == "unknown" and current.reason == "no_match"
                and not current.candidate_ids
                and type(sampling_interval_seconds) in (int, float)
                and 0 <= age <= sampling_interval_seconds <= MAX_SAMPLING_INTERVAL_SECONDS
            )
            if (
                policy_current
                and status == "pending"
                and reason == "sampling"
                and current.identity_id is None
                and current.gallery_revision == self.revision
                and (
                    current.status == "unavailable"
                    or recent_no_match
                    or 0 <= age <= continuity_seconds
                )
            ):
                # A skipped frame neither diagnoses recovery nor supplies a new comparison.
                connection.execute(
                    "UPDATE occurrence SET latest_at=? WHERE id=?", (observed_at, occurrence_id)
                )
                return current
            accepted = (
                current.identity_id is not None
                and policy_current
                and _allows_continuity(status, reason)
                and current.gallery_revision == self.revision
                and 0 <= age <= continuity_seconds
            )
            updated = current.model_copy(
                update={
                    "status": "recognized"
                    if accepted
                    else ("unavailable" if status == "unavailable" else "unobservable"),
                    "identity_id": current.identity_id if accepted else None,
                    "candidate_ids": (),
                    "provenance": "continuity" if accepted else "none",
                    "reason": "same_occurrence"
                    if accepted
                    else ("identity_conflict" if current.reason == "identity_conflict" else reason),
                    "revision": current.revision + 1,
                }
            )
            connection.execute(
                "UPDATE occurrence SET decision=?,latest_at=? WHERE id=?",
                (self._seal(updated.model_dump()), observed_at, occurrence_id),
            )
            return updated

    def revoke_activity(self, owner_id: str) -> dict:
        removed = 0
        erased_observations, erased_occurrences = set(), set()
        with self._transaction() as connection:
            references = connection.execute("SELECT occurrence_id,observation_id FROM activity_reference WHERE owner_id=?", (owner_id,)).fetchall()
            targets = {row["occurrence_id"] for row in references}
            connection.execute("DELETE FROM activity_reference WHERE owner_id=?", (owner_id,))
            for target in targets:
                owned = [row["observation_id"] for row in references if row["occurrence_id"] == target]
                placeholders = ",".join("?" for _ in owned)
                rows = connection.execute("SELECT id FROM observation o WHERE reference=0 AND id IN (" + placeholders + ") "
                    "AND NOT EXISTS(SELECT 1 FROM activity_reference r WHERE r.observation_id=o.id)", owned).fetchall()
                erased = {row["id"] for row in rows}
                for identifier in erased:
                    connection.execute("INSERT OR IGNORE INTO erased_observation VALUES(?)", (identifier,))
                    connection.execute("DELETE FROM observation WHERE id=?", (identifier,))
                removed += len(erased)
                erased_observations.update(erased)
                retained = connection.execute("SELECT 1 FROM observation WHERE occurrence_id=?", (target,)).fetchone()
                current = self._stored_decision(target)
                if retained and current and current.observation_id in erased:
                    updated = current.model_copy(update={"observation_id": None, "candidate_ids": (),
                        "identity_id": None, "status": "unobservable", "provenance": "none",
                        "reason": "evidence_erased", "revision": current.revision + 1, "gallery_revision": self.revision + 1})
                    connection.execute("UPDATE occurrence SET decision=? WHERE id=?", (self._seal(updated.model_dump()), target))
                if not retained:
                    erased_occurrences.add(target)
                    connection.execute("INSERT OR IGNORE INTO closed_occurrence VALUES(?,?)", (target, time.time()))
                    connection.execute("DELETE FROM rejection WHERE occurrence_id=?", (target,))
                    connection.execute("DELETE FROM occurrence WHERE id=?", (target,))
            if erased_observations or erased_occurrences:
                for row in connection.execute("SELECT id,changes FROM feedback").fetchall():
                    changes = self._open(row["changes"])
                    affected = any(value and value.get("id") in erased_observations for pair in changes.get("observation", []) for value in pair)
                    affected |= any(value and value.get("id") in erased_occurrences for pair in changes.get("occurrence", []) for value in pair)
                    if affected:
                        connection.execute("DELETE FROM feedback WHERE id=?", (row["id"],))
            if targets:
                self._advance_maintenance_revision(connection, references_removed=False)
        if targets:
            with self._lock:
                self._connection.execute("PRAGMA wal_checkpoint(TRUNCATE)")
        return {"observations_removed": removed, "references_removed": len(references)}

    def reconcile_activity_references(self) -> None:
        with self._lock:
            rows = self._connection.execute("SELECT DISTINCT owner_id FROM activity_reference WHERE owner_id<> 'independent' AND owner_id>? ORDER BY owner_id LIMIT 128", (self._activity_cursor,)).fetchall()
            if not rows:
                self._activity_cursor = ""
                rows = self._connection.execute("SELECT DISTINCT owner_id FROM activity_reference WHERE owner_id<> 'independent' ORDER BY owner_id LIMIT 128").fetchall()
            for row in rows:
                self._activity_cursor = row[0]
                references = self._connection.execute("SELECT reference FROM activity_reference WHERE owner_id=?", (row[0],)).fetchall()
                if self.activity_authorized is None or not all(self.activity_authorized(self._open(reference[0])) for reference in references):
                    self.revoke_activity(row[0])

    def close_occurrence(
        self, occurrence_id: str, *, species: str | None = None, camera_id: str | None = None,
    ) -> RecognitionDecision | None:
        with self._transaction() as connection:
            row = connection.execute("SELECT species,camera_id FROM occurrence WHERE id=?", (occurrence_id,)).fetchone()
            if row:
                self._check_occurrence_source(row, species, camera_id)
            connection.execute(
                "INSERT OR IGNORE INTO closed_occurrence VALUES(?,?)", (occurrence_id, time.time())
            )
            connection.execute("UPDATE occurrence SET closed=1 WHERE id=? AND closed=0", (occurrence_id,))
            return self.decision(occurrence_id) if row else None

    def _curation_state(self, connection, *, renamed_id: str | None = None) -> dict:
        if renamed_id is not None:
            row = self._identity(connection, renamed_id)
            return {"identity": [{**dict(row), "name": base64.b64encode(row["name"]).decode()}],
                    "observation": [], "occurrence": [], "rejection": []}
        # Histórico não duplica imagens ou vetores. Exclusão pode eliminá-los definitivamente.
        return {
            "identity": [
                {**dict(row), "name": base64.b64encode(row["name"]).decode()}
                for row in connection.execute("SELECT * FROM identity")
            ],
            "observation": [
                dict(row)
                for row in connection.execute(
                    "SELECT id,identity_id,confirmed,reference,cluster_id FROM observation"
                )
            ],
            "occurrence": [
                {"id": row["id"], "decision": base64.b64encode(row["decision"]).decode()}
                for row in connection.execute("SELECT id,decision FROM occurrence")
            ],
            "rejection": [dict(row) for row in connection.execute("SELECT * FROM rejection")],
        }

    def _refresh_decisions(self, connection, occurrence_ids: set[str], revision: int, *, photos_only: bool) -> None:
        for occurrence_id in occurrence_ids:
            row = connection.execute(
                "SELECT decision,closed FROM occurrence WHERE id=?", (occurrence_id,)
            ).fetchone()
            if not row:
                continue
            current = RecognitionDecision.model_validate(self._open(row[0]))
            identities = {
                item[0]
                for item in connection.execute(
                    "SELECT identity_id FROM available_observation WHERE occurrence_id=? AND confirmed=1 AND identity_id IS NOT NULL",
                    (occurrence_id,),
                )
            }
            identity_id = next(iter(identities)) if len(identities) == 1 else None
            reason = "confirmed" if identity_id else "human_unassigned"
            if photos_only or current.reason in {"confirmed_photos", "partially_reviewed", "multiple_identities"}:
                # A name for selected photos can describe the visit only after unanimous review.
                unresolved = connection.execute(
                    "SELECT 1 FROM observation WHERE occurrence_id=? AND (confirmed=0 OR identity_id IS NULL "
                    "OR id NOT IN (SELECT id FROM available_observation WHERE occurrence_id=?)) LIMIT 1",
                    (occurrence_id, occurrence_id),
                ).fetchone()
                if unresolved:
                    identity_id, reason = None, "partially_reviewed" if identities else "human_unassigned"
                    connection.execute(
                        "UPDATE observation SET identity_id=NULL WHERE occurrence_id=? AND confirmed=0 "
                        "AND identity_id IS NOT NULL AND id IN (SELECT id FROM available_observation WHERE occurrence_id=?)",
                        (occurrence_id, occurrence_id),
                    )
                elif len(identities) > 1:
                    reason = "multiple_identities"
                elif identity_id and not row["closed"]:
                    reason = "confirmed_photos"
            updated = current.model_copy(
                update={
                    "identity_id": identity_id,
                    "status": "recognized" if identity_id else "unknown",
                    "candidate_ids": (),
                    "provenance": "human",
                    "reason": reason,
                    "revision": current.revision + 1,
                    "gallery_revision": revision,
                }
            )
            connection.execute(
                "UPDATE occurrence SET decision=? WHERE id=?",
                (self._seal(updated.model_dump()), occurrence_id),
            )

    def curate(
        self,
        *,
        action: str,
        values: dict,
        actor: str,
        request_key: str,
        expected_revision: int,
        authorize_cameras: Callable[[set[str]], None] | None = None,
    ) -> dict:
        if not actor or not request_key or len(request_key) > 200:
            raise ValueError("actor and bounded idempotency key are required")
        request_hash = hashlib.sha256(_json([action, values, actor])).hexdigest()
        with self._transaction() as connection:
            for identifier in values.get("observation_ids", []):
                if not connection.execute("SELECT 1 FROM available_observation WHERE id=?", (identifier,)).fetchone():
                    raise IdentityConflict("observation is no longer available")
            if authorize_cameras is not None:
                authorize_cameras(self.curation_camera_ids(values))
            replay = connection.execute(
                "SELECT * FROM feedback WHERE request_key=?", (request_key,)
            ).fetchone()
            if replay:
                if replay["request_hash"] != request_hash:
                    raise IdentityConflict("idempotency key reused for another operation")
                result = self._open(replay["result"])
                if authorize_cameras is not None and result.get("identity_id"):
                    authorize_cameras(self.camera_ids(identity_id=result["identity_id"]))
                return result
            if self.revision != expected_revision:
                raise IdentityConflict("gallery revision changed; reload before editing")
            renamed_id = values["identity_id"] if action == "rename" else None
            before = self._curation_state(connection, renamed_id=renamed_id)
            revision = expected_revision + 1
            result = self._apply_curation(connection, action, values, revision)
            after = self._curation_state(connection, renamed_id=renamed_id)
            # Somente linhas afetadas são restauradas; novas ocorrências nunca são apagadas.
            changes = {}
            for table in before:

                def key(row):
                    return row.get("id", (row.get("occurrence_id"), row.get("identity_id")))

                old = {str(key(row)): row for row in before[table]}
                new = {str(key(row)): row for row in after[table]}
                changed = sorted(k for k in old.keys() | new.keys() if old.get(k) != new.get(k))
                changes[table] = [(old.get(k), new.get(k)) for k in changed]
            operation_id = uuid.uuid4().hex
            result = {**result, "operation_id": operation_id, "revision": revision}
            connection.execute("UPDATE gallery SET revision=?", (revision,))
            connection.execute(
                "INSERT INTO feedback VALUES(?,?,?,?,?,?,?,?,?,0)",
                (
                    operation_id,
                    request_key,
                    request_hash,
                    actor,
                    action,
                    revision,
                    time.time(),
                    self._seal(changes),
                    self._seal(result),
                ),
            )
            return result

    def _apply_curation(self, connection, action: str, values: dict, revision: int,
                        *, preserve_existing_references: bool = False) -> dict:
        if action == "identify":
            identity_id = values.get("identity_id")
            if not identity_id:
                identity_id = self._apply_curation(connection, "create", values, revision)[
                    "identity_id"
                ]
            assigned = self._apply_curation(
                connection,
                "assign",
                {**values, "identity_id": identity_id},
                revision,
                preserve_existing_references=True,
            )
            return {**assigned, "identity_id": identity_id}
        if action in {"create", "rename"}:
            name = str(values.get("name", "")).strip()
            if not 1 <= len(name) <= 120:
                raise ValueError("name must contain 1 to 120 characters")
            if action == "create":
                species = values.get("species")
                if species not in {"person", "cat", "dog"}:
                    raise ValueError("unsupported species")
                if connection.execute("SELECT count(*) FROM identity").fetchone()[0] >= 2000:
                    raise IdentityCapacityError("identity budget reached")
                identity_id = uuid.uuid4().hex
                connection.execute(
                    "INSERT INTO identity(id,species,name) VALUES(?,?,?)",
                    (identity_id, species, self._seal(name)),
                )
            else:
                identity_id = values["identity_id"]
                self._identity(connection, identity_id)
                connection.execute(
                    "UPDATE identity SET name=?,revision=revision+1 WHERE id=?",
                    (self._seal(name), identity_id),
                )
            return {"identity_id": identity_id}
        if action in {"assign", "unassign", "reference", "reject"}:
            observation_ids = list(dict.fromkeys(values.get("observation_ids", [])))
            if not 1 <= len(observation_ids) <= 500:
                raise ValueError("select 1 to 500 observations")
            observations = []
            for observation_id in observation_ids:
                row = connection.execute(
                    "SELECT * FROM observation WHERE id=?", (observation_id,)
                ).fetchone()
                if row is None:
                    raise IdentityConflict("observation no longer exists")
                observations.append(row)
            identity = (
                self._identity(connection, values["identity_id"])
                if action in {"assign", "reject"}
                else None
            )
            reference_ids = set(values.get("reference_observation_ids", []))
            if "reference_observation_ids" in values:
                if values.get("use_as_reference") or not reference_ids.issubset(
                    row["id"] for row in observations if row["eligible"] and row["crop"] is not None
                ):
                    raise ValueError("select eligible references from the reviewed photos")
            if values.get("require_current_suggestion"):
                for occurrence_id in {row["occurrence_id"] for row in observations}:
                    current = self.decision(occurrence_id)
                    if current is None or identity["id"] not in current.candidate_ids:
                        raise IdentityConflict("suggestion changed; reload before reviewing")
            affected = {row["occurrence_id"] for row in observations}
            before_rejection = {
                key: self._stored_decision(key) for key in affected
            } if action == "reject" else {}
            for row in observations:
                if identity and identity["species"] != row["species"]:
                    raise ValueError("identity species does not match observation")
                if action == "assign":
                    keep_reference = preserve_existing_references and row["reference"] and row["identity_id"] == identity["id"]
                    use_reference = row["eligible"] and (keep_reference or row["id"] in reference_ids or values.get("use_as_reference", False))
                    connection.execute(
                        "UPDATE observation SET identity_id=?,confirmed=1,reference=?,cluster_id=NULL WHERE id=?",
                        (
                            identity["id"],
                            int(bool(use_reference)),
                            row["id"],
                        ),
                    )
                    connection.execute(
                        "DELETE FROM rejection WHERE occurrence_id=? AND identity_id=?",
                        (row["occurrence_id"], identity["id"]),
                    )
                elif action == "unassign":
                    connection.execute(
                        "UPDATE observation SET identity_id=NULL,confirmed=1,reference=0,cluster_id=NULL WHERE id=?",
                        (row["id"],),
                    )
                elif action == "reference":
                    if not row["confirmed"] or not row["identity_id"] or not row["eligible"]:
                        raise IdentityConflict(
                            "only eligible confirmed observations can become references"
                        )
                    if values.get("enabled") and not row["reference"] and row["crop"] is None:
                        raise IdentityConflict("a new photo reference requires a retained image")
                    connection.execute(
                        "UPDATE observation SET reference=? WHERE id=?",
                        (int(bool(values.get("enabled", False))), row["id"]),
                    )
                else:
                    connection.execute(
                        "INSERT OR IGNORE INTO rejection VALUES(?,?)",
                        (row["occurrence_id"], identity["id"]),
                    )
                    connection.execute(
                        "UPDATE observation SET identity_id=NULL,confirmed=1,reference=0 WHERE occurrence_id=? AND identity_id=?",
                        (row["occurrence_id"], identity["id"]),
                    )
            if action == "reject":
                for occurrence_id, current in before_rejection.items():
                    rejected = identity["id"]
                    if not current or (current.identity_id != rejected and rejected not in current.candidate_ids):
                        continue
                    remaining = tuple(item for item in current.candidate_ids if item != rejected)
                    updates = {"candidate_ids": remaining, "revision": current.revision + 1}
                    # Removing an alternative cannot renew an expired automatic decision.
                    if current.gallery_revision == self.revision:
                        updates["gallery_revision"] = revision
                    if current.identity_id == rejected or current.status == "suggested":
                        updates.update(
                            status="suggested" if remaining else "unknown",
                            identity_id=None,
                            provenance="none",
                            reason="confirmation_required" if remaining else "candidate_rejected",
                        )
                    updated = current.model_copy(update=updates)
                    connection.execute(
                        "UPDATE occurrence SET decision=? WHERE id=?",
                        (self._seal(updated.model_dump()), occurrence_id),
                    )
            elif action != "reference":
                self._refresh_decisions(connection, affected, revision, photos_only=action == "unassign" or values.get("photos_only", False))
            return {"observation_ids": observation_ids}
        if action == "merge":
            source = self._identity(connection, values["source_id"])
            target = self._identity(connection, values["target_id"])
            if source["id"] == target["id"] or source["species"] != target["species"]:
                raise ValueError("merge requires two different identities of the same species")
            affected = {
                row[0]
                for row in connection.execute(
                    "SELECT occurrence_id FROM observation WHERE identity_id IN (?,?)",
                    (source["id"], target["id"]),
                )
            }
            effective_scope = self.camera_ids(identity_id=source["id"]) | self.camera_ids(
                identity_id=target["id"]
            )
            connection.executemany(
                "INSERT OR IGNORE INTO identity_camera VALUES(?,?)",
                [(target["id"], camera) for camera in sorted(effective_scope)],
            )
            connection.execute(
                "UPDATE observation SET identity_id=? WHERE identity_id=?",
                (target["id"], source["id"]),
            )
            connection.execute(
                "UPDATE identity SET merged_into=?,revision=revision+1 WHERE id=?",
                (target["id"], source["id"]),
            )
            connection.execute(
                "INSERT OR IGNORE INTO rejection SELECT occurrence_id,? FROM rejection WHERE identity_id=?",
                (target["id"], source["id"]),
            )
            connection.execute(
                "UPDATE observation SET identity_id=NULL WHERE identity_id=? AND confirmed=0 "
                "AND occurrence_id IN (SELECT occurrence_id FROM rejection WHERE identity_id=?)",
                (target["id"], target["id"]),
            )
            for occurrence_id in affected:
                current = self._stored_decision(occurrence_id)
                if current is None:
                    continue
                if current.reason == "multiple_identities":
                    self._refresh_decisions(connection, {occurrence_id}, revision, photos_only=True)
                    continue
                updated = current.model_copy(
                    update={
                        "identity_id": target["id"]
                        if current.identity_id == source["id"]
                        else current.identity_id,
                        "candidate_ids": tuple(
                            dict.fromkeys(
                                target["id"] if item == source["id"] else item
                                for item in current.candidate_ids
                            )
                        ),
                        "revision": current.revision + 1,
                        # Merging profiles does not re-evaluate a stale prediction.
                        "gallery_revision": current.gallery_revision
                        if current.provenance != "human" and current.gallery_revision != revision - 1
                        else revision,
                    }
                )
                connection.execute(
                    "UPDATE occurrence SET decision=? WHERE id=?",
                    (self._seal(updated.model_dump()), occurrence_id),
                )
            return {"identity_id": target["id"], "affected_occurrences": len(affected)}
        raise ValueError("unsupported curation action")

    def undo(
        self,
        operation_id: str,
        *,
        expected_revision: int,
        authorize_cameras: Callable[[set[str]], None] | None = None,
    ) -> dict:
        with self._transaction() as connection:
            if authorize_cameras is not None:
                authorize_cameras(self.camera_ids())
            row = connection.execute(
                "SELECT * FROM feedback WHERE id=?", (operation_id,)
            ).fetchone()
            if row is None or row["undone"]:
                raise IdentityConflict("operation does not exist or is already undone")
            latest_edit = connection.execute(
                "SELECT id FROM feedback WHERE undone=0 ORDER BY revision DESC LIMIT 1"
            ).fetchone()
            if (
                self.revision != expected_revision
                or latest_edit is None
                or latest_edit[0] != operation_id
            ):
                raise IdentityConflict("later edits prevent this undo; review the newer changes")
            undo_rejection = row["action"] == "reject"
            changes = self._open(row["changes"])
            for pair in changes.get("observation", []):
                for value in pair:
                    if value and not connection.execute("SELECT 1 FROM available_observation WHERE id=?", (value["id"],)).fetchone():
                        raise IdentityConflict("observation is no longer available")
            renamed_id = changes["identity"][0][1]["id"] if row["action"] == "rename" else None
            state = self._curation_state(connection, renamed_id=renamed_id)
            # Toda divergência aborta antes de qualquer restauração.
            for table, pairs in changes.items():
                for old, new in pairs:
                    if new is not None and new not in state[table]:
                        if table == "occurrence":
                            actual = next(
                                (row for row in state[table] if row["id"] == new["id"]), None
                            )
                            controlled = ("identity_id", "status", "provenance", "reason")
                            if undo_rejection:
                                controlled += ("candidate_ids", "observation_id", "evidence_at", "policy_fingerprint", "embedding_space")
                            expected = self._open(base64.b64decode(new["decision"]))
                            latest = (
                                self._open(base64.b64decode(actual["decision"])) if actual else {}
                            )
                            # A later frame ends unanimity for a photo-scoped review.
                            if (expected["reason"] == "confirmed_photos" and latest.get("reason") == "partially_reviewed"
                                    and latest.get("provenance") == "human" and latest.get("identity_id") is None):
                                continue
                            if all(latest.get(key) == expected.get(key) for key in controlled):
                                continue
                        raise IdentityConflict("affected state changed since this operation")
            for table in ("observation", "occurrence", "rejection", "identity"):
                for old, new in changes[table]:
                    if table == "identity":
                        if old is None:
                            if connection.execute(
                                "SELECT 1 FROM observation WHERE identity_id=? AND (confirmed=1 OR reference=1) LIMIT 1",
                                (new["id"],),
                            ).fetchone():
                                raise IdentityConflict("reviewed observations now depend on this identity")
                            # A later prediction is not a human edit. Retain its photo for fresh review.
                            connection.execute("UPDATE observation SET identity_id=NULL WHERE identity_id=?", (new["id"],))
                            connection.execute("DELETE FROM identity WHERE id=?", (new["id"],))
                        else:
                            connection.execute(
                                "UPDATE identity SET name=?,merged_into=?,revision=? WHERE id=?",
                                (
                                    base64.b64decode(old["name"]),
                                    old["merged_into"],
                                    old["revision"],
                                    old["id"],
                                ),
                            )
                    elif table == "observation" and old:
                        connection.execute(
                            "UPDATE observation SET identity_id=?,confirmed=?,reference=?,cluster_id=? WHERE id=?",
                            (
                                old["identity_id"],
                                old["confirmed"],
                                old["reference"],
                                old["cluster_id"],
                                old["id"],
                            ),
                        )
                    elif table == "occurrence" and old:
                        restored = RecognitionDecision.model_validate(
                            self._open(base64.b64decode(old["decision"]))
                        )
                        latest = self._stored_decision(old["id"])
                        # Captures added since this edit have its gallery revision or a later one.
                        # SQLite rowids can be reused after retention removes a different capture.
                        later_photos = []
                        if not undo_rejection and latest.observation_id != restored.observation_id:
                            captures = connection.execute(
                                "SELECT o.id,d.decision FROM observation o JOIN observation_decision d ON d.id=o.id "
                                "WHERE o.occurrence_id=? AND o.confirmed=0", (old["id"],),
                            )
                            for capture in captures:
                                if self._open(capture["decision"]).get("gallery_revision", 0) >= row["revision"]:
                                    later_photos.append(capture["id"])
                        if later_photos or latest.reason == "partially_reviewed":
                            restored = restored.for_new_frame()
                        restored_revision = expected_revision + 1
                        if (undo_rejection or (row["action"] == "merge" and restored.provenance != "human")) and (
                            restored.gallery_revision != row["revision"] - 1
                        ):
                            restored_revision = restored.gallery_revision
                        restored = restored.model_copy(
                            update={
                                "revision": latest.revision + 1,
                                "gallery_revision": restored_revision,
                                "observation_id": latest.observation_id,
                            }
                        )
                        connection.execute(
                            "UPDATE occurrence SET decision=? WHERE id=?",
                            (self._seal(restored.model_dump()), old["id"]),
                        )
                        # Reject restores precisely the observation rows captured in feedback.
                        if undo_rejection:
                            continue
                        # New frames are retained but their unconfirmed attribution follows the restored decision.
                        connection.executemany(
                            "UPDATE observation SET identity_id=? WHERE id=?",
                            [(restored.identity_id, photo_id) for photo_id in later_photos],
                        )
                    elif table == "rejection":
                        if old is None:
                            connection.execute(
                                "DELETE FROM rejection WHERE occurrence_id=? AND identity_id=?",
                                (new["occurrence_id"], new["identity_id"]),
                            )
                        else:
                            connection.execute(
                                "INSERT OR IGNORE INTO rejection VALUES(?,?)",
                                (old["occurrence_id"], old["identity_id"]),
                            )
            connection.execute("UPDATE feedback SET undone=1 WHERE id=?", (operation_id,))
            connection.execute("UPDATE gallery SET revision=revision+1")
            return {"revision": expected_revision + 1, "operation_id": operation_id}

    def delete_identity(
        self,
        identity_id: str,
        *,
        expected_revision: int,
        authorize_cameras: Callable[[set[str]], None] | None = None,
    ) -> dict:
        with self._transaction() as connection:
            if authorize_cameras is not None:
                authorize_cameras(self.camera_ids(identity_id=identity_id))
            self._identity(connection, identity_id)
            if self.revision != expected_revision:
                raise IdentityConflict("gallery revision changed; reload before deleting")
            ids = {identity_id}
            while True:
                children = {
                    row["id"]
                    for row in connection.execute("SELECT id,merged_into FROM identity")
                    if row["merged_into"] in ids
                }
                if children <= ids:
                    break
                ids |= children
            if authorize_cameras is not None:
                combined_scope = set().union(*(self.camera_ids(identity_id=value) for value in ids))
                authorize_cameras(combined_scope)
            affected = set()
            for value in ids:
                affected.update(
                    row[0]
                    for row in connection.execute(
                        "SELECT occurrence_id FROM observation WHERE identity_id=?", (value,)
                    )
                )
                connection.execute(
                    "INSERT OR IGNORE INTO erased_observation SELECT id FROM observation WHERE identity_id=?", (value,),
                )
                connection.execute("DELETE FROM observation WHERE identity_id=?", (value,))
                connection.execute("DELETE FROM rejection WHERE identity_id=?", (value,))
            connection.execute(
                "UPDATE identity SET merged_into=NULL WHERE merged_into IS NOT NULL AND id IN (%s)"
                % ",".join("?" for _ in ids),
                tuple(ids),
            )
            for value in ids:
                connection.execute("DELETE FROM identity WHERE id=?", (value,))
            # Não deixar nome ou associação apagada recuperável pelo histórico de desfazer.
            for operation in connection.execute(
                "SELECT id,changes,result FROM feedback"
            ).fetchall():
                history = json.dumps(
                    [self._open(operation["changes"]), self._open(operation["result"])]
                )
                if any(value in history for value in ids):
                    connection.execute("DELETE FROM feedback WHERE id=?", (operation["id"],))
            for row in connection.execute("SELECT id,decision FROM occurrence").fetchall():
                current = RecognitionDecision.model_validate(self._open(row["decision"]))
                if row["id"] in affected and current.reason in {"multiple_identities", "partially_reviewed"}:
                    # Keep surviving photos accessible when the latest capture belonged to the deleted profile.
                    remaining = connection.execute(
                        "SELECT id FROM available_observation WHERE occurrence_id=? ORDER BY rowid DESC LIMIT 1",
                        (row["id"],),
                    ).fetchone()
                    reason = "identity_deleted"
                    if remaining:
                        distinct, pending = connection.execute(
                            "SELECT COUNT(DISTINCT identity_id), "
                            "COUNT(*) FILTER (WHERE confirmed=0 OR identity_id IS NULL) "
                            "FROM available_observation WHERE occurrence_id=?", (row["id"],),
                        ).fetchone()
                        reason = "multiple_identities" if distinct > 1 and not pending else "partially_reviewed"
                    updated = current.model_copy(update={
                        "observation_id": remaining["id"] if remaining else None,
                        "reason": reason,
                        "revision": current.revision + 1, "gallery_revision": expected_revision + 1,
                    })
                    connection.execute("UPDATE occurrence SET decision=? WHERE id=?", (self._seal(updated.model_dump()), row["id"]))
                    continue
                if current.identity_id not in ids and ids.intersection(current.candidate_ids):
                    updated = self._read_occurrence_decision(row["decision"])
                    connection.execute(
                        "UPDATE occurrence SET decision=? WHERE id=?",
                        (self._seal(updated.model_dump()), row["id"]),
                    )
                elif current.identity_id in ids:
                    updated = current.model_copy(
                        update={
                            "identity_id": None,
                            "candidate_ids": (),
                            "status": "unknown",
                            "provenance": "none",
                            "reason": "identity_deleted",
                            "observation_id": None,
                            "revision": current.revision + 1,
                            "gallery_revision": expected_revision + 1,
                        }
                    )
                    connection.execute(
                        "UPDATE occurrence SET decision=? WHERE id=?",
                        (self._seal(updated.model_dump()), row["id"]),
                    )
            connection.execute("UPDATE gallery SET revision=revision+1")
        with self._lock:
            self._connection.execute("PRAGMA wal_checkpoint(TRUNCATE)")
        return {"revision": expected_revision + 1, "deleted_occurrences": len(affected)}
