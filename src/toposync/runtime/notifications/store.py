from __future__ import annotations

import json
import hashlib
import math
import re
import sqlite3
import threading
import time
import uuid
import unicodedata
from array import array
from collections.abc import Callable
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Literal


from .access import ReadFilter, retained


def parse_data_filter(value: str | dict[str, str] | None) -> dict[str, str]:
    """Bounded exact matches on projected notification data; no expressions or wildcards."""
    if value is None:
        return {}
    if isinstance(value, str):
        if len(value) > 8192:
            raise ValueError("Notification data filter is too large")
        try:
            value = json.loads(value)
        except (ValueError, RecursionError) as exc:
            raise ValueError("Notification data filter must be a JSON object") from exc
    if not isinstance(value, dict) or len(value) > 8:
        raise ValueError("Notification data filter must contain at most eight fields")
    for key, item in value.items():
        if (not isinstance(key, str) or len(key) > 256 or len(key.split(".")) > 16
                or (key != "@pipeline_name"
                    and re.fullmatch(r"[A-Za-z_][A-Za-z0-9_]*(?:\.[A-Za-z_][A-Za-z0-9_]*)*", key) is None)
                or not isinstance(item, str) or not 1 <= len(item) <= 512):
            raise ValueError("Notification data filters require simple field paths and nonempty text values")
    return dict(value)


_INIT_SQL = """
PRAGMA journal_mode=WAL;
PRAGMA synchronous=NORMAL;
PRAGMA temp_store=MEMORY;

CREATE TABLE IF NOT EXISTS notification (
  seq          INTEGER PRIMARY KEY AUTOINCREMENT,
  id           TEXT NOT NULL UNIQUE,
  type         TEXT NOT NULL,
  title        TEXT NOT NULL,
  description  TEXT NOT NULL,
  image_path   TEXT,
  payload_json TEXT NOT NULL,
  priority_bucket TEXT NOT NULL DEFAULT 'medium',
  created_at   REAL NOT NULL,
  updated_at   REAL NOT NULL,
  dedupe_key   TEXT
);

CREATE UNIQUE INDEX IF NOT EXISTS idx_notification_dedupe_key ON notification(dedupe_key);
CREATE INDEX IF NOT EXISTS idx_notification_seq_desc ON notification(seq DESC);

CREATE TABLE IF NOT EXISTS notification_derivative_cutoff(
  provider TEXT NOT NULL, scope TEXT NOT NULL, through REAL NOT NULL, PRIMARY KEY(provider, scope)
);

-- Reads made without advancing the user's legacy global cursor.
CREATE TABLE IF NOT EXISTS notification_viewed (
  seq INTEGER NOT NULL,
  viewer_id TEXT NOT NULL,
  PRIMARY KEY(seq, viewer_id)
) WITHOUT ROWID;

CREATE TRIGGER IF NOT EXISTS notification_remove_viewed AFTER DELETE ON notification
BEGIN
  DELETE FROM notification_viewed WHERE seq = OLD.seq;
END;

CREATE TABLE IF NOT EXISTS notification_state (
  key   TEXT PRIMARY KEY,
  value TEXT NOT NULL
);
"""

_LAST_VIEWED_SEQ_KEY = "last_viewed_seq"
_VIEWED_SQL = """(
    seq <= COALESCE((SELECT CAST(value AS INTEGER) FROM notification_state WHERE key = ?), 0)
    OR EXISTS (SELECT 1 FROM notification_viewed v WHERE v.seq = notification.seq AND v.viewer_id = ?)
)"""
# The partial index is maintained with the notification, including CLOSE and restart updates.
_ONGOING_SQL = """CASE WHEN json_valid(payload_json) THEN
    json_type(payload_json, '$.realtime') = 'true'
    AND lower(trim(json_extract(payload_json, '$.status'))) = 'open'
    AND coalesce(lower(trim(json_extract(payload_json, '$.lifecycle'))), '') IN ('', 'open', 'update')
    ELSE 0 END"""
_PRIORITY_BUCKET_BACKFILL_KEY = "priority_bucket_backfill_v2"
_SQLITE_PROGRESS_INTERRUPT_OPCODES = 100
_PRIORITY_BUCKET_SQL = """
CASE
  WHEN json_valid(payload_json) THEN
    CASE LOWER(COALESCE(json_extract(payload_json, '$.priority'), ''))
      WHEN 'low' THEN 'low'
      WHEN 'high' THEN 'high'
      WHEN 'silent' THEN 'silent'
      ELSE 'medium'
    END
  ELSE 'medium'
END
"""
_VISIBLE_PRIORITY_BUCKETS = {"low", "medium", "high"}
_VALID_PRIORITY_BUCKETS = {*_VISIBLE_PRIORITY_BUCKETS, "silent"}
_CancelCheck = Callable[[], None]


class NotificationSelectionChanged(Exception):
    """The authorized selection is no longer the one shown to the viewer."""


def _selection_revision(viewer_id: str, sequences: array) -> str:
    # The autoincrement sequence is the immutable identity used for read receipts.
    # Both queries return the same ordered, fixed-width keys, including viewed rows.
    digest = hashlib.sha256(viewer_id.encode() + b"\0")
    digest.update(sequences)
    return digest.hexdigest()


def _evaluated_before(evaluated, cutoff):
    return type(evaluated) not in (int, float) or not math.isfinite(evaluated) or evaluated <= cutoff


