"""The previous service-token reader must not authenticate an agent kit."""

from hashlib import sha256
from pathlib import Path
import sqlite3

import pytest

from toposync.runtime.auth import AuthStore


def _issue(store: AuthStore, label: str):
    return store.issue_agent_token(label=label, ttl_s=3600, grants={})


def _legacy_digest(token: str) -> str:
    return sha256(token.encode()).hexdigest()


def test_rollback_isolates_agents_but_keeps_other_identities(tmp_path: Path, caplog):
    database = tmp_path / "auth.sqlite3"
    store = AuthStore(database)
    owner = store.bootstrap_owner(username="owner", display_name="Owner", password="test-owner")
    service = store.get_or_create_service_user(username="ordinary", display_name="Integration")
    regular, regular_info = store.issue_service_token(user_id=service.id, label="regular")
    current, current_info = _issue(store, "current")
    old, old_info = _issue(store, "experimental")
    revoked, revoked_info = _issue(store, "revoked")
    assert store.revoke_agent_token(revoked_info.id)
    with sqlite3.connect(database) as connection:
        connection.execute(
            "UPDATE auth_service_token SET token_hash = ? WHERE id = ?",
            (_legacy_digest(old), old_info.id),
        )
        # Same lookup key and enabled-token condition as the pre-agent reader.
        lookup = "SELECT id FROM auth_service_token WHERE token_hash = ? AND revoked_at IS NULL"
        assert connection.execute(lookup, (_legacy_digest(current),)).fetchone() is None
        assert connection.execute(lookup, (_legacy_digest(regular),)).fetchone() == (
            regular_info.id,
        )

    upgraded = AuthStore(database)
    assert "Revoked 1 obsolete agent kits" in caplog.text
    with sqlite3.connect(database) as connection:
        assert connection.execute(lookup, (_legacy_digest(old),)).fetchone() is None
        before = connection.execute(
            "SELECT id, revoked_at FROM auth_service_token ORDER BY id"
        ).fetchall()
    caplog.clear()
    restarted = AuthStore(database)
    assert "obsolete agent kits" not in caplog.text
    with sqlite3.connect(database) as connection:
        assert (
            connection.execute(
                "SELECT id, revoked_at FROM auth_service_token ORDER BY id"
            ).fetchall()
            == before
        )
    for reader in (upgraded, restarted):
        assert reader.verify_credentials("owner", "test-owner").id == owner.id
        assert reader.get_service_token_session(regular).user.id == service.id
        assert reader.get_service_token_session(current).token_id == current_info.id
        assert reader.get_service_token_session(old) is None
        assert reader.get_service_token_session(revoked) is None
        assert [item["id"] for item in reader.list_agent_tokens()] == [current_info.id]


def test_interrupted_upgrade_is_atomic_and_can_be_repeated(tmp_path: Path):
    database = tmp_path / "auth.sqlite3"
    store = AuthStore(database)
    with sqlite3.connect(database) as connection:
        entries = [_issue(store, name) for name in ("one", "two")]
        connection.executemany(
            "UPDATE auth_service_token SET token_hash = ? WHERE id = ?",
            [(_legacy_digest(token), info.id) for token, info in entries],
        )
        connection.execute("""
            CREATE TRIGGER interrupt_upgrade BEFORE UPDATE OF revoked_at ON auth_service_token
            WHEN (SELECT count(*) FROM auth_service_token WHERE revoked_at IS NOT NULL) = 1
            BEGIN SELECT RAISE(ABORT, 'interrupted upgrade'); END
        """)
    with pytest.raises(sqlite3.IntegrityError, match="interrupted upgrade"):
        AuthStore(database)
    assert len(store.list_agent_tokens()) == 2
    with sqlite3.connect(database) as connection:
        connection.execute("DROP TRIGGER interrupt_upgrade")
    assert AuthStore(database).list_agent_tokens() == []


def test_mismatched_identity_rejected_before_recording_use(tmp_path: Path):
    database = tmp_path / "auth.sqlite3"
    store = AuthStore(database)
    service = store.get_or_create_service_user(username="ordinary", display_name="Integration")
    agent, info = _issue(store, "agent")
    ordinary, other = store.issue_service_token(user_id=service.id, label="ordinary")
    with sqlite3.connect(database) as connection:
        connection.executemany(
            "UPDATE auth_service_token SET user_id = ?, last_used_at = 0 WHERE id = ?",
            [(info.user_id, other.id), (service.id, info.id)],
        )
    assert store.get_service_token_session(agent) is None
    assert store.get_service_token_session(ordinary) is None
    with sqlite3.connect(database) as connection:
        assert connection.execute(
            "SELECT sum(last_used_at) FROM auth_service_token"
        ).fetchone() == (0,)


def test_previous_reader_never_finds_v2_and_restart_keeps_both_versions(tmp_path):
    from toposync.runtime.auth import AGENT_ACTION, AGENT_RESOURCE

    database = tmp_path / "auth.sqlite3"
    store = AuthStore(database)
    basic, basic_info = _issue(store, "legacy")
    token, info = store.issue_agent_token(
        label="operator", ttl_s=3600,
        grants={(AGENT_ACTION, AGENT_RESOURCE): ["v2", "read", "operate"]},
    )
    with sqlite3.connect(database) as connection:
        lookup = "SELECT id FROM auth_service_token WHERE token_hash = ? AND revoked_at IS NULL"
        assert connection.execute(lookup, ("agent-v1$" + _legacy_digest(token),)).fetchone() is None
        assert connection.execute(lookup, ("agent-v1$" + _legacy_digest(basic),)).fetchone() == (basic_info.id,)
    reopened = AuthStore(database)
    assert reopened.get_service_token_session(basic).token_id == basic_info.id
    assert reopened.get_service_token_session(token).token_id == info.id
