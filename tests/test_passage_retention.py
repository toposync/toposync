import asyncio
import sqlite3
import time
from types import SimpleNamespace

from test_passage_profile import BASE, SCOPE, event, expose
from toposync.runtime.pipelines.runtime import Packet
from toposync.runtime.services import ServiceRegistry
from toposync_ext_cameras.passage_profile import PassageProfileStore
from toposync_ext_cameras.unusual_passage import UnusualPassageRuntime

DAY = 86400


def coverage(store, start, end, days, now):
    store.record_exposure(
        {
            **SCOPE,
            "start_at": start,
            "end_at": end,
            "qualified": True,
            "categories": ["person"],
            "location_bins": ["*"],
        },
        "UTC",
        days,
        now=now,
    )


def deadlines(store):
    with sqlite3.connect(store.path) as db:
        return dict(db.execute("SELECT instant,expires FROM seen"))


def test_retention_increase_preserves_old_deadlines_across_restart_and_replay(tmp_path):
    store = PassageProfileStore(tmp_path)
    early = event(BASE + 2, "early")
    store.decide(early, "UTC", 1, now=BASE + 2)
    coverage(store, BASE, BASE + 10, 1, now=BASE + 10)
    coverage(store, BASE + 5, BASE + 20, 56, now=BASE + 20)
    store.decide(event(BASE + 18, "new"), "UTC", 56, now=BASE + 20)
    assert store.describe("front", "house", now=BASE + 20)["observed_seconds"] == 20
    assert deadlines(store) == {BASE + 2: BASE + 2 + DAY, BASE + 18: BASE + 18 + 56 * DAY}

    after_expiry = BASE + DAY + 60
    store = PassageProfileStore(tmp_path)
    assert store.decide(early, "UTC", 56, now=after_expiry)["state"] == "outside_window"
    coverage(store, BASE, BASE + 20, 56, now=after_expiry)
    remaining = store.describe("front", "house", now=after_expiry)
    assert remaining["observed_seconds"] == 10
    assert remaining["event_count"] == 1
    assert list(deadlines(store)) == [BASE + 18]

    # Exercise the same sustained feed that previously pinned the minimum for 130 hours.
    for hour in (25, 40, 55, 70, 85, 100, 115, 130):
        at = BASE + hour * 3600
        assert store.decide(event(at, str(hour)), "UTC", 56, now=at)["window_days"] == 56
        assert deadlines(store)[at] == at + 56 * DAY


def test_shortening_cleans_existing_records_and_fences_delayed_replays(tmp_path):
    store = PassageProfileStore(tmp_path)
    early = event(BASE, "early")
    store.decide(early, "UTC", 56, now=BASE)
    coverage(store, BASE, BASE + 10, 56, now=BASE + 10)
    now = BASE + 5 * DAY
    store.decide(event(now, "ordinary"), "UTC", 1, now=now)
    assert deadlines(store) == {now: now + DAY}
    assert store.describe("front", "house", now=now)["observed_seconds"] == 0
    store.decide(event(now + 10, "long"), "UTC", 56, now=now + 10)
    coverage(store, BASE, BASE + 10, 56, now=now + 11)
    assert store.decide(early, "UTC", 56, now=now + 11)["state"] == "outside_window"
    assert store.describe("front", "house", now=now + 11)["observed_seconds"] == 0


