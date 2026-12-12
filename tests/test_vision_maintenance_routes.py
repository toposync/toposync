from __future__ import annotations

import httpx
import pytest
from fastapi.testclient import TestClient

import toposync.extensions.manager as extension_manager
from toposync.app import create_app
from toposync.runtime.pipelines.distributed.processing_server import create_processing_app
from toposync.runtime.pipelines.distributed.transport import HttpProcessingTransport

from test_auth_local import _setup_owner


OPERATIONS = [
    ("models/builder/cleanup", "vision.model_install.cleanup_builder",
     {"model_id": "test.model", "acknowledge_cleanup": True}),
    ("runtime/probe", "vision.runtime.probe", {"provider": "CPUExecutionProvider"}),
]


@pytest.fixture
def maintenance_apps(tmp_path, monkeypatch):
    monkeypatch.setenv("TOPOSYNC_NO_FRONTEND", "1")
    monkeypatch.setenv("TOPOSYNC_AUTH_MODE", "enforced")
    monkeypatch.setenv("TOPOSYNC_PROCESSING_USERNAME", "maintenance-test")
    monkeypatch.setenv("TOPOSYNC_PROCESSING_PASSWORD", "isolated-worker-password")
    monkeypatch.setattr(extension_manager, "_iter_entry_points", lambda _group: [])
    monkeypatch.setenv("TOPOSYNC_DATA_DIR", str(tmp_path / "worker"))
    with TestClient(create_processing_app()) as worker:
        monkeypatch.setenv("TOPOSYNC_DATA_DIR", str(tmp_path / "origin"))
        with TestClient(create_app(), base_url="https://origin.test") as origin:
            _setup_owner(origin)
            response = origin.put("/api/processing-servers/worker", json={
                "id": "worker", "kind": "http", "url": "http://worker.test",
                "username": "maintenance-test", "password": "isolated-worker-password",
            })
            assert response.status_code == 200, response.text

            async def ensure_client(transport):
                if transport._client is None:
                    transport._client = httpx.AsyncClient(
                        transport=httpx.ASGITransport(app=worker.app),
                        auth=httpx.BasicAuth(transport._username, transport._password),
                    )
                return transport._client

            monkeypatch.setattr(HttpProcessingTransport, "_ensure_client", ensure_client)
            yield origin, worker


@pytest.mark.parametrize("suffix,service,payload", OPERATIONS)
@pytest.mark.parametrize("server_id", ["local", "worker"])
def test_maintenance_dispatches_only_to_selected_server_with_auth(
    maintenance_apps, suffix, service, payload, server_id,
):
    origin, worker = maintenance_apps
    calls = []

    def origin_service(**arguments):
        calls.append(("local", arguments))
        return {"location": "local", "state": "not_reached"}

    def worker_service(**arguments):
        calls.append(("worker", arguments))
        return {"location": "worker", "state": "not_reached"}

    origin.app.state.services.register(service, origin_service)
    worker.app.state.services.register(service, worker_service)
    endpoint = f"/api/processing-servers/{server_id}/vision/{suffix}"
    response = origin.post(endpoint, json=payload)
    assert response.status_code == 200, response.text
    assert response.json() == {"location": server_id, "state": "not_reached"}
    assert len(calls) == 1 and calls[0][0] == server_id
    assert calls[0][1] == {
        **payload,
        "data_dir": (origin if server_id == "local" else worker).app.state.config_store.paths.data_dir,
    }
    origin.cookies.clear()
    assert origin.post(endpoint, json=payload).status_code == 401
    assert worker.post(f"/api/processing/vision/{suffix}", json=payload).status_code == 401
    assert len(calls) == 1


@pytest.mark.parametrize("suffix,service,payload", OPERATIONS)
def test_worker_maintenance_requires_configured_auth(maintenance_apps, monkeypatch, suffix, service, payload):
    _, worker = maintenance_apps
    monkeypatch.delenv("TOPOSYNC_PROCESSING_USERNAME")
    monkeypatch.delenv("TOPOSYNC_PROCESSING_PASSWORD")
    assert worker.post(f"/api/processing/vision/{suffix}", json=payload).status_code == 403


def test_cleanup_requires_confirmation_and_refuses_busy_builder(maintenance_apps):
    origin, worker = maintenance_apps
    calls = []

    def busy(**arguments):
        calls.append(arguments)
        raise RuntimeError("Builder is in use")

    origin.app.state.services.register("vision.model_install.cleanup_builder", busy)
    worker.app.state.services.register("vision.model_install.cleanup_builder", busy)
    endpoint = "/api/processing-servers/local/vision/models/builder/cleanup"
    assert origin.post(endpoint, json={"model_id": "test.model"}).status_code == 400
    assert calls == []
    response = origin.post(endpoint, json={"model_id": "test.model", "acknowledge_cleanup": True})
    assert response.status_code == 409 and response.json()["detail"] == "Builder is in use"
    assert len(calls) == 1
    response = worker.post(
        "/api/processing/vision/models/builder/cleanup",
        json={"model_id": "test.model"},
        auth=("maintenance-test", "isolated-worker-password"),
    )
    assert response.status_code == 400 and len(calls) == 1


def test_probe_rejects_invalid_provider_and_reports_busy(maintenance_apps):
    origin, _ = maintenance_apps
    endpoint = "/api/processing-servers/local/vision/runtime/probe"
    assert origin.post(endpoint, json={"provider": "unknown"}).status_code == 422

    def busy(**_arguments):
        raise RuntimeError("Runtime probe already running")

    origin.app.state.services.register("vision.runtime.probe", busy)
    response = origin.post(endpoint, json={"provider": "CPUExecutionProvider"})
    assert response.status_code == 409
    assert origin.post(
        "/api/processing-servers/missing/vision/runtime/probe", json={},
    ).status_code == 404
