"""Local, bounded history of passages and detector exposure. No subjects or images."""

from __future__ import annotations

from collections import defaultdict
from contextlib import contextmanager
from dataclasses import dataclass
from datetime import datetime, timezone
import hashlib
import json
import math
from pathlib import Path
import sqlite3
from threading import Lock
import time
from zoneinfo import ZoneInfo


PROFILE_VERSION = 1
DECISION_VERSION = 2
WINDOW_DAYS = 56
MAX_RETENTION_DAYS = 90
MIN_DAYS = 4
MIN_COMPARABLE_HOURS = 4
MIN_PASSAGES = 24
DAILY_PASSAGE_CAP = 24
PERIOD_HOURS = 6
NEARBY_RADIUS_SECONDS = 30 * 60
MIN_NEARBY_SECONDS_PER_DAY = 15 * 60


def _digest(parts):
    return hashlib.sha256(
        json.dumps(parts, separators=(",", ":"), ensure_ascii=False).encode()
    ).hexdigest()


@dataclass(frozen=True)
class PassageScope:
    composition_id: str
    camera_id: str
    source_id: str
    view_id: str
    barrier_id: str
    geometry_revision: str
    mapping_revision: str

    @classmethod
    def read(cls, value):
        values = [value.get(field) for field in cls.__dataclass_fields__]
        if not all(isinstance(item, str) and 0 < len(item) <= 512 for item in values):
            raise ValueError("Passage history requires a complete physical scope")
        return cls(*values)

    def key(self, category, zone):
        return _digest([PROFILE_VERSION, *vars(self).values(), category, zone])


def _clock(value):
    return type(value) in (int, float) and 0 < value < 253402214400 and math.isfinite(value)


def _local_bucket(timestamp, zone):
    local = datetime.fromtimestamp(timestamp, zone)
    return local.date().isoformat(), local.hour // PERIOD_HOURS, local.weekday() >= 5


def _upper_fraction(count, total):
    """One-sided 95% Wilson upper bound; includes uncertainty for zero counts."""
    if total <= 0:
        return 1.0
    z = 1.645
    p = (count + 0.5) / (total + 1)
    return min(
        1.0,
        (p + z * z / (2 * total) + z * math.sqrt((p * (1 - p) + z * z / (4 * total)) / total))
        / (1 + z * z / total),
    )


def initial_decision(state="learning"):
    return dict(
        version=DECISION_VERSION,
        state=state,
        mature=False,
        reasons=[],
        unusual_location=False,
        unusual_time=False,
        unusual_location_at_time=False,
        support=dict(days=0, hours=0.0, passages=0, period_hours=0.0, period_passages=0),
    )


_SCHEMA = """
CREATE TABLE IF NOT EXISTS scope(
 id TEXT PRIMARY KEY, camera TEXT NOT NULL, composition TEXT NOT NULL, barrier TEXT NOT NULL,
 category TEXT NOT NULL, revision TEXT NOT NULL, mapping TEXT NOT NULL, source TEXT NOT NULL, view TEXT NOT NULL,
 retention INTEGER NOT NULL, timezone TEXT, rule_version INTEGER NOT NULL DEFAULT 1
);
CREATE INDEX IF NOT EXISTS scope_place ON scope(camera,composition);
CREATE TABLE IF NOT EXISTS seen(
 scope TEXT NOT NULL REFERENCES scope(id) ON DELETE CASCADE, id TEXT NOT NULL,
 instant REAL NOT NULL, expires REAL NOT NULL, day TEXT NOT NULL, period INTEGER NOT NULL,
 place TEXT NOT NULL, hint TEXT NOT NULL, decision TEXT NOT NULL, eligible INTEGER NOT NULL DEFAULT 0, policy TEXT NOT NULL DEFAULT '', hint_start REAL, hint_end REAL, PRIMARY KEY(scope,id)
);
CREATE INDEX IF NOT EXISTS seen_expiry ON seen(expires);
CREATE INDEX IF NOT EXISTS seen_pending ON seen(scope,instant) WHERE eligible=0;
CREATE TABLE IF NOT EXISTS counts(
 scope TEXT NOT NULL REFERENCES scope(id) ON DELETE CASCADE, day TEXT NOT NULL, period INTEGER NOT NULL,
 place TEXT NOT NULL, n INTEGER NOT NULL, PRIMARY KEY(scope,day,period,place)
);
CREATE TRIGGER IF NOT EXISTS add_count AFTER UPDATE OF eligible ON seen WHEN OLD.eligible=0 AND NEW.eligible=1 BEGIN
 INSERT INTO counts VALUES(NEW.scope,NEW.day,NEW.period,NEW.place,1)
 ON CONFLICT(scope,day,period,place) DO UPDATE SET n=n+1;
END;
CREATE TRIGGER IF NOT EXISTS remove_count AFTER DELETE ON seen WHEN OLD.eligible=1 BEGIN
 UPDATE counts SET n=n-1 WHERE scope=OLD.scope AND day=OLD.day AND period=OLD.period AND place=OLD.place;
 DELETE FROM counts WHERE scope=OLD.scope AND day=OLD.day AND period=OLD.period AND place=OLD.place AND n=0;
END;
CREATE TABLE IF NOT EXISTS exposure(
 scope TEXT NOT NULL REFERENCES scope(id) ON DELETE CASCADE, hour INTEGER NOT NULL, day TEXT NOT NULL,
 period INTEGER NOT NULL, seconds BLOB NOT NULL, n INTEGER NOT NULL, expires REAL NOT NULL,
 PRIMARY KEY(scope,hour,day,period)
);
CREATE INDEX IF NOT EXISTS exposure_expiry ON exposure(expires);
CREATE TABLE IF NOT EXISTS reset(
 camera TEXT NOT NULL, composition TEXT NOT NULL, at REAL NOT NULL, PRIMARY KEY(camera,composition)
);
"""