def test_live_runtime_writers_share_shortest_retention_until_reconfiguration(tmp_path):
    class ConfigStore:
        paths = SimpleNamespace(data_dir=tmp_path)

        async def get_settings(self):
            return SimpleNamespace(core={"timezone": "UTC"})

    services = ServiceRegistry()
    validator = "composition_evidence.validate.cameras_line_crossing"
    services.register(validator, lambda evidence: True)
    dependencies = SimpleNamespace(config_store=ConfigStore(), services=services)
    automatic = UnusualPassageRuntime({}, dependencies)
    short = UnusualPassageRuntime({"retention_days": 1}, dependencies)
    paused = UnusualPassageRuntime({"learning_enabled": False, "retention_days": 1}, dependencies)
    replacement = UnusualPassageRuntime({"retention_days": 80}, dependencies)
    now = int(time.time()) - 10

    async def process(runtime, index, category="person"):
        packet = Packet.create(
            stream_id="passage",
            payload={
                "line_crossing": event(now + index, str(index), category=category),
                "composition_evidence": {
                    "validator": validator,
                    "composition_id": "house",
                    "element_id": "wall",
                    "revision": "r1",
                    "camera_id": "front",
                    "source_id": "main",
                    "calibrated_view_id": "fixed",
                    "map_revision": "r",
                },
            },
        )
        output = await runtime.process_packet(packet, None)
        return output[0].payload["unusual_passage"] if output else None

    async def run():
        assert (await process(automatic, 1))["window_days"] == 56
        assert (await process(short, 2))["window_days"] == 1
        assert (await process(automatic, 3))["window_days"] == 1
        assert (await process(automatic, 4, "cat"))["window_days"] == 56
        await short.shutdown()
        await process(paused, 5)
        assert (await process(replacement, 6))["window_days"] == 56
        await automatic.shutdown()
        assert (await process(replacement, 7))["window_days"] == 80
        # A cancelled worker trying to write after retirement must not re-register.
        assert await process(short, 8) is None
        assert (await process(replacement, 9))["window_days"] == 80
        await replacement.shutdown()

    asyncio.run(run())
    persisted = deadlines(PassageProfileStore(tmp_path))
    assert [(persisted[now + i] - now - i) / DAY for i in (1, 2, 3, 4, 6, 7, 9)] == [
        1,
        1,
        1,
        56,
        56,
        80,
        80,
    ]
    assert now + 5 not in persisted and now + 8 not in persisted


def test_legacy_hour_bucket_upgrades_without_renewing_its_retention(tmp_path):
    store = PassageProfileStore(tmp_path)
    store.decide(event(BASE + 2, "earlier"), "UTC", 1, now=BASE + 2)
    coverage(store, BASE, BASE + 10, 1, now=BASE + 10)
    with sqlite3.connect(store.path) as db:
        db.execute("ALTER TABLE exposure RENAME TO new_exposure")
        db.execute(
            "CREATE TABLE exposure(scope TEXT, hour INTEGER, day TEXT, period INTEGER, seconds BLOB, n INTEGER,"
            " expires REAL, PRIMARY KEY(scope,hour,day,period))"
        )
        db.execute("INSERT INTO exposure SELECT * FROM new_exposure")
        db.execute("DROP TABLE new_exposure")
        db.execute("DROP TABLE retention_limit")
    store = PassageProfileStore(tmp_path)
    coverage(store, BASE + 5, BASE + 20, 56, now=BASE + 20)
    assert store.describe("front", "house", now=BASE + 21)["observed_seconds"] == 20
    after_expiry = BASE + 2 * DAY
    coverage(store, BASE, BASE + 20, 56, now=after_expiry)
    assert store.describe("front", "house", now=after_expiry)["observed_seconds"] == 10
    assert (
        store.decide(event(BASE + 2, "earlier"), "UTC", 56, now=after_expiry)["state"]
        == "outside_window"
    )


def test_reconfigured_flow_reaches_maturity_and_erases_its_replay_fences(tmp_path):
    store = PassageProfileStore(tmp_path)
    store.decide(event(BASE, "short"), "UTC", 1, now=BASE)
    for day in range(5):
        start = BASE + day * DAY + 3600
        expose(store, start, 3600)
        for index in range(8):
            at = start + 60 + index
            store.decide(event(at, f"{day}-{index}"), "UTC", 56, now=at)
    current = BASE + 5 * DAY + 3600
    decision = store.decide(event(current), "UTC", 56, now=current)
    assert decision["mature"] and decision["support"]["days"] == 5
    assert decision["support"]["hours"] == 5

    # Erasure must also remove replay limits once all observations for a scope have expired.
    empty = current + 57 * DAY
    assert store.describe("front", "house", now=empty)["event_count"] == 0
    with sqlite3.connect(store.path) as db:
        assert db.execute("SELECT count(*) FROM retention_limit").fetchone()[0] > 0
    store.erase("front", "house", now=empty)
    with sqlite3.connect(store.path) as db:
        assert db.execute("SELECT count(*) FROM retention_limit").fetchone()[0] == 0
