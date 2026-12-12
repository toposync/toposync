import json
import sqlite3

import pytest

from test_passage_profile import BASE, event, expose
from toposync_ext_cameras.passage_profile import DECISION_VERSION, PassageProfileStore
from toposync_ext_cameras.unusual_passage import _add_context


@pytest.mark.parametrize("full_days", [0, 3, 6])
def test_recurring_passages_refute_location_and_time_rarity(tmp_path, full_days):
    store = PassageProfileStore(tmp_path)
    for day in range(6):
        date = BASE + day * 86400
        # Observe the full barrier close enough to 05:15 on distinct days. The actual
        # crossing is sometimes visible only at the gate, beyond that observation window.
        expose(store, date + 4 * 3600, 3600)
        expose(store, date + 5 * 3600, 3600 if day < full_days else 900)
        dawn = date + 5 * 3600 + 900
        store.decide(event(dawn, f"dawn-{day}", location_bin="side"), "UTC", 56, now=dawn)
        noon = date + 12 * 3600
        expose(store, noon, 3600)
        for i in range(60):
            store.decide(event(noon + i, f"noon-{day}-{i}"), "UTC", 56, now=noon + i)
    at = BASE + 6 * 86400 + 5 * 3600 + 900
    candidate = event(at, "today", location_bin="side")
    result = store.decide(candidate, "UTC", 56, now=at)
    assert result["mature"] and not result["reasons"]
    assert result["support"]["location_days"] == 6
    assert result["support"]["nearby_passage_days"] == 6
    assert result["support"]["nearby_location_days"] == 6
    assert result["support"]["passages"] == 360 + full_days
    assert result["support"]["period_passages"] == full_days

    new_gate = store.decide(event(at, "new", location_bin="other"), "UTC", 56, now=at)
    assert new_gate["reasons"] == ["unusual_location"]
    assert new_gate["support"]["location_days"] == 0

    # A v2 replay must not resurrect a disproved warning, even after restart.
    old = {**result, "version": 2, "reasons": ["unusual_location", "unusual_time"]}
    with sqlite3.connect(store.path) as db:
        db.execute(
            "UPDATE seen SET decision=? WHERE instant=? AND place='side'", (json.dumps(old), at)
        )
    replay = PassageProfileStore(tmp_path).decide(candidate, "UTC", 56, now=at + 1)
    assert replay == result and replay["version"] == DECISION_VERSION


def test_genuinely_infrequent_night_uses_physical_counts_in_both_languages(tmp_path):
    store = PassageProfileStore(tmp_path)
    for day in range(6):
        date = BASE + day * 86400
        dawn = date + 5 * 3600
        expose(store, dawn, 3600)
        if day == 0:
            store.decide(event(dawn + 900, "only-night"), "UTC", 56, now=dawn + 900)
        noon = date + 12 * 3600
        expose(store, noon, 3600)
        for i in range(60):
            store.decide(event(noon + i, f"noon-{day}-{i}"), "UTC", 56, now=noon + i)
    at = BASE + 6 * 86400 + 5 * 3600 + 900
    candidate = event(at)
    decision = store.decide(candidate, "UTC", 56, now=at)
    assert decision["reasons"] == ["unusual_time", "unusual_location_at_time"]
    assert decision["support"]["passages"] == 361
    assert type(decision["support"]["period_passages"]) is int
    assert (
        decision["support"]["period_passages"]
        == decision["support"]["location_period_passages"]
        == 1
    )
    text = _add_context(candidate, decision)["notice_translations"]
    assert "houve 1 passagem nesse trecho em 6 horas" in text["pt-BR"]["description"]
    assert "shows 1 passage in this section in 6 observed hours" in text["en"]["description"]


@pytest.mark.parametrize("hour", [0, 6])
def test_a_habit_survives_the_comparison_period_boundary(tmp_path, hour):
    store = PassageProfileStore(tmp_path)
    for day in range(6):
        date = BASE + day * 86400
        near = date + hour * 3600
        # The routine crossing falls just before the new period, under partial coverage.
        before = near - 5 * 60
        store.decide(event(before, f"early-{day}"), "UTC", 56, now=before)
        expose(store, near, 3600)
        noon = date + 12 * 3600
        expose(store, noon, 3600)
        for i in range(18):
            store.decide(event(noon + i, f"{day}-{i}"), "UTC", 56, now=noon + i)
    at = BASE + 6 * 86400 + hour * 3600 + 10 * 60
    result = store.decide(event(at), "UTC", 56, now=at)
    assert result["mature"] and result["reasons"] == []
    assert result["support"]["nearby_location_days"] == 6
    assert result["support"]["period_passages"] == 0


