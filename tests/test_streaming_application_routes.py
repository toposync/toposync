from __future__ import annotations

import asyncio
from pathlib import Path
from unittest.mock import AsyncMock

import pytest

from test_streaming_models import _create_client, _RunningEngineManagerStub
from toposync.runtime.config_store import ConfigStore, ProcessingServer
from toposync_ext_streaming.api import routes
from toposync_ext_streaming.streaming.engine_manager import MediaMtxPortResolutionError


class Engine(_RunningEngineManagerStub):
    def __init__(self, root: Path) -> None:
        super().__init__(data_dir=root)
        self.blocked = False
        self.calls = 0

    async def ensure_running(self, *args, **kwargs):
        self.calls += 1
        if self.blocked:
            raise MediaMtxPortResolutionError(("private diagnostics",))
        return await self.get_status()

    apply_settings = ensure_running


@pytest.fixture(autouse=True)
def isolate_status(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(routes, "_engine_orphan_pids", lambda *args, **kwargs: [])
    monkeypatch.setattr(routes.MediaMtxApiClient, "get_metrics", AsyncMock(return_value={}))


def disk_settings(store: ConfigStore) -> dict:
    reopened = ConfigStore(paths=store.paths)
    return asyncio.run(reopened.get_extension_settings(routes.EXTENSION_ID))


def test_port_failure_after_create_and_delete_retries_only_application(tmp_path: Path) -> None:
    with _create_client(tmp_path) as client:
        store = client.app.state.config_store
        engine = Engine(store.paths.data_dir)
        client.app.state.streaming_engine_manager = engine
        asyncio.run(store.patch_extension_settings(routes.EXTENSION_ID, {"engine": {"enabled": True}}))
        engine.blocked = True
        created = client.post("/api/streams/transmissions", json={"name": "Office", "path": "office"})
        assert created.status_code == 202
        assert "private diagnostics" not in created.text
        assert disk_settings(store)["transmissions"] == [created.json()]

        def status():
            response = client.get("/api/streams/engine/status")
            assert response.status_code == 200
            return response.json()

        def apply(revision):
            return client.post("/api/streams/engine/apply", json={"expected_revision": revision})

        pending = status()
        assert pending["application_reason"] == "port_blocked"
        assert pending["application_state"] == "failed"
        assert pending["host_server_id"] == "local"
        revision = pending["desired_revision"]
        assert revision and pending["applied_revision"] != revision
        assert "private diagnostics" not in str(pending)
        before = store.paths.config_path.stat().st_mtime_ns
        assert apply(revision).status_code == 202
        engine.blocked = False
        result = apply(revision)
        assert result.status_code == 200
        assert result.json()["applied_revision"] == revision
        assert result.json()["application_state"] == "applied"
        calls = engine.calls
        assert apply(revision).status_code == 200
        assert engine.calls == calls
        assert store.paths.config_path.stat().st_mtime_ns == before

        engine.blocked = True
        deleted = client.delete(f"/api/streams/transmissions/{created.json()['id']}")
        assert deleted.status_code == 202
        assert deleted.json() == {"deleted": True}
        assert disk_settings(store)["transmissions"] == []
        after_delete = status()
        assert after_delete["desired_revision"] != revision
        calls = engine.calls
        assert apply(revision).status_code == 409
        assert engine.calls == calls
        engine.blocked = False
        assert apply(after_delete["desired_revision"]).status_code == 200
        assert disk_settings(store)["transmissions"] == []
        assert disk_settings(store)["engine"]["enabled"] is True


def test_restart_rechecks_saved_settings_and_apply_preserves_disabled_engine(tmp_path: Path) -> None:
    with _create_client(tmp_path) as client:
        result = client.post("/api/streams/transmissions", json={"name": "A", "path": "a"})
        assert result.status_code == 200
        first = client.get("/api/streams/engine/status").json()
        assert first["application_state"] == "stopped"
        revision = first["desired_revision"]
        assert first["applied_revision"] == revision

    with _create_client(tmp_path) as restarted:
        store = restarted.app.state.config_store
        observed = restarted.get("/api/streams/engine/status").json()
        assert observed["desired_revision"] == revision
        response = restarted.post("/api/streams/engine/apply", json={"expected_revision": revision})
        assert response.status_code == 200
        assert response.json()["application_state"] == "stopped"
        assert not response.json()["running"]
        assert not disk_settings(store)["engine"]["enabled"]
        assert len(disk_settings(store)["transmissions"]) == 1


def test_status_read_failure_is_safe_and_does_not_replay_the_write(tmp_path: Path) -> None:
    with _create_client(tmp_path) as client:
        store = client.app.state.config_store
        engine = Engine(store.paths.data_dir)
        client.app.state.streaming_engine_manager = engine
        asyncio.run(store.patch_extension_settings(routes.EXTENSION_ID, {"engine": {"enabled": True}}))
        original_status = engine.get_status
        engine.get_status = AsyncMock(side_effect=RuntimeError("private diagnostics"))
        result = client.post("/api/streams/transmissions", json={"name": "Saved", "path": "saved"})
        assert result.status_code == 202
        missing = client.get("/api/streams/engine/status")
        assert missing.status_code == 503 and "private diagnostics" not in missing.text
        engine.get_status = original_status
        revision = client.get("/api/streams/engine/status").json()["desired_revision"]
        applied = client.post("/api/streams/engine/apply", json={"expected_revision": revision})
        assert applied.status_code == 200
        assert disk_settings(store)["transmissions"] == [result.json()]


def test_remote_stream_is_not_confirmed_by_the_local_engine(tmp_path: Path) -> None:
    with _create_client(tmp_path) as client:
        store = client.app.state.config_store
        asyncio.run(store.upsert_processing_server(
            ProcessingServer(id="edge", name="Edge", kind="http", url="http://edge.invalid")
        ))
        result = client.post(
            "/api/streams/transmissions",
            json={"name": "Remote", "path": "remote", "host_server_id": "edge"},
        )
        assert result.status_code == 202
        status = client.get("/api/streams/engine/status").json()
        remote, = status["remote_destinations"]
        assert remote["host_server_id"] == "edge"
        assert remote["application_reason"] == "unconfirmed"
        assert remote["applied_revision"] is None
        assert remote["desired_revision"] != status["desired_revision"]
        rejected = client.post(
            "/api/streams/engine/apply", json={"expected_revision": remote["desired_revision"]}
        )
        assert rejected.status_code == 409