def _normalize_search_text(value: Any) -> str:
    return "".join(
        character for character in unicodedata.normalize("NFD", str(value or "").lower())
        if unicodedata.category(character) != "Mn"
    )


def _connect(db_path: Path, *, read_only: bool = False) -> sqlite3.Connection:
    db_path.parent.mkdir(parents=True, exist_ok=True)
    if read_only:
        db_uri = f"{db_path.resolve().as_uri()}?mode=ro"
        conn = sqlite3.connect(
            db_uri,
            check_same_thread=False,
            isolation_level=None,
            uri=True,
        )
        conn.execute("PRAGMA query_only=ON")
        conn.execute("PRAGMA temp_store=MEMORY")
    else:
        conn = sqlite3.connect(str(db_path), check_same_thread=False, isolation_level=None)
    conn.create_function("notification_search_text", 1, _normalize_search_text, deterministic=True)
    conn.row_factory = sqlite3.Row
    return conn


def _payload_is_closed(payload: dict[str, Any] | None) -> bool:
    if not isinstance(payload, dict):
        return False
    status = str(payload.get("status") or "").strip().lower()
    lifecycle = str(payload.get("lifecycle") or "").strip().lower()
    return status == "closed" or lifecycle == "close"


def _normalize_priority_bucket(value: Any) -> str:
    raw = str(value or "").strip().lower()
    if raw in _VALID_PRIORITY_BUCKETS:
        return raw
    return "medium"


def _archived_dedupe_key(dedupe_key: str, notification_id: str) -> str:
    raw = f"{dedupe_key}:archived:{notification_id}"
    if len(raw) <= 512:
        return raw
    digest = hashlib.sha256(raw.encode("utf-8")).hexdigest()[:32]
    return f"{dedupe_key[:450]}:archived:{digest}"


def _clean_strings(values: list[str] | tuple[str, ...] | None) -> list[str]:
    if not values:
        return []
    out: list[str] = []
    seen: set[str] = set()
    for value in values:
        normalized = str(value or "").strip()
        if not normalized or normalized in seen:
            continue
        seen.add(normalized)
        out.append(normalized)
    return out


def _escape_like(value: str) -> str:
    return value.replace("\\", "\\\\").replace("%", "\\%").replace("_", "\\_")


@dataclass(frozen=True, slots=True)
class NotificationRecord:
    seq: int
    id: str
    type: str
    title: str
    description: str
    image_path: str | None
    payload: dict[str, Any]
    priority_bucket: str
    created_at: float
    updated_at: float
    dedupe_key: str | None = None
    viewed: bool | None = None