class PassageProfileStore:
    def __init__(self, data_dir: Path):
        self.path = data_dir / "runtime" / "cameras" / "passage-profile-v1.sqlite3"
        self._initialized = False
        self._initialize_lock = Lock()
        self._next_cleanup = 0.0

    @contextmanager
    def _transaction(self, now):
        self.path.parent.mkdir(parents=True, exist_ok=True)
        connection = sqlite3.connect(self.path, timeout=3, isolation_level=None)
        try:
            connection.execute("PRAGMA foreign_keys=ON")
            connection.execute("PRAGMA secure_delete=ON")
            if not self._initialized:
                with self._initialize_lock:
                    self._ensure_schema(connection)
            connection.execute("BEGIN IMMEDIATE")
            if now >= self._next_cleanup:
                self._expire(connection, now)
            yield connection
            connection.commit()
        finally:
            connection.close()

    def _ensure_schema(self, connection):
        if self._initialized:
            return
        connection.execute("PRAGMA journal_mode=WAL")
        connection.executescript(_SCHEMA)
        columns = {r[1] for r in connection.execute("PRAGMA table_info(seen)")}
        for column, kind in (
            ("policy", "TEXT NOT NULL DEFAULT ''"),
            ("hint_start", "REAL"),
            ("hint_end", "REAL"),
        ):
            if column not in columns:
                connection.execute(f"ALTER TABLE seen ADD COLUMN {column} {kind}")
        scope_columns = {r[1] for r in connection.execute("PRAGMA table_info(scope)")}
        if "timezone" not in scope_columns:
            connection.execute("ALTER TABLE scope ADD COLUMN timezone TEXT")
        if "rule_version" not in scope_columns:
            connection.execute(
                "ALTER TABLE scope ADD COLUMN rule_version INTEGER NOT NULL DEFAULT 1"
            )
        self._initialized = True

    def _expire(self, db, now):
        db.execute("DELETE FROM seen WHERE expires<=?", (now,))
        db.execute("DELETE FROM exposure WHERE expires<=?", (now,))
        db.execute(
            "DELETE FROM scope WHERE NOT EXISTS (SELECT 1 FROM seen WHERE seen.scope=scope.id) "
            "AND NOT EXISTS (SELECT 1 FROM exposure WHERE exposure.scope=scope.id)"
        )
        self._next_cleanup = now + 60

    def expire(self):
        if self.path.exists():
            with self._transaction(time.time()) as db:
                self._expire(db, time.time())

    @staticmethod
    def _active(db, scope, instant):
        row = db.execute(
            "SELECT at FROM reset WHERE camera=? AND composition=?",
            (scope.camera_id, scope.composition_id),
        ).fetchone()
        return not row or instant > row[0]

    @staticmethod
    def _ensure_scope(db, scope, key, category, zone_name, retention_days):
        db.execute(
            "INSERT INTO scope(id,camera,composition,barrier,category,revision,mapping,source,view,retention,timezone,rule_version) "
            "VALUES(?,?,?,?,?,?,?,?,?,?,?,?) ON CONFLICT(id) DO UPDATE SET timezone=excluded.timezone "
            "WHERE scope.timezone IS NULL AND excluded.timezone IS NOT NULL",
            (
                key,
                scope.camera_id,
                scope.composition_id,
                scope.barrier_id,
                category,
                scope.geometry_revision,
                scope.mapping_revision,
                scope.source_id,
                scope.view_id,
                retention_days,
                zone_name,
                PROFILE_VERSION,
            ),
        )
        previous_days = db.execute("SELECT retention FROM scope WHERE id=?", (key,)).fetchone()[0]
        if retention_days < previous_days:
            db.execute("UPDATE scope SET retention=? WHERE id=?", (retention_days, key))
            db.execute(
                "UPDATE seen SET expires=MIN(expires, instant+?) WHERE scope=?",
                (retention_days * 86400, key),
            )
            db.execute(
                "UPDATE exposure SET expires=MIN(expires, hour*3600+?) WHERE scope=?",
                (retention_days * 86400, key),
            )
        return min(retention_days, previous_days)

    def record_exposure(self, value, zone_name, retention_days, *, now=None):
        if not value.get("qualified") or value.get("location_bins") != ["*"]:
            return
        scope = PassageScope.read(value)
        start, end = value.get("start_at"), value.get("end_at")
        if not (_clock(start) and _clock(end) and 0 < end - start <= 60):
            raise ValueError("Invalid observed interval")
        categories = value.get("categories")
        if (
            not isinstance(categories, list)
            or not 0 < len(categories) <= 64
            or not all(isinstance(c, str) and 0 < len(c) <= 128 for c in categories)
        ):
            raise ValueError("Invalid observed categories")
        now = time.time() if now is None else now
        zone = ZoneInfo(zone_name) if zone_name else timezone.utc
        until = end + retention_days * 86400
        if until <= now or end > now + 2:
            return
        # Whole seconds only. Splitting by UTC minute handles civil boundaries including folds.
        with self._transaction(now) as db:
            if not self._active(db, scope, start):
                return
            for category in set(categories):
                key = scope.key(category, zone_name)
                days = self._ensure_scope(db, scope, key, category, zone_name, retention_days)
                position = math.ceil(start)
                while position < math.floor(end):
                    stop = min(math.floor(end), (position // 60 + 1) * 60)
                    hour = position // 3600
                    day, period, _ = _local_bucket(position, zone)
                    token = (key, hour, day, period)
                    row = db.execute(
                        "SELECT seconds,expires FROM exposure WHERE scope=? AND hour=? AND day=? AND period=?",
                        token,
                    ).fetchone()
                    mask = int.from_bytes(row[0], "little") if row else 0
                    mask |= ((1 << (stop - position)) - 1) << (position % 3600)
                    db.execute(
                        "INSERT OR REPLACE INTO exposure VALUES(?,?,?,?,?,?,?)",
                        (
                            *token,
                            mask.to_bytes((mask.bit_length() + 7) // 8, "little"),
                            mask.bit_count(),
                            hour * 3600 + days * 86400,
                        ),
                    )
                    # A crossing can arrive before this short interval gets flushed.
                    # Promote only the observed UTC seconds, once, in the same transaction.
                    db.execute(
                        "UPDATE seen SET eligible=1 WHERE scope=? AND eligible=0 AND period>=0 "
                        "AND instant>=? AND instant<? AND expires>?",
                        (key, position, stop, now),
                    )
                    position = stop

    def _evaluate(self, db, key, place, instant, civil, zone, cutoff):
        day, period, weekend = _local_bucket(instant, zone)
        cutoff_day = _local_bucket(cutoff, zone)[0]
        # Exclude the current day, protecting both causal ordering and a burst in progress.
        exposure = {
            (d, p): seconds / 3600
            for d, p, seconds in db.execute(
                "SELECT day,period,SUM(n) FROM exposure WHERE scope=? AND day>? AND day<? GROUP BY day,period",
                (key, cutoff_day, day),
            )
        }
        counts = list(
            db.execute(
                "SELECT day,period,place,n FROM counts WHERE scope=? AND day>? AND day<?",
                (key, cutoff_day, day),
            )
        )
        days = {d for d, _ in exposure}
        same_type = {d for d in days if (datetime.fromisoformat(d).weekday() >= 5) == weekend}
        if len(same_type) >= 2 * MIN_DAYS:
            exposure = {k: v for k, v in exposure.items() if k[0] in same_type}
            days = same_type
        # Give a busy day at most one ordinary day's influence, retaining its spatial mix.
        totals = defaultdict(int)
        for d, p, _, n in counts:
            if (d, p) in exposure:
                totals[d] += n
        observed = [
            (d, p, loc, n * min(1.0, DAILY_PASSAGE_CAP / totals[d]))
            for d, p, loc, n in counts
            if (d, p) in exposure
        ]
        result = initial_decision()
        total = sum(n for _, _, _, n in observed)
        hours = sum(exposure.values())
        period_hours = sum(value for (_, p), value in exposure.items() if p == period)
        period_count = sum(n for _, p, _, n in observed if p == period)
        result["support"] = dict(
            days=len(days),
            hours=round(hours, 2),
            passages=round(total, 2),
            period_hours=round(period_hours, 2),
            period_passages=round(period_count, 2),
        )
        if (
            len(totals) < MIN_DAYS
            or len(days) < MIN_DAYS
            or hours < MIN_COMPARABLE_HOURS
            or total < MIN_PASSAGES
        ):
            return result
        result.update(state="ready", mature=True)
        precise = [(d, p, loc, n) for d, p, loc, n in observed if loc]
        n_place = sum(n for _, _, loc, n in precise if loc == place)
        n_precise = sum(n for *_, n in precise)
        result["support"].update(
            location_passages=round(n_place, 2),
            located_passages=round(n_precise, 2),
            location_period_passages=round(
                sum(n for _, p, loc, n in precise if loc == place and p == period), 2
            ),
        )
        spatial = bool(
            place and n_precise >= MIN_PASSAGES and _upper_fraction(n_place, n_precise) < 0.12
        )

        # The time rate compares passages with hours actually observed in this window.
        def time_rare(in_window, all_events):
            exposure_share = period_hours / hours
            upper = _upper_fraction(in_window, all_events)
            return (
                all_events >= MIN_PASSAGES
                and 0 < upper < 1
                and 0 < exposure_share < 1
                and (upper / (1 - upper) < 0.35 * exposure_share / (1 - exposure_share))
            )

        local = datetime.fromtimestamp(instant, zone)
        minutes = (local.hour % PERIOD_HOURS) * 60 + local.minute
        supported_time = bool(
            civil
            and 5 <= minutes < PERIOD_HOURS * 60 - 5
            and period_hours >= MIN_COMPARABLE_HOURS
            and hours - period_hours >= MIN_COMPARABLE_HOURS
            and sum(p == period for _, p in exposure) >= MIN_DAYS
        )
        temporal = supported_time and time_rare(period_count, total)
        joint = bool(
            place
            and supported_time
            and time_rare(
                sum(n for _, p, loc, n in precise if loc == place and p == period), n_place
            )
        )
        if temporal or joint:
            nearby_dates = {d for d, p in exposure if p == period}
            # A valid crossing can be visible while another part of the barrier is hidden.
            # Such positives cannot train a rate, but repeated positives refute a rarity claim.
            for (d,) in db.execute(
                "SELECT DISTINCT day FROM seen WHERE scope=? AND eligible=0 AND period=? AND day>? AND day<?",
                (key, period, cutoff_day, day),
            ):
                if (
                    len(same_type) < 2 * MIN_DAYS
                    or (datetime.fromisoformat(d).weekday() >= 5) == weekend
                ):
                    nearby_dates.add(d)
            nearby = self._nearby_history(db, key, nearby_dates, period, local, place)
            result["support"].update(nearby)
            if nearby["nearby_days"] < MIN_DAYS:
                temporal = joint = False
            else:
                temporal = temporal and nearby["partial_passage_days"] < MIN_DAYS
                joint = joint and nearby["partial_location_days"] < MIN_DAYS
        result.update(
            unusual_location=spatial, unusual_time=temporal, unusual_location_at_time=joint
        )
        result["reasons"] = [
            name
            for name in ("unusual_location", "unusual_time", "unusual_location_at_time")
            if result[name]
        ]
        return result

    @staticmethod
    def _nearby_history(db, key, dates, period, local, place):
        """Require repeated opportunities around this local time within its wider comparison period."""
        masks = {}
        intervals = set()
        for day in dates:
            center = datetime.combine(
                datetime.fromisoformat(day).date(), local.time().replace(microsecond=0)
            )
            # A repeated civil time has two real occurrences. A skipped civil time has none.
            for fold in (0, 1):
                at = int(center.replace(tzinfo=local.tzinfo, fold=fold).timestamp())
                if datetime.fromtimestamp(at, local.tzinfo).replace(tzinfo=None) != center:
                    continue
                start, end = at - NEARBY_RADIUS_SECONDS, at + NEARBY_RADIUS_SECONDS
                intervals.add((day, start, end))
                for hour in range(start // 3600, (end - 1) // 3600 + 1):
                    origin = hour * 3600
                    lo, hi = max(start - origin, 0), min(end - origin, 3600)
                    token = (day, hour)
                    masks[token] = masks.get(token, 0) | (((1 << (hi - lo)) - 1) << lo)
        result = dict(
            nearby_days=0, nearby_hours=0.0, partial_passage_days=0, partial_location_days=0
        )
        if not masks:
            return result
        hours = sorted({hour for _, hour in masks})
        placeholders = ",".join("?" for _ in hours)
        by_day = defaultdict(int)
        for day, hour, bits in db.execute(
            f"SELECT day,hour,seconds FROM exposure WHERE scope=? AND period=? AND hour IN ({placeholders})",
            (key, period, *hours),
        ):
            by_day[day] += (masks.get((day, hour), 0) & int.from_bytes(bits, "little")).bit_count()
        partial, localized = set(), set()
        for day, lo, hi in intervals:
            row = db.execute(
                "SELECT MAX(place=?) FROM seen WHERE scope=? AND eligible=0 AND day=? AND period=? AND instant>=? AND instant<?",
                (place, key, day, period, lo, hi),
            ).fetchone()
            if row[0] is not None:
                partial.add(day)
                if place and row[0]:
                    localized.add(day)
        result.update(
            nearby_days=sum(n >= MIN_NEARBY_SECONDS_PER_DAY for n in by_day.values()),
            nearby_hours=round(sum(by_day.values()) / 3600, 2),
            partial_passage_days=len(partial),
            partial_location_days=len(localized),
        )
        return result

    def decide(self, value, zone_name, retention_days, *, learn=True, now=None):
        scope = PassageScope.read(value)
        category, identifier = value.get("category"), value.get("occurrence_id")
        if not all(isinstance(v, str) and 0 < len(v) <= 256 for v in (category, identifier)):
            raise ValueError("Invalid passage observation")
        zone = ZoneInfo(zone_name) if zone_name else timezone.utc
        now = time.time() if now is None else now
        civil = _clock(value.get("occurred_at"))
        instant = value["occurred_at"] if civil else now
        cutoff = now - retention_days * 86400
        if not cutoff < instant <= now + 2:
            return initial_decision("outside_window")
        key, identifier = (
            scope.key(category, zone_name),
            _digest([scope.camera_id, scope.source_id, identifier]),
        )
        place = (
            value.get("location_bin")
            if value.get("policy") in {"restricted", "permitted"}
            else None
        )
        place = place if isinstance(place, str) and len(place) <= 256 else ""
        with self._transaction(now) as db:
            if not self._active(db, scope, instant if civil else 0):
                return initial_decision("reset")
            if learn:
                retention_days = self._ensure_scope(
                    db, scope, key, category, zone_name, retention_days
                )
                cutoff = now - retention_days * 86400
                if instant <= cutoff:
                    return initial_decision("outside_window")
            prior = db.execute(
                "SELECT decision FROM seen WHERE scope=? AND id=? AND expires>?",
                (key, identifier, now),
            ).fetchone()
            if prior:
                previous = json.loads(prior[0])
                if previous.get("version", 1) < DECISION_VERSION:
                    # Earlier decisions did not verify nearby clock-time coverage.
                    # A retransmission cannot substantiate their temporal conclusions.
                    previous["unusual_time"] = previous["unusual_location_at_time"] = False
                    previous["reasons"] = [
                        r for r in previous["reasons"] if r == "unusual_location"
                    ]
                return previous
            decision = self._evaluate(db, key, place, instant, civil and zone_name, zone, cutoff)
            decision.update(
                window_days=retention_days,
                timezone=zone_name,
                period_hours=PERIOD_HOURS,
                location_resolution=("opening" if place.startswith("opening:") else "section")
                if place
                else "barrier",
            )
            if learn:
                day, period, _ = _local_bucket(instant, zone)
                hint = (
                    value.get("near_opening_id")
                    if civil and value.get("policy") == "ambiguous"
                    else ""
                )
                hint = hint if isinstance(hint, str) and len(hint) <= 256 else ""
                distance, radius = value.get("distance_along_segment_m"), value.get("uncertainty_m")
                limits = (None, None)
                if hint and all(
                    type(v) in (int, float) and 0 <= v < 1e7 for v in (distance, radius)
                ):
                    # Store a broad interval, never a person's position or a trajectory.
                    step = 0.5
                    limits = (
                        step * math.floor(max(0, distance - radius) / step),
                        step * (math.floor((distance + radius) / step) + 1),
                    )
                db.execute(
                    "INSERT INTO seen(scope,id,instant,expires,day,period,place,hint,decision,eligible,policy,hint_start,hint_end) VALUES(?,?,?,?,?,?,?,?,?,0,?,?,?)",
                    (
                        key,
                        identifier,
                        instant,
                        instant + retention_days * 86400,
                        day,
                        period if civil else -1,
                        place,
                        hint,
                        json.dumps(decision, separators=(",", ":")),
                        str(value.get("policy") or ""),
                        *limits,
                    ),
                )
                if civil:
                    hour = int(instant) // 3600
                    coverage = db.execute(
                        "SELECT seconds FROM exposure WHERE scope=? AND hour=? AND day=? AND period=? AND expires>?",
                        (key, hour, day, period, now),
                    ).fetchone()
                    if coverage and int.from_bytes(coverage[0], "little") & (
                        1 << (int(instant) % 3600)
                    ):
                        db.execute(
                            "UPDATE seen SET eligible=1 WHERE scope=? AND id=?", (key, identifier)
                        )
            return decision

    def describe(self, camera, composition, *, current=None, now=None):
        now = time.time() if now is None else now
        with self._transaction(now) as db:
            db.create_function("current_scope", 5, current or (lambda *args: True))
            selected = (camera, composition, now)
            n = db.execute(
                "SELECT count(*) FROM seen JOIN scope ON scope.id=seen.scope "
                "WHERE camera=? AND composition=? AND expires>?",
                selected,
            ).fetchone()[0]
            # Report distinct observed camera seconds across barriers and categories.
            hours = {}
            for t, mask in db.execute(
                "SELECT hour,seconds FROM exposure JOIN scope ON scope.id=exposure.scope "
                "WHERE camera=? AND composition=? AND expires>?",
                selected,
            ):
                hours[t] = hours.get(t, 0) | int.from_bytes(mask, "little")
            suggestions = [
                dict(barrier_id=b, opening_id=h, scope_id=sid, days=days, passages=count)
                for b, h, sid, days, count in db.execute(
                    "SELECT barrier,hint,scope.id,COUNT(DISTINCT day),COUNT(*) FROM seen JOIN scope ON scope.id=seen.scope "
                    "WHERE camera=? AND composition=? AND expires>? AND hint<>'' "
                    "AND current_scope(barrier,revision,mapping,source,view) GROUP BY scope.id,barrier,hint HAVING COUNT(DISTINCT day)>=3 AND COUNT(*)>=6",
                    selected,
                )
            ]
            return dict(
                event_count=n,
                observed_hours=round(sum(m.bit_count() for m in hours.values()) / 3600, 3),
                observed_seconds=sum(m.bit_count() for m in hours.values()),
                geometry_suggestions=suggestions,
            )

    def review(
        self, camera, composition, barrier_id, opening_id, scope_id, *, current=None, now=None
    ):
        now = time.time() if now is None else now
        with self._transaction(now) as db:
            scope = db.execute(
                "SELECT barrier,revision,mapping,source,view,category FROM scope WHERE camera=? AND composition=? AND barrier=? AND id=?",
                (camera, composition, barrier_id, scope_id),
            ).fetchone()
            if not scope or (current and not current(*scope[:5])):
                return None
            days, passages = db.execute(
                "SELECT COUNT(DISTINCT day),COUNT(*) FROM seen WHERE scope=? AND hint=? AND expires>?",
                (scope_id, opening_id, now),
            ).fetchone()
            if days < 3 or passages < 6:
                return None
            bins = [
                {"location_bin": place, "passages": n}
                for place, n in db.execute(
                    "SELECT place,count(*) FROM seen WHERE scope=? AND place<>'' AND period>=0 AND expires>? GROUP BY place ORDER BY place LIMIT 512",
                    (scope_id, now),
                )
            ]
            ambiguous = [
                {"start_m": a, "end_m": b, "passages": n}
                for a, b, n in db.execute(
                    "SELECT hint_start,hint_end,count(*) FROM seen WHERE scope=? AND hint=? AND hint_start IS NOT NULL AND expires>? GROUP BY hint_start,hint_end ORDER BY hint_start LIMIT 512",
                    (scope_id, opening_id, now),
                )
            ]
            return dict(
                scope_id=scope_id,
                barrier_id=barrier_id,
                opening_id=opening_id,
                days=days,
                passages=passages,
                bins=bins,
                ambiguous_bins=ambiguous,
                source_id=scope[3],
                view_id=scope[4],
                category=scope[5],
            )

    def status(
        self, camera, composition, *, current=None, category="person", zone_name=None, now=None
    ):
        if not self.path.exists():
            return {
                "observed": False,
                "recent_passage": False,
                "recent_passage_barrier_ids": [],
                "covered_barrier_ids": [],
                "learning_state": "learning",
            }
        now = time.time() if now is None else now
        zone = ZoneInfo(zone_name) if zone_name else timezone.utc

        def applicable(key, barrier, revision, mapping, source, view):
            if current and not current(barrier, revision, mapping, source, view):
                return False
            scope = PassageScope(composition, camera, source, view, barrier, revision, mapping)
            return scope.key(category, zone_name) == key

        with self._transaction(now) as db:
            db.create_function("current_scope", 6, applicable)
            mask_hour = int(now) // 3600
            covered = set()
            for barrier, hour, mask in db.execute(
                "SELECT barrier,hour,seconds FROM exposure JOIN scope ON scope.id=exposure.scope "
                "WHERE camera=? AND composition=? AND hour BETWEEN ? AND ? AND expires>? AND category=? AND current_scope(scope.id,barrier,revision,mapping,source,view)",
                (camera, composition, mask_hour - 1, mask_hour, now, category),
            ):
                last_second = hour * 3600 + int.from_bytes(mask, "little").bit_length()
                if 0 <= now - last_second <= 30:
                    covered.add(barrier)
            # Maturity changes as days enter and leave the rolling window, even if
            # the last decision belongs to an older, previously mature baseline.
            candidates = db.execute(
                "SELECT id,retention FROM scope WHERE camera=? AND composition=? AND category=? "
                "AND current_scope(id,barrier,revision,mapping,source,view) "
                "AND (SELECT COUNT(DISTINCT day) FROM counts WHERE counts.scope=scope.id)>=?",
                (camera, composition, category, MIN_DAYS),
            )
            ready = any(
                self._evaluate(db, key, "", now, bool(zone_name), zone, now - retention * 86400)[
                    "mature"
                ]
                for key, retention in candidates
            )
            recent_passages = [
                row[0]
                for row in db.execute(
                    "SELECT DISTINCT barrier FROM seen JOIN scope ON scope.id=seen.scope WHERE camera=? AND composition=? AND category=? AND current_scope(scope.id,barrier,revision,mapping,source,view) AND period>=0 AND instant BETWEEN ? AND ? AND expires>? LIMIT 128",
                    (camera, composition, category, now - 30, now, now),
                )
            ]
            return {
                "observed": bool(covered),
                "recent_passage": bool(recent_passages),
                "recent_passage_barrier_ids": sorted(recent_passages),
                "covered_barrier_ids": sorted(covered)[:128],
                "learning_state": "ready" if ready else "learning",
            }

    def erase(self, camera, composition, *, now=None):
        now = time.time() if now is None else now
        with self._transaction(now) as db:
            db.execute("DELETE FROM scope WHERE camera=? AND composition=?", (camera, composition))
            db.execute("INSERT OR REPLACE INTO reset VALUES(?,?,?)", (camera, composition, now))
        return now
