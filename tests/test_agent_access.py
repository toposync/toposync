from __future__ import annotations

from collections.abc import Iterator
from concurrent.futures import ThreadPoolExecutor
from contextlib import closing
from hashlib import sha256
from pathlib import Path
import sqlite3
from threading import Barrier
from uuid import UUID, uuid4

from fastapi.testclient import TestClient
import pytest

from test_auth_ingress import _create_ingress_client
from test_auth_local import _create_client, _setup_owner
from toposync.runtime import auth


AGENTS = "/api/access/agents"
REQUEST = {"label": "Office assistant", "base_url": "http://192.168.1.5:8000"}


@pytest.fixture
def owner(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Iterator[TestClient]:
    with _create_client(tmp_path, monkeypatch) as client:
        _setup_owner(client)
        yield client


@pytest.fixture
def database(owner: TestClient, tmp_path: Path) -> Iterator[sqlite3.Connection]:
    with closing(sqlite3.connect(tmp_path / "data" / "auth" / "auth.sqlite3")) as connection:
        yield connection


def _issue(client: TestClient, **options) -> dict:
    response = client.post(AGENTS, json={**REQUEST, **options})
    assert response.status_code == 200
    assert response.headers["content-type"].startswith("application/json")
    assert "no-store" in response.headers["cache-control"]
    kit = response.json()
    reference = UUID(kit["id"])
    assert reference.version == 4 and kit["id"] == reference.hex
    if "request_id" in options:
        assert str(reference) == options["request_id"]
    assert response.headers["X-Toposync-Kit-Id"] == reference.hex
    assert response.headers["content-disposition"] == (
        f'attachment; filename="toposync-agent-{reference.hex}.json"'
    )
    return kit


def _bearer(kit: dict) -> dict[str, str]:
    return {"Authorization": f"Bearer {kit['token']}"}


def test_lost_download_can_be_identified_and_revoked_but_never_reissued(owner: TestClient) -> None:
    reference = uuid4()
    request = {**REQUEST, "request_id": str(reference)}
    # The client loses the response after commit and knows only its original reference.
    assert owner.post(AGENTS, json=request).status_code == 200
    (entry,) = owner.get(AGENTS).json()["agents"]
    assert entry["id"] == reference.hex and entry["last_used_at"] is None
    headers = {"Authorization": f"Bearer {reference.hex}"}
    assert owner.get("/api/compositions", headers=headers).status_code == 401

    duplicate = owner.post(AGENTS, json=request)
    altered = owner.post(AGENTS, json={**request, "label": "Other", "sensitive": True})
    assert owner.get(AGENTS).json()["agents"] == [entry]
    assert owner.delete(f"{AGENTS}/{reference.hex}").status_code == 200
    revoked = owner.post(AGENTS, json=request)
    assert owner.get(AGENTS).json()["agents"] == []
    for conflict in (duplicate, altered, revoked):
        assert conflict.status_code == 409
        assert "content-disposition" not in conflict.headers
        assert conflict.json().keys() == {"detail"}
        assert auth.AGENT_TOKEN_PREFIX not in conflict.text
    assert duplicate.json() == altered.json() == revoked.json()


def test_same_request_in_two_servers_creates_one_kit(
    owner: TestClient, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, database: sqlite3.Connection
) -> None:
    # Two application lifespans must coordinate through the database.
    reference = uuid4()
    start = Barrier(2, timeout=10)

    def issue(client: TestClient):
        start.wait()
        return client.post(AGENTS, json={**REQUEST, "request_id": str(reference)})

    with _create_client(tmp_path, monkeypatch) as other:
        login = other.post("/api/auth/login", json={"username": "owner", "password": "password123"})
        assert login.status_code == 200
        with ThreadPoolExecutor(max_workers=2) as workers:
            responses = list(workers.map(issue, [owner, other]))
    success, conflict = sorted(responses, key=lambda response: response.status_code)
    assert (success.status_code, conflict.status_code) == (200, 409)
    assert success.headers["X-Toposync-Kit-Id"] == success.json()["id"] == reference.hex
    assert "content-disposition" not in conflict.headers
    assert success.json()["token"] not in conflict.text
    assert owner.get("/api/compositions", headers=_bearer(success.json())).status_code == 200
    ((user_id,),) = database.execute("SELECT id FROM auth_user WHERE role='service'").fetchall()
    assert user_id.removeprefix(auth.AGENT_USER_PREFIX) != reference.hex
    assert database.execute("SELECT id, user_id FROM auth_service_token").fetchall() == [
        (reference.hex, user_id)
    ]
    assert database.execute("SELECT DISTINCT user_id FROM auth_grant").fetchall() == [(user_id,)]


def test_unrelated_insert_failure_rolls_back_identity_and_grants(
    owner: TestClient, database: sqlite3.Connection
) -> None:
    reference = str(uuid4())
    database.execute("""
        CREATE TRIGGER reject_insert BEFORE INSERT ON auth_service_token
        BEGIN SELECT RAISE(ABORT, 'simulated storage failure'); END
    """)
    with pytest.raises(sqlite3.IntegrityError, match="simulated storage failure"):
        owner.post(AGENTS, json={**REQUEST, "request_id": reference})
    assert database.execute("SELECT role FROM auth_user").fetchall() == [("owner",)]
    assert database.execute("SELECT count(*) FROM auth_grant").fetchone() == (0,)
    assert database.execute("SELECT count(*) FROM auth_service_token").fetchone() == (0,)
    database.execute("DROP TRIGGER reject_insert")
    _issue(owner, request_id=reference)


def test_request_id_must_be_canonical_version_four_text(owner: TestClient) -> None:
    reference = "12345678-1234-4234-a234-1234567890ab"
    for invalid in (
        None,
        "",
        42,
        reference.upper(),
        reference.replace("-", ""),
        reference.replace("-4234-", "-7234-"),
        reference.replace("-a234-", "-1234-"),
        "{" + reference + "}",
        " " + reference,
    ):
        response = owner.post(AGENTS, json={**REQUEST, "request_id": invalid})
        assert response.status_code == 422
    assert owner.get(AGENTS).json()["agents"] == []


def test_kit_is_the_only_copy_of_the_secret(
    owner: TestClient, database: sqlite3.Connection
) -> None:
    base_url = "https://example.com/prefix"
    kit = _issue(owner, base_url=base_url)
    assert kit["format"] == "toposync-agent/v1"
    assert kit["scopes"] == ["read"]
    assert kit["base_url"] == base_url
    assert kit["catalog_url"] == f"{base_url}/api/catalog"
    assert kit["token"] and kit["token"] not in str(kit["instructions"])
    assert "Authorization: Bearer" in " ".join(kit["instructions"])

    digest = sha256(kit["token"].encode()).hexdigest()
    assert database.execute(
        "SELECT token_hash FROM auth_service_token WHERE id = ?", (kit["id"],)
    ).fetchone() == ("agent-v1$" + digest,)
    assert all(kit["token"] not in line for line in database.iterdump())

    listing = owner.get(AGENTS)
    assert kit["token"] not in listing.text and digest not in listing.text
    (agent,) = listing.json()["agents"]
    assert agent["id"] == kit["id"] and agent["label"] == REQUEST["label"]
    assert agent["images"] is False and agent["sensitive"] is False
    assert agent["expires_at"] == kit["expires_at"] == agent["created_at"] + 30 * 86400
    assert agent["last_used_at"] is None
    assert [user["username"] for user in owner.get("/api/access/users").json()["users"]] == [
        "owner"
    ]
    owner.cookies.clear()
    assert owner.get("/api/compositions", headers=_bearer(kit)).status_code == 200
    assert owner.get("/api/compositions").status_code == 401


def test_equal_labels_do_not_share_permissions_or_revocation(
    owner: TestClient, monkeypatch: pytest.MonkeyPatch
) -> None:
    with monkeypatch.context() as clock:
        now = auth._now()
        clock.setattr(auth, "_now", lambda: now)
        images = _issue(owner, images=True, request_id="12345678-0002-4000-8000-000000000000")
        sensitive = _issue(owner, sensitive=True, request_id="12345678-0001-4000-8000-000000000000")
    assert images["id"] != sensitive["id"] and images["token"] != sensitive["token"]
    assert set(images["scopes"]) == {"read", "images"}
    assert set(sensitive["scopes"]) == {"read", "sensitive"}
    # Keep the owner cookie to prove the bearer is authoritative even after revocation.
    assert owner.get("/api/settings", headers=_bearer(images)).status_code == 403
    assert owner.get("/api/settings", headers=_bearer(sensitive)).status_code == 200
    entries = {entry["id"]: entry for entry in owner.get(AGENTS).json()["agents"]}
    assert list(entries) == [sensitive["id"], images["id"]]
    assert entries[images["id"]]["images"] and not entries[images["id"]]["sensitive"]
    assert entries[sensitive["id"]]["sensitive"] and not entries[sensitive["id"]]["images"]
    assert entries[sensitive["id"]]["last_used_at"] >= entries[sensitive["id"]]["created_at"]
    assert owner.delete(f"{AGENTS}/{sensitive['id']}").status_code == 200
    assert owner.get("/api/compositions", headers=_bearer(sensitive)).status_code == 401
    assert owner.get("/api/compositions", headers=_bearer(images)).status_code == 200
    assert [entry["id"] for entry in owner.get(AGENTS).json()["agents"]] == [images["id"]]


def test_expired_agent_stays_manageable(owner: TestClient, monkeypatch: pytest.MonkeyPatch) -> None:
    kit = _issue(owner, ttl_days=1)
    assert owner.get("/api/compositions", headers=_bearer(kit)).status_code == 200
    with monkeypatch.context() as clock:
        clock.setattr(auth, "_now", lambda: kit["expires_at"])
        assert owner.get("/api/compositions", headers=_bearer(kit)).status_code == 401
        (expired,) = owner.get(AGENTS).json()["agents"]
        assert expired["expires_at"] == expired["created_at"] + 86400
        assert owner.delete(f"{AGENTS}/{kit['id']}").status_code == 200


def test_even_sensitive_access_is_read_only_and_cannot_create_sessions(owner: TestClient) -> None:
    kit = _issue(owner, images=True, sensitive=True)
    headers = _bearer(kit)
    for path in (AGENTS, "/api/access/users", "/api/system/paths"):
        assert owner.get(path, headers=headers).status_code == 403
    for path in ("/api/auth/embed/start", "/api/auth/pair/start", "/api/auth/home-assistant/token"):
        assert owner.post(path, headers=headers, json={}).status_code == 403
    assert owner.post(AGENTS, headers=headers, json=REQUEST).status_code == 403
    assert owner.delete(f"{AGENTS}/{kit['id']}", headers=headers).status_code == 403
    assert (
        owner.patch("/api/settings/timezone", headers=headers, json={"timezone": "UTC"}).status_code
        == 403
    )
    assert owner.put("/api/settings", headers=headers, json={}).status_code == 403
    assert owner.get("/api/settings", headers=headers).status_code == 200


def test_management_requires_local_owner(owner: TestClient) -> None:
    kit = _issue(owner)
    credentials = {"username": "operator", "password": "example-password"}
    assert owner.post("/api/access/users", json={**credentials, "role": "admin"}).status_code == 200
    owner.cookies.clear()
    assert owner.get(AGENTS).status_code == 401
    assert owner.post("/api/auth/login", json=credentials).status_code == 200
    assert owner.get(AGENTS).status_code == 403
    assert owner.post(AGENTS, json=REQUEST).status_code == 403
    assert owner.delete(f"{AGENTS}/{kit['id']}").status_code == 403


def test_agent_is_not_a_pairable_or_editable_user(owner: TestClient) -> None:
    kit = _issue(owner)
    session = owner.app.state.auth.store.get_service_token_session(kit["token"])
    assert session is not None
    user = f"/api/access/users/{session.user.id}"
    assert owner.post(f"{user}/pair/start", json={}).status_code == 404
    assert owner.patch(user, json={"role": "admin"}).status_code == 404
    assert owner.get(f"{user}/service-tokens").status_code == 404
    grant = {"action": "core:settings:read", "resource_type": "core:global", "include": ["*"]}
    assert owner.post(f"{user}/grants", json=grant).status_code == 404
    assert owner.delete(user).status_code == 404
    assert owner.get("/api/settings", headers=_bearer(kit)).status_code == 403
    assert owner.get("/api/compositions", headers=_bearer(kit)).status_code == 200


def test_reject_invalid_kit_before_issuing_credentials(owner: TestClient) -> None:
    for base_url in (
        "http://example.com",
        "http://8.8.8.8",
        "https://user:password@example.com",
        "https://example.com/?session=private",
        "https://example.com/#fragment",
        "https://example.com/api/hassio_ingress/session",
        "file:///tmp",
    ):
        response = owner.post(AGENTS, json={**REQUEST, "base_url": base_url})
        assert response.status_code in {400, 422}
    for options in (
        {"ttl_days": 0},
        {"ttl_days": 366},
        {"label": "   "},
        {"label": "a" * 81},
        {"images": "true"},
        {"sensitive": 1},
        {"role": "owner"},
    ):
        response = owner.post(AGENTS, json={**REQUEST, **options})
        assert response.status_code in {400, 422}
    assert owner.get(AGENTS).json()["agents"] == []


@pytest.mark.parametrize("mode", ["bypass", "ingress", "hybrid"])
def test_bypass_and_forwarded_owner_cannot_issue_agent_tokens(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, mode: str
) -> None:
    with _create_ingress_client(tmp_path, monkeypatch, mode=mode) as client:
        forwarded = {"x-remote-user-id": "home-assistant-owner"}
        response = client.post(AGENTS, headers=forwarded, json=REQUEST)
        assert response.status_code == 403


@pytest.mark.parametrize("mode", ["bypass", "ingress"])
def test_switching_auth_mode_does_not_elevate_a_previous_kit(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, mode: str
) -> None:
    with _create_client(tmp_path, monkeypatch) as client:
        _setup_owner(client)
        kit = _issue(client)
    with _create_ingress_client(tmp_path, monkeypatch, mode=mode) as client:
        headers = {**_bearer(kit), "x-remote-user-id": "home-assistant-owner"}
        assert client.get("/api/settings", headers=headers).status_code in {401, 403}


def test_hybrid_mode_uses_the_explicit_agent_identity(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    with _create_client(tmp_path, monkeypatch) as client:
        _setup_owner(client)
    with _create_ingress_client(tmp_path, monkeypatch, mode="hybrid") as client:
        login = client.post(
            "/api/auth/login", json={"username": "owner", "password": "password123"}
        )
        assert login.status_code == 200
        kit = _issue(client)
        headers = {**_bearer(kit), "x-remote-user-id": "home-assistant-owner"}
        assert client.get("/api/compositions", headers=headers).status_code == 200
        assert client.get("/api/settings", headers=headers).status_code == 403
        assert client.delete(f"{AGENTS}/{kit['id']}").status_code == 200
        assert client.get("/api/compositions", headers=headers).status_code == 401