class NotificationStore:
    def __init__(self, path: Path) -> None:
        self.path = path
        self._lock = threading.RLock()
        self._conn = _connect(self.path)
        self._receipt_changes = 0
        self._derivative_policies = {}
        self._init_db()

    def _ensure_columns(self, table: str, columns: dict[str, str]) -> None:
        cur = self._conn.execute(f"PRAGMA table_info({table})")
        existing = {row["name"] for row in cur.fetchall()}
        for name, decl in columns.items():
            if name in existing:
                continue
            self._conn.execute(f"ALTER TABLE {table} ADD COLUMN {name} {decl}")

    def _init_db(self) -> None:
        with self._lock:
            cur = self._conn.cursor()
            cur.executescript(_INIT_SQL)
            cur.close()

            self._ensure_columns(
                "notification",
                {
                    "description": "TEXT",
                    "image_path": "TEXT",
                    "created_at": "REAL",
                    "updated_at": "REAL",
                    "dedupe_key": "TEXT",
                    "priority_bucket": "TEXT NOT NULL DEFAULT 'medium'",
                },
            )
            self._backfill_priority_bucket_unlocked()

            self._conn.execute(
                "CREATE UNIQUE INDEX IF NOT EXISTS idx_notification_dedupe_key ON notification(dedupe_key)"
            )
            self._conn.execute(
                "CREATE INDEX IF NOT EXISTS idx_notification_seq_desc ON notification(seq DESC)"
            )
            self._conn.execute(
                "CREATE INDEX IF NOT EXISTS idx_notification_priority_seq ON notification(priority_bucket, seq DESC)"
            )
            self._conn.execute(
                "CREATE INDEX IF NOT EXISTS idx_notification_type_seq ON notification(type, seq DESC)"
            )
            self._conn.execute(
                "CREATE INDEX IF NOT EXISTS idx_notification_priority_created ON notification(priority_bucket, created_at)"
            )
            self._conn.execute(
                "CREATE INDEX IF NOT EXISTS idx_notification_ongoing ON notification(updated_at DESC, seq DESC) "
                f"WHERE {_ONGOING_SQL}"
            )
            self._conn.execute(
                """
                CREATE TABLE IF NOT EXISTS notification_state (
                  key   TEXT PRIMARY KEY,
                  value TEXT NOT NULL
                )
                """
            )

    def _backfill_priority_bucket_unlocked(self) -> None:
        if self._get_state_int_unlocked(_PRIORITY_BUCKET_BACKFILL_KEY, 0) == 1:
            return
        self._conn.execute(
            f"""
            UPDATE notification
            SET priority_bucket = {_PRIORITY_BUCKET_SQL}
            WHERE priority_bucket IS NULL
               OR priority_bucket NOT IN ('low', 'medium', 'high', 'silent')
               OR priority_bucket != {_PRIORITY_BUCKET_SQL}
            """
        )
        self._set_state_int_unlocked(_PRIORITY_BUCKET_BACKFILL_KEY, 1)

    def _row_to_record(self, row: sqlite3.Row) -> NotificationRecord:
        try:
            payload = json.loads(row["payload_json"]) if row["payload_json"] else {}
        except Exception:
            payload = {}
        priority_bucket = str(row["priority_bucket"] or "").strip().lower()
        if priority_bucket not in _VALID_PRIORITY_BUCKETS:
            priority_bucket = "medium"

        return NotificationRecord(
            seq=int(row["seq"]),
            viewed=bool(row["viewed"]) if "viewed" in row.keys() else None,
            id=str(row["id"]),
            type=str(row["type"]),
            title=str(row["title"]),
            description=str(row["description"] or ""),
            image_path=str(row["image_path"]) if row["image_path"] else None,
            payload=payload if isinstance(payload, dict) else {},
            priority_bucket=priority_bucket,
            created_at=float(row["created_at"] or 0.0),
            updated_at=float(row["updated_at"] or 0.0),
            dedupe_key=str(row["dedupe_key"]) if row["dedupe_key"] else None,
        )

    @staticmethod
    def _visibility_check(read_filter: ReadFilter | None) -> Callable[[str], bool]:
        def visible(blob):
            try:
                payload = json.loads(blob) if blob else {}
                return isinstance(payload, dict) and retained(payload) and (read_filter is None or read_filter(payload))
            except (ValueError, TypeError, RecursionError):
                return False
        return visible

    def _run_read(
        self,
        work: Callable[[sqlite3.Connection], Any],
        *,
        cancel_check: _CancelCheck | None = None,
        read_filter: ReadFilter | None = None,
    ) -> Any:
        if cancel_check is not None:
            cancel_check()

        def progress() -> int:
            try:
                if cancel_check is not None:
                    cancel_check()
            except Exception:
                return 1
            return 0

        conn = _connect(self.path, read_only=True)
        conn.create_function("notification_visible", 1, self._visibility_check(read_filter))
        try:
            if cancel_check is not None:
                cancel_check()
                conn.set_progress_handler(progress, _SQLITE_PROGRESS_INTERRUPT_OPCODES)
            try:
                result = work(conn)
                if cancel_check is not None:
                    cancel_check()
                return result
            except sqlite3.OperationalError as exc:
                if "interrupted" in str(exc).lower():
                    if cancel_check is not None:
                        cancel_check()
                raise
            finally:
                if cancel_check is not None:
                    conn.set_progress_handler(None, 0)
        finally:
            conn.close()

    def _get_row_unlocked(self, conn: sqlite3.Connection, notification_id: str) -> sqlite3.Row | None:
        cur = conn.execute(
            """
            SELECT seq, id, type, title, description, image_path, payload_json, priority_bucket, created_at, updated_at, dedupe_key
            FROM notification
            WHERE id = ?
            LIMIT 1
            """,
            (notification_id,),
        )
        return cur.fetchone()

    def get(
        self,
        notification_id: str,
        *,
        cancel_check: _CancelCheck | None = None,
        read_filter: ReadFilter | None = None,
    ) -> NotificationRecord | None:
        nid = notification_id.strip()
        if not nid:
            return None

        def read(conn: sqlite3.Connection) -> sqlite3.Row | None:
            row = self._get_row_unlocked(conn, nid)
            if row is not None:
                payload = self._row_to_record(row).payload
                if not retained(payload) or (read_filter is not None and not read_filter(payload)):
                    return None
            return row

        row = self._run_read(read, cancel_check=cancel_check, read_filter=read_filter)
        return self._row_to_record(row) if row is not None else None

    @staticmethod
    def _history_clause(
        *,
        before: int | None = None,
        priorities: list[str] | tuple[str, ...] | None = None,
        types: list[str] | tuple[str, ...] | None = None,
        query: str | None = None,
        data_filter: dict[str, str] | None = None,
        notification_ids: list[str] | None = None,
        created_after: float | None = None,
        created_before: float | None = None,
        include_silent: bool = False,
        defer_visibility: bool = False,
    ) -> tuple[str, list[Any]]:
        before_n = int(before) if before is not None else None
        where_sql: list[str] = []
        params: list[Any] = []

        for value in (created_after, created_before):
            if value is not None and (isinstance(value, bool) or not math.isfinite(value) or value < 0):
                raise ValueError("Notification time bounds must be finite nonnegative Unix seconds")
        if created_after is not None and created_before is not None and created_after >= created_before:
            raise ValueError("Notification time interval must have positive duration")
        if created_after is not None:
            where_sql.append("created_at >= ?")
            params.append(created_after)
        if created_before is not None:
            where_sql.append("created_at < ?")
            params.append(created_before)

        if before_n is not None:
            where_sql.append("seq < ?")
            params.append(before_n)

        requested_priorities = _clean_strings(priorities)
        if requested_priorities:
            allowed_priorities = (
                _VALID_PRIORITY_BUCKETS if include_silent else _VISIBLE_PRIORITY_BUCKETS
            )
            priority_buckets = [
                value.lower()
                for value in requested_priorities
                if value.lower() in allowed_priorities
            ]
            priority_buckets = list(dict.fromkeys(priority_buckets))
            if priority_buckets:
                placeholders = ", ".join("?" for _ in priority_buckets)
                where_sql.append(f"priority_bucket IN ({placeholders})")
                params.extend(priority_buckets)
            else:
                where_sql.append("1 = 0")
        elif not include_silent:
            where_sql.append("priority_bucket IN ('low', 'medium', 'high')")

        if notification_ids is not None:
            if not isinstance(notification_ids, list) or any(not isinstance(value, str) or not 1 <= len(value) <= 128 for value in notification_ids):
                raise ValueError("Notification identifiers must be nonempty strings")
            if len(notification_ids) == 1:
                where_sql.append("id = ?")
                params.append(notification_ids[0])
            elif notification_ids:
                where_sql.append("id IN (SELECT value FROM json_each(?))")
                params.append(json.dumps(notification_ids))
            else:
                where_sql.append("1 = 0")

        requested_types = _clean_strings(types)
        if requested_types:
            placeholders = ", ".join("?" for _ in requested_types)
            where_sql.append(f"type IN ({placeholders})")
            params.extend(requested_types)

        for key, value in parse_data_filter(data_filter).items():
            if key == "@pipeline_name":
                # Match the producing flow, never a user-provided field in its event data.
                where_sql.append("CASE WHEN json_valid(payload_json) THEN "
                                 "json_extract(payload_json, '$.source') = 'pipelines' AND "
                                 "json_extract(payload_json, '$.pipeline_name') = ? ELSE 0 END")
                params.append(value)
                continue
            path = f"$.data.{key}"
            if key in {"camera_id", "area_id"}:
                collection = "$.data.occurrence.evidence" if key == "camera_id" else "$.data.occurrence.scope.area_ids"
                expression = "CASE WHEN type='object' THEN json_extract(value,'$.camera_id') END" if key == "camera_id" else "value"
                where_sql.append("CASE WHEN json_valid(payload_json) THEN CASE "
                    "WHEN json_type(payload_json,'$.data.occurrence')='object' THEN "
                    f"EXISTS (SELECT 1 FROM json_each(payload_json, ?) WHERE {expression} = ?) "
                    "ELSE json_type(payload_json, ?) = 'text' AND json_extract(payload_json, ?) = ? END ELSE 0 END")
                params.extend((collection, value, path, path, value))
                continue
            where_sql.append("CASE WHEN json_valid(payload_json) THEN "
                             "json_type(payload_json, ?) = 'text' AND json_extract(payload_json, ?) = ? ELSE 0 END")
            params.extend((path, path, value))

        # ponytail: varredura linear; usar índice textual se a latência medida exigir.
        searchable = "title || ' ' || description || ' ' || CASE WHEN json_valid(payload_json) THEN " + " || ' ' || ".join(
            f"CASE WHEN json_type(payload_json, '{path}') = 'text' THEN json_extract(payload_json, '{path}') ELSE '' END"
            for path in ("$.data.camera_name", "$.data.area_label", "$.data.source.source_name",
                         "$.localized_text.en.title", "$.localized_text.en.description",
                         "$.localized_text.pt-BR.title", "$.localized_text.pt-BR.description")
        ) + " ELSE '' END"
        for term in dict.fromkeys(_normalize_search_text(query).split()):
            where_sql.append(f"notification_search_text({searchable}) LIKE ? ESCAPE '\\'")
            params.append(f"%{_escape_like(term)}%")

        # Check source permissions after cheap indexed and time predicates.
        if not defer_visibility:
            where_sql.append("notification_visible(payload_json)")
        return "WHERE " + " AND ".join(where_sql), params

    def list(
        self,
        *,
        before: int | None = None,
        limit: int = 50,
        priorities: list[str] | tuple[str, ...] | None = None,
        types: list[str] | tuple[str, ...] | None = None,
        query: str | None = None,
        data_filter: dict[str, str] | None = None,
        notification_ids: list[str] | None = None,
        created_after: float | None = None,
        created_before: float | None = None,
        include_silent: bool = False,
        cancel_check: _CancelCheck | None = None,
        viewer_id: str | None = None,
        read_filter: ReadFilter | None = None,
        ongoing: bool = False,
    ) -> tuple[list[NotificationRecord], int | None]:
        limit = max(1, min(250, int(limit)))
        # For a bounded interval, project only candidate keys through the time
        # index. In the outer query visit them newest first, checking permissions
        # until the page fills, even when gaps or hidden rows are present.
        period_page = not ongoing and (created_after is not None or created_before is not None)
        where_clause, params = self._history_clause(
            before=before, priorities=priorities, types=types, query=query,
            data_filter=data_filter, notification_ids=notification_ids, created_after=created_after,
            created_before=created_before, include_silent=include_silent,
            defer_visibility=period_page,
        )
        if period_page:
            where_clause = (
                f"WHERE seq IN (SELECT seq FROM notification {where_clause}) "
                "AND notification_visible(payload_json)"
            )
        viewed = ""
        if viewer_id is not None:
            viewed = f", {_VIEWED_SQL} AS viewed"
            params = [_LAST_VIEWED_SEQ_KEY + ":" + viewer_id, viewer_id, *params]
        params.append(limit)
        # For an unbounded multi-priority page, scan the rowid in sequence order.
        # A priority index would authorize and sort the entire history before LIMIT.
        by_sequence = (
            created_after is None and created_before is None
            and not types and notification_ids is None and len(priorities or ()) != 1
        )
        source = "notification NOT INDEXED" if by_sequence or period_page else "notification"
        order = "seq DESC"
        if ongoing:
            source = "notification INDEXED BY idx_notification_ongoing"
            where_clause += f" AND {_ONGOING_SQL}"
            order = "updated_at DESC, seq DESC"

        def read(conn: sqlite3.Connection) -> list[sqlite3.Row]:
            cur = conn.execute(
                f"""
                SELECT seq, id, type, title, description, image_path, payload_json, priority_bucket, created_at, updated_at, dedupe_key{viewed}
                FROM {source}
                {where_clause}
                ORDER BY {order}
                LIMIT ?
                """,
                tuple(params),
            )
            return cur.fetchall()

        rows = self._run_read(read, cancel_check=cancel_check, read_filter=read_filter)
        records = [self._row_to_record(r) for r in rows]
        next_cursor = records[-1].seq if records and not ongoing else None
        return records, next_cursor

    def data_options(self, field: str, label_field: str, *, cancel_check: _CancelCheck | None = None, read_filter: ReadFilter | None = None) -> list[dict[str, Any]]:
        parse_data_filter({field: "value", label_field: "label"})
        activity_fields = {("camera_id", "camera_name"): ("$.data.occurrence.evidence", "CASE WHEN e.type='object' THEN json_extract(e.value,'$.camera_id') END", "CASE WHEN e.type='object' THEN json_extract(e.value,'$.camera_name') END"),
                           ("area_id", "area_label"): ("$.data.occurrence.scope.area_ids", "e.value", "NULL")}
        activity = activity_fields.get((field, label_field))
        extra = ""
        if activity:
            collection, value, label = activity
            extra = f"UNION ALL SELECT n.seq,{value},{label} FROM notification n, " \
                "json_each(CASE WHEN json_valid(n.payload_json) THEN n.payload_json ELSE '{}' END, ?) e " \
                "WHERE n.priority_bucket IN ('low','medium','high') AND notification_visible(n.payload_json)"
        # ponytail: scan visible history; add a maintained facet index only after measured need.
        def read(conn: sqlite3.Connection):
            return conn.execute(f"""
                SELECT value, label, MAX(seq) AS latest FROM (
                    SELECT seq,
                        CASE WHEN json_valid(payload_json) AND json_type(payload_json, ?) = 'text'
                            THEN json_extract(payload_json, ?) END AS value,
                        CASE WHEN json_valid(payload_json) AND json_type(payload_json, ?) = 'text'
                            THEN json_extract(payload_json, ?) END AS label
                    FROM notification WHERE priority_bucket IN ('low', 'medium', 'high') AND notification_visible(payload_json)
                    {extra}
                ) WHERE typeof(value)='text' AND length(value) BETWEEN 1 AND 512
                GROUP BY value ORDER BY latest DESC
            """, (f"$.data.{field}", f"$.data.{field}", f"$.data.{label_field}", f"$.data.{label_field}", *([collection] if activity else []))).fetchall()
        return [{"value": row["value"], "label": row["label"] if isinstance(row["label"], str) and 0 < len(row["label"]) <= 512 else None}
                for row in self._run_read(read, cancel_check=cancel_check, read_filter=read_filter)]

    def capture_revision(self) -> tuple[int, int]:
        with self._lock:
            # Local read receipts cannot affect evidence. Commits on other connections
            # still invalidate the cache, as their changed rows are unknown here.
            changes = self._conn.total_changes - self._receipt_changes
            return changes, self._conn.execute("PRAGMA data_version").fetchone()[0]

    def matching_capture_notice_ids(
        self, *, filters: dict[str, Any], read_filter: ReadFilter, cancel_check: _CancelCheck,
    ) -> set[str]:
        """Apply the bell's visibility and search rules across all pages, without loading images."""
        where, params = self._history_clause(**filters)

        def read(conn):
            return {row["id"] for row in conn.execute(f"SELECT id FROM notification {where}", params)}

        return self._run_read(read, cancel_check=cancel_check, read_filter=read_filter)

    def visit_capture_references(
        self, visit: Callable[[str, str | None, dict, str], None], *, cancel_check: _CancelCheck,
    ) -> None:
        def read(conn):
            for row in conn.execute("SELECT id, image_path, payload_json, priority_bucket FROM notification"):
                cancel_check()
                visit(row["id"], row["image_path"], self._row_to_payload(row["payload_json"]), row["priority_bucket"])

        self._run_read(read, cancel_check=cancel_check)

    def file_visible(self, path: str, *, read_filter: ReadFilter) -> bool:
        # Shared evidence requires access to every referring record.
        def read(conn):
            return conn.execute("""
                SELECT payload_json FROM notification
                WHERE image_path = ? OR EXISTS (
                    SELECT 1 FROM json_tree(CASE WHEN json_valid(payload_json) THEN payload_json ELSE '{}' END)
                    WHERE type = 'text' AND value IN (?, ?)
                )
            """, (path, path, "/files/" + path)).fetchall()
        rows = self._run_read(read)
        return bool(rows) and all(read_filter(self._row_to_payload(row["payload_json"])) for row in rows)

    @staticmethod
    def _row_to_payload(blob: str | None) -> dict[str, Any]:
        try:
            value = json.loads(blob) if blob else {}
            return value if isinstance(value, dict) else {}
        except (ValueError, TypeError, RecursionError):
            return {}

    def backfill_automatic_rules(self, rules, owners):
        """Persist legacy consumer proofs without changing notice content, chronology or permissions."""
        from .automatic_origin import matches_automatic_notice

        for rule, entry in rules.items():
            try:
                selection = parse_data_filter(entry.get("summary", {}).get("notice_filter"))
            except ValueError:
                continue
            if not selection:
                continue
            paths = " AND ".join("json_extract(payload_json, ?) = ?" for _ in selection)
            params = [part for key, value in selection.items() for part in (f"$.data.{key}", value)]
            # A rule can be discovered again after an extension is re-enabled. Resume from
            # the last examined sequence, including when the service restarts.
            key = "automatic_notice_origin_v1:" + rule
            with self._lock:
                self._conn.execute("BEGIN IMMEDIATE")
                try:
                    since, through = self._get_state_int_unlocked(key), self._max_seq_unlocked()
                    if since < through:
                        rows = self._conn.execute(
                            "SELECT seq,payload_json FROM notification WHERE seq>? AND seq<=? AND "
                            "CASE WHEN json_valid(payload_json) THEN "
                            "json_type(payload_json, '$.automatic_rule_id') IS NULL AND "
                            "json_type(payload_json, '$.notification_occurrence_id')='text' AND "
                            + paths + " ELSE 0 END", [since, through, *params])
                        for row in rows:
                            payload = self._row_to_payload(row["payload_json"])
                            if any(matches_automatic_notice(payload, rule, owner) for owner in owners):
                                self._conn.execute(
                                    "UPDATE notification SET payload_json=json_set(payload_json,'$.automatic_rule_id',?) "
                                    "WHERE seq=?", (rule, row["seq"]))
                        self._set_state_int_unlocked(key, through)
                    self._conn.execute("COMMIT")
                except BaseException:
                    self._conn.execute("ROLLBACK")
                    raise

    def register_derivative_policy(self, provider, identify, withdraw):
        """An extension owns its scope and the factual replacement for its learned data."""
        with self._lock:
            self._derivative_policies[provider] = (identify, withdraw)

    def erase_derivatives(self, provider: str, scope: str, through: float) -> tuple[str, ...]:
        if not scope or type(through) not in (int, float) or not math.isfinite(through):
            raise ValueError("A derivation scope and finite evaluation cutoff are required")
        changed = []
        with self._lock:
            identify, withdraw = self._derivative_policies[provider]
            self._conn.execute("BEGIN IMMEDIATE")
            try:
                self._conn.execute(
                    "INSERT INTO notification_derivative_cutoff VALUES(?,?,?) ON CONFLICT(provider,scope) "
                    "DO UPDATE SET through=MAX(through,excluded.through)", (provider, scope, through))
                # Replay/future writes check the same cutoff while holding the write lock.
                rows = self._conn.execute("SELECT id,payload_json,created_at FROM notification ORDER BY seq")
                for row in rows:
                    payload = self._row_to_payload(row["payload_json"])
                    reference = identify(payload)
                    if reference is None or reference[0] != scope:
                        continue
                    evaluated = reference[1]
                    if not _evaluated_before(evaluated if evaluated is not None else row["created_at"], through):
                        continue
                    title, description, clean = withdraw(payload)
                    self._conn.execute(
                        "UPDATE notification SET title=?,description=?,payload_json=?,priority_bucket=?,updated_at=? WHERE id=?",
                        (title, description, json.dumps(clean, ensure_ascii=False, separators=(",", ":")),
                         _normalize_priority_bucket(clean.get("priority")), time.time(), row["id"]))
                    changed.append(row["id"])
                self._conn.execute("COMMIT")
            except BaseException:
                self._conn.execute("ROLLBACK")
                raise
        return tuple(changed)

    def upsert(
        self,
        *,
        type: str,
        title: str,
        description: str = "",
        image_path: str | None = None,
        payload: dict[str, Any] | None = None,
        dedupe_key: str | None = None,
        now: float | None = None,
    ) -> tuple[NotificationRecord, bool]:
        record, operation = self.upsert_for_delivery(type=type, title=title, description=description,
            image_path=image_path, payload=payload, dedupe_key=dedupe_key, now=now)
        return record, operation in {"insert", "archived"}

    def upsert_for_delivery(
        self,
        *,
        type: str,
        title: str,
        description: str = "",
        image_path: str | None = None,
        payload: dict[str, Any] | None = None,
        dedupe_key: str | None = None,
        now: float | None = None,
    ) -> tuple[NotificationRecord, Literal["insert", "update", "unchanged", "archived"]]:
        ntype = type.strip()
        if not ntype:
            raise ValueError("type is required")
        ttl = title.strip()
        if not ttl:
            raise ValueError("title is required")

        desc = description.strip()
        dedupe = dedupe_key.strip() if dedupe_key else ""
        incoming_payload = payload if isinstance(payload, dict) else {}
        ts = float(now or time.time())
        with self._lock:
            withdrawn = False
            for provider, (identify, withdraw) in self._derivative_policies.items():
                reference = identify(incoming_payload)
                if reference is None:
                    continue
                cutoff = self._conn.execute(
                    "SELECT through FROM notification_derivative_cutoff WHERE provider=? AND scope=?",
                    (provider, reference[0])).fetchone()
                if cutoff and _evaluated_before(reference[1], cutoff[0]):
                    ttl, desc, incoming_payload = withdraw(incoming_payload)
                    payload = incoming_payload
                    withdrawn = True
            blob = (
                json.dumps(payload or {}, ensure_ascii=False, separators=(",", ":"))
                if payload is not None
                else None
            )
            priority_bucket = (
                _normalize_priority_bucket(incoming_payload.get("priority"))
                if payload is not None
                else None
            )
            if dedupe:
                cur = self._conn.execute(
                    "SELECT id, payload_json FROM notification WHERE dedupe_key = ? LIMIT 1",
                    (dedupe,),
                )
                row = cur.fetchone()
                if row is not None:
                    nid = str(row["id"])
                    existing_payload: dict[str, Any] = {}
                    try:
                        parsed_payload = json.loads(str(row["payload_json"] or "{}"))
                        if isinstance(parsed_payload, dict):
                            existing_payload = parsed_payload
                    except Exception:
                        existing_payload = {}

                    occurrence_id = incoming_payload.get("notification_occurrence_id")
                    if (
                        isinstance(occurrence_id, str)
                        and len(occurrence_id) == 64
                        and all(character in "0123456789abcdef" for character in occurrence_id)
                        and occurrence_id == existing_payload.get("notification_occurrence_id")
                        and _payload_is_closed(existing_payload)
                    ):
                        # Replay não altera nem reabre uma ocorrência explicitamente identificada.
                        existing_row = self._get_row_unlocked(self._conn, nid)
                        if existing_row is None:
                            raise RuntimeError("Failed to read closed notification")
                        return self._row_to_record(existing_row), "unchanged"

                    if _payload_is_closed(existing_payload) and not _payload_is_closed(
                        incoming_payload
                    ):
                        self._conn.execute(
                            "UPDATE notification SET dedupe_key = ? WHERE id = ?",
                            (_archived_dedupe_key(dedupe, nid), nid),
                        )
                    else:
                        self._conn.execute(
                            """
                            UPDATE notification
                            SET
                              type = ?,
                              title = ?,
                              description = ?,
                              image_path = COALESCE(?, image_path),
                              payload_json = COALESCE(?, payload_json),
                              priority_bucket = COALESCE(?, priority_bucket),
                              updated_at = ?
                            WHERE id = ?
                            """,
                            (ntype, ttl, desc, image_path, blob, priority_bucket, ts, nid),
                        )
                        row_after_update = self._get_row_unlocked(self._conn, nid)
                        if row_after_update is None:
                            raise RuntimeError("Failed to read notification after update")
                        rec = self._row_to_record(row_after_update)
                        return rec, "update"

            nid = uuid.uuid4().hex
            blob_insert = (
                blob
                if blob is not None
                else json.dumps({}, ensure_ascii=False, separators=(",", ":"))
            )
            self._conn.execute(
                """
                INSERT INTO notification(
                  id, type, title, description, image_path, payload_json, priority_bucket, created_at, updated_at, dedupe_key
                )
                VALUES(?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    nid,
                    ntype,
                    ttl,
                    desc,
                    image_path,
                    blob_insert,
                    _normalize_priority_bucket(incoming_payload.get("priority")),
                    ts,
                    ts,
                    dedupe or None,
                ),
            )
            row_after_insert = self._get_row_unlocked(self._conn, nid)
            if row_after_insert is None:
                raise RuntimeError("Failed to read notification after insert")
            rec = self._row_to_record(row_after_insert)
            return rec, "archived" if withdrawn else "insert"

    def _get_state_int_unlocked(self, key: str, default: int = 0) -> int:
        return self._get_state_int_unlocked_on(self._conn, key, default)

    def _get_state_int_unlocked_on(
        self,
        conn: sqlite3.Connection,
        key: str,
        default: int = 0,
    ) -> int:
        cur = conn.execute(
            "SELECT value FROM notification_state WHERE key = ? LIMIT 1",
            (key,),
        )
        row = cur.fetchone()
        if row is None:
            return default
        try:
            return int(row["value"])
        except Exception:
            return default

    def _set_state_int_unlocked(self, key: str, value: int) -> None:
        self._conn.execute(
            """
            INSERT INTO notification_state(key, value)
            VALUES(?, ?)
            ON CONFLICT(key) DO UPDATE SET value = excluded.value
            """,
            (key, str(int(value))),
        )

    def _max_seq_unlocked(self) -> int:
        cur = self._conn.execute("SELECT COALESCE(MAX(seq), 0) AS max_seq FROM notification")
        row = cur.fetchone()
        if row is None:
            return 0
        try:
            return int(row["max_seq"] or 0)
        except Exception:
            return 0

    def last_viewed_seq(self, *, viewer_id: str = "", cancel_check: _CancelCheck | None = None) -> int:
        return int(
            self._run_read(
                lambda conn: self._get_state_int_unlocked_on(conn, _LAST_VIEWED_SEQ_KEY + ":" + viewer_id, 0),
                cancel_check=cancel_check,
            )
        )

    def count_summary(
        self,
        *,
        viewer_id: str,
        filters: dict[str, Any],
        read_filter: ReadFilter | None = None,
        cancel_check: _CancelCheck | None = None,
    ) -> dict[str, Any]:
        where, params = self._history_clause(**filters)

        def read(conn: sqlite3.Connection) -> dict[str, Any]:
            counts = {"low": 0, "medium": 0, "high": 0}
            unread = counts.copy()
            sequences = array("q")
            for row in conn.execute(
                f"""
                SELECT seq, priority_bucket, NOT {_VIEWED_SQL} AS unread
                FROM notification {where}
                ORDER BY seq
                """,
                (_LAST_VIEWED_SEQ_KEY + ":" + viewer_id, viewer_id, *params),
            ):
                counts[row["priority_bucket"]] += 1
                unread[row["priority_bucket"]] += row["unread"]
                sequences.append(row["seq"])
            return {
                "total": sum(counts.values()), "by_priority": counts,
                "unread_total": sum(unread.values()), "unread_by_priority": unread,
                "through_seq": sequences[-1] if sequences else 0,
                "selection_revision": _selection_revision(viewer_id, sequences),
            }

        return self._run_read(read, cancel_check=cancel_check, read_filter=read_filter)

    def mark_selection_viewed(
        self,
        *,
        viewer_id: str,
        filters: dict[str, Any],
        through_seq: int | None,
        read_filter: ReadFilter,
        selection_revision: str | None = None,
    ) -> bool:
        """A bulk read must still match the displayed set, even across updates in place."""
        where, params = self._history_clause(
            before=through_seq + 1 if through_seq is not None else None, **filters,
        )
        with self._lock:
            conn = self._conn
            conn.create_function("notification_visible", 1, self._visibility_check(read_filter))
            try:
                if through_seq is not None:
                    with conn:
                        conn.execute("BEGIN IMMEDIATE")
                        sequences = array("q", (row[0] for row in conn.execute(
                            f"SELECT seq FROM notification {where} ORDER BY seq", params,
                        )))
                        if selection_revision != _selection_revision(viewer_id, sequences):
                            raise NotificationSelectionChanged
                        # Write exactly the validated keys. Do not re-evaluate the filter
                        # or a moving expiry predicate in a second selection.
                        last = self._get_state_int_unlocked(_LAST_VIEWED_SEQ_KEY + ":" + viewer_id)
                        cursor = conn.executemany(
                            "INSERT OR IGNORE INTO notification_viewed(seq, viewer_id) VALUES (?, ?)",
                            ((seq, viewer_id) for seq in sequences if seq > last),
                        )
                    self._receipt_changes += cursor.rowcount
                    return True
                cursor = conn.execute(
                    f"""
                    INSERT OR IGNORE INTO notification_viewed(seq, viewer_id)
                    SELECT seq, ? FROM notification {where}
                    AND seq > ?
                    """,
                    (viewer_id, *params, self._get_state_int_unlocked(_LAST_VIEWED_SEQ_KEY + ":" + viewer_id)),
                )
                self._receipt_changes += cursor.rowcount
                if not cursor.rowcount and filters.get("notification_ids"):
                    return conn.execute(f"SELECT 1 FROM notification {where} LIMIT 1", params).fetchone() is not None
                return True
            finally:
                conn.create_function("notification_visible", 1, None)

    def mark_all_viewed(self, *, viewer_id: str = "") -> int:
        with self._lock:
            seq = max(
                self._max_seq_unlocked(),
                self._get_state_int_unlocked(_LAST_VIEWED_SEQ_KEY + ":" + viewer_id, 0),
            )
            previous = self._conn.total_changes
            self._set_state_int_unlocked(_LAST_VIEWED_SEQ_KEY + ":" + viewer_id, seq)
            self._conn.execute("DELETE FROM notification_viewed WHERE viewer_id = ? AND seq <= ?", (viewer_id, seq))
            self._receipt_changes += self._conn.total_changes - previous
            return seq

    def count_by_priority(
        self,
        *,
        after_seq: int | None = None,
        cancel_check: _CancelCheck | None = None,
        read_filter: ReadFilter | None = None,
    ) -> dict[str, int]:
        """Aggregate counts per visible priority bucket.

        Silent notifications are persisted for internal event consumers but
        intentionally excluded from user-facing notification totals.
        """
        out = {"low": 0, "medium": 0, "high": 0}

        def read(conn: sqlite3.Connection) -> dict[str, int]:
            for bucket in ("low", "medium", "high"):
                if cancel_check is not None:
                    cancel_check()
                params: tuple[Any, ...]
                if after_seq is None:
                    where_sql = "priority_bucket = ?"
                    params = (bucket,)
                else:
                    where_sql = "priority_bucket = ? AND seq > ?"
                    params = (bucket, int(after_seq))
                cur = conn.execute(
                    f"""
                    SELECT COUNT(*) AS n
                    FROM notification
                    WHERE ({where_sql}) AND notification_visible(payload_json)
                    """,
                    params,
                )
                row = cur.fetchone()
                out[bucket] = int(row["n"] or 0) if row is not None else 0
            return out

        return self._run_read(read, cancel_check=cancel_check, read_filter=read_filter)

    def list_open_pipeline_notifications(self, *, limit: int = 5000) -> list[NotificationRecord]:
        limit_n = max(1, min(50_000, int(limit)))

        def read(conn: sqlite3.Connection) -> list[sqlite3.Row]:
            cur = conn.execute(
                """
                SELECT seq, id, type, title, description, image_path, payload_json, priority_bucket, created_at, updated_at, dedupe_key
                FROM notification
                WHERE
                  type LIKE 'pipelines.%'
                  AND dedupe_key IS NOT NULL
                  AND dedupe_key != '' AND dedupe_key = TRIM(dedupe_key)
                  AND CASE WHEN json_valid(payload_json) THEN
                    json_extract(payload_json, '$.source') = 'pipelines'
                    AND json_extract(payload_json, '$.status') = 'open'
                    ELSE 0 END
                ORDER BY updated_at DESC
                LIMIT ?
                """,
                (limit_n,),
            )
            return cur.fetchall()

        rows = self._run_read(read)
        records = [self._row_to_record(r) for r in rows]
        out: list[NotificationRecord] = []
        for rec in records:
            payload = rec.payload
            if payload.get("source") != "pipelines":
                continue
            if payload.get("status") != "open":
                continue
            out.append(rec)
        return out
