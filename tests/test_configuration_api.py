from datetime import datetime, timedelta
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

from toposync import app
from toposync.extensions import manager
from toposync.runtime import config_store, extension_management
from toposync.runtime.config_store import (
    ConfigRevisionConflictError,
    ConfigUnavailableError,
)
from toposync.runtime.pipelines.distributed.processing_server import create_processing_app


DIAGNOSTICS = "/api/settings/diagnostics"
INVALID = b'{"secret-marker":'


@pytest.fixture
def config_path(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    monkeypatch.setenv("TOPOSYNC_DATA_DIR", str(tmp_path))
    monkeypatch.setenv("TOPOSYNC_NO_FRONTEND", "1")
    monkeypatch.setenv("TOPOSYNC_EXTENSION_AUTO_INSTALL_ON_STARTUP", "0")
    monkeypatch.setenv("TOPOSYNC_AUTH_MODE", "bypass")
    monkeypatch.delenv("TOPOSYNC_PROCESSING_USERNAME", raising=False)
    monkeypatch.delenv("TOPOSYNC_PROCESSING_PASSWORD", raising=False)
    monkeypatch.setattr(manager, "_iter_entry_points", lambda _group: [])
    return tmp_path / "config.json"


@pytest.mark.parametrize("factory", [app.create_app, create_processing_app])
def test_invalid_configuration_aborts_startup_until_input_is_restored(
    config_path, factory, monkeypatch
):
    if factory is create_processing_app:
        monkeypatch.setenv("TOPOSYNC_ROLE", "processing")
    config_path.write_bytes(INVALID)
    with pytest.raises(ConfigUnavailableError) as error:
        with TestClient(factory()):
            pytest.fail("Startup continued without a confirmed configuration")
    assert "secret-marker" not in str(error.value)
    assert config_path.read_bytes() == INVALID

    restored = b'{"settings":{"core":{"timezone":"UTC"}}}'
    config_path.write_bytes(restored)
    with TestClient(factory()) as client:
        store = client.app.state.config_store
        assert not store.degraded
        assert client.portal.call(store.get_settings).core["timezone"] == "UTC"
    assert config_path.read_bytes() == restored


def test_configuration_diagnostics_respect_settings_access(config_path, monkeypatch):
    monkeypatch.setenv("TOPOSYNC_AUTH_MODE", "enforced")
    with TestClient(app.create_app()) as client:
        assert (
            client.post(
                "/api/auth/setup",
                json={
                    "username": "owner",
                    "password": "password123",
                    "display_name": "Owner",
                },
            ).status_code
            == 200
        )
        member = {"username": "reader", "password": "password123"}
        assert (
            client.post(
                "/api/access/users",
                json={
                    **member,
                    "display_name": "Reader",
                    "role": "member",
                },
            ).status_code
            == 200
        )
        response = client.get(DIAGNOSTICS)
        assert response.status_code == 200
        assert "no-store" in response.headers["cache-control"]
        confirmed = response.json()["last_confirmed_at"]
        assert datetime.fromisoformat(confirmed.replace("Z", "+00:00")).utcoffset() == timedelta(0)
        assert response.json() == {
            "state": "ok",
            "can_manage": True,
            "last_confirmed_at": confirmed,
        }

        original = config_path.read_bytes()
        config_path.write_bytes(INVALID)
        assert client.get(DIAGNOSTICS).json() == {
            "state": "degraded",
            "can_manage": True,
            "last_confirmed_at": confirmed,
        }
        client.cookies.clear()
        assert client.get(DIAGNOSTICS).status_code == 401
        assert client.post("/api/auth/login", json=member).status_code == 200
        assert client.get("/api/settings").status_code == 403
        response = client.get(DIAGNOSTICS)
        assert response.status_code == 200
        assert "no-store" in response.headers["cache-control"]
        assert response.json() == {
            "state": "degraded",
            "can_manage": False,
            "last_confirmed_at": None,
        }
        config_path.write_bytes(original)
        assert client.get(DIAGNOSTICS).json() == {
            "state": "ok",
            "can_manage": False,
            "last_confirmed_at": None,
        }


def assert_unavailable(response):
    assert response.status_code == 503
    assert response.json() == {"detail": {"error": "config_unavailable"}}
    assert response.headers["X-Toposync-Configuration"] == "degraded"
    assert "no-store" in response.headers["cache-control"]


def test_degraded_configuration_rejects_writes_and_recovers(config_path):
    with TestClient(app.create_app()) as client:
        original = config_path.read_bytes()
        previous = client.get("/api/compositions").json()
        config_path.write_bytes(INVALID)
        assert_unavailable(client.post("/api/compositions", json={"name": "Ignored"}))
        assert_unavailable(client.put("/api/settings", json={"core": {"timezone": "UTC"}}))
        assert client.get("/api/compositions").json() == previous
        assert config_path.read_bytes() == INVALID
        config_path.write_bytes(original)
        assert client.get(DIAGNOSTICS).json()["state"] == "ok"
        assert client.post("/api/compositions", json={"name": "Saved"}).status_code == 200


def test_degraded_processing_server_does_not_replace_settings(config_path, monkeypatch):
    monkeypatch.setenv("TOPOSYNC_ROLE", "processing")
    with TestClient(create_processing_app()) as client:
        config_path.write_bytes(INVALID)
        response = client.post(
            "/api/processing/config", json={"settings": {"core": {"timezone": "UTC"}}}
        )
        assert_unavailable(response)
        assert config_path.read_bytes() == INVALID


@pytest.mark.parametrize(
    "error, status, code",
    [
        (ConfigRevisionConflictError(), 409, "config_revision_conflict"),
        (PermissionError("secret-marker"), 503, "config_write_failed"),
    ],
)
def test_write_errors_are_distinct_from_degraded_reads(
    config_path, monkeypatch, error, status, code
):
    def fail_write(*args, **kwargs):
        raise error

    with TestClient(app.create_app()) as client:
        monkeypatch.setattr(config_store, "_atomic_write_json", fail_write)
        response = client.put("/api/settings", json={})
        assert response.status_code == status
        assert response.json() == {"detail": {"error": code}}
        assert "X-Toposync-Configuration" not in response.headers
        assert client.get(DIAGNOSTICS).json()["state"] == "ok"


def test_degraded_configuration_blocks_package_changes_before_pip(config_path, monkeypatch):
    async def unexpected_pip(*args, **kwargs):
        pytest.fail("Package changes must not start while configuration is unavailable")

    monkeypatch.setattr(extension_management, "run_pip_install", unexpected_pip)
    monkeypatch.setattr(extension_management, "run_pip_uninstall", unexpected_pip)
    monkeypatch.setattr(extension_management, "_installed_distribution_version", lambda _: None)
    with TestClient(app.create_app()) as client:
        settings = {
            "core": {
                "extension_management": {
                    "desired": [
                        {
                            "extension_id": "com.test.extra",
                            "package": "toposync-ext-extra",
                            "pip_spec": "toposync-ext-extra",
                        }
                    ]
                }
            }
        }
        assert client.put("/api/settings", json=settings).status_code == 200
        config_path.write_bytes(INVALID)
        assert_unavailable(
            client.post("/api/extensions/manage/install", json={"pip_spec": "toposync-ext-extra"})
        )
        assert_unavailable(
            client.post("/api/extensions/manage/recommended/com.toposync.cameras/install")
        )
        assert_unavailable(client.delete("/api/extensions/manage/com.test.extra"))
        with pytest.raises(ConfigUnavailableError):
            client.portal.call(
                extension_management.ensure_desired_extensions_installed,
                client.app.state.config_store,
            )
        assert config_path.read_bytes() == INVALID