def _legacy_rare_section(store):
    for day in range(6):
        start = BASE + day * 86400
        expose(store, start, 3600)
        for i in range(18):
            store.decide(event(start + i, f"{day}-{i}"), "UTC", 56, now=start + i)
    at = BASE + 6 * 86400
    candidate = event(at, "side", location_bin="side")
    decision = store.decide(candidate, "UTC", 56, now=at)
    assert decision["reasons"] == ["unusual_location"]
    legacy = {**decision, "version": 2}
    with sqlite3.connect(store.path) as db:
        db.execute("UPDATE seen SET decision=? WHERE instant=?", (json.dumps(legacy), at))
    return at, candidate, decision


@pytest.mark.parametrize("reader_first", [True, False])
def test_paused_reader_never_changes_legacy_decision_or_its_window(tmp_path, reader_first):
    store = PassageProfileStore(tmp_path)
    at, candidate, expected = _legacy_rare_section(store)
    for learn in (not reader_first, reader_first):
        actual = store.decide(candidate, "UTC", 56 if learn else 1, learn=learn, now=at + 1)
        assert actual == expected
        with sqlite3.connect(store.path) as db:
            saved = json.loads(
                db.execute("SELECT decision FROM seen WHERE instant=?", (at,)).fetchone()[0]
            )
            assert saved["version"] == (2 if not learn and reader_first else DECISION_VERSION)
            assert db.execute("SELECT retention FROM scope").fetchone()[0] == 56

    # The short-window reader may still retrieve the same persisted decision after a day.
    assert store.decide(candidate, "UTC", 1, learn=False, now=at + 86401) == expected
    store.erase("front", "house", now=at + 86402)
    for learn in (False, True):
        cleared = store.decide(candidate, "UTC", 56, learn=learn, now=at + 86403)
        assert cleared["state"] == "reset" and not cleared["reasons"]


def test_replaying_after_a_retention_increase_cannot_use_history_outside_the_original_window(
    tmp_path,
):
    store = PassageProfileStore(tmp_path)
    at, candidate, expected = _legacy_rare_section(store)
    # Six qualified days exist in the installation; the old decision's original
    # window reached only two of them. A longer retention today must not expand it.
    with sqlite3.connect(store.path) as db:
        db.execute(
            "UPDATE seen SET decision=? WHERE instant=?",
            (json.dumps({**expected, "version": 2, "window_days": 2}), at),
        )
    migrated = store.decide(candidate, "UTC", 90, now=at + 1)
    assert migrated["state"] == "learning" and not migrated["reasons"]
    assert migrated["window_days"] == 2 and migrated["support"]["days"] == 1


def test_migration_uses_only_currently_retained_observations_even_before_cleanup(tmp_path):
    store = PassageProfileStore(tmp_path)
    at, candidate, _ = _legacy_rare_section(store)
    # Materialized count rows can still exist between the expiry and the cleanup
    # cycle. No other reader may use those expired crossings, even during replay.
    with sqlite3.connect(store.path) as db:
        db.execute("UPDATE seen SET expires=? WHERE instant<?", (at + 1, at))
    before_cleanup = store.decide(candidate, "UTC", 1, learn=False, now=at + 2)
    assert before_cleanup["support"]["passages"] == 0 and not before_cleanup["reasons"]
    with sqlite3.connect(store.path) as db:
        assert db.execute("SELECT COUNT(*) FROM seen").fetchone()[0] == 109
        assert (
            json.loads(
                db.execute("SELECT decision FROM seen WHERE instant=?", (at,)).fetchone()[0]
            )["version"]
            == 2
        )

    restarted = PassageProfileStore(tmp_path)
    after_cleanup = restarted.decide(candidate, "UTC", 56, learn=True, now=at + 2)
    assert after_cleanup == before_cleanup
    with sqlite3.connect(store.path) as db:
        assert db.execute("SELECT COUNT(*) FROM seen").fetchone()[0] == 1
