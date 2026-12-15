import json
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

from toposync.runtime.pipelines import demands
from toposync.runtime.pipelines.demand_api import install_demand_routes
from toposync.runtime.pipelines.demands import DemandRequest, ResourceDemandRegistry


def registry(path):
    return ResourceDemandRegistry(lambda *_: True, compiler=None, revocations_path=path)


def test_revocations_merge_external_additions_and_survive_restarts(tmp_path):
    path = tmp_path / "ledger.json"
    first, second = registry(path), registry(path)
    assert first.revoke("one", "door")
    assert second.revoke("two", "gate")
    assert first.revoke("one", "door")
    assert first.revoke("*", "outside")
    assert registry(path).blocked == {("one", "door", "*"), ("two", "gate", "*"), ("*", "outside", "*")}


def test_edit_during_write_is_preserved_and_retry_merges_both_versions(tmp_path, monkeypatch):
    path = tmp_path / "ledger.json"
    active = registry(path)
    assert active.revoke("one", "door")
    write = demands._atomic_write_json

    def edit_before_publication(*args, **kwargs):
        path.write_text(json.dumps({"version": 2, "blocked": [["external", "gate", "inspection"]]}))
        return write(*args, **kwargs)

    with monkeypatch.context() as patch:
        patch.setattr(demands, "_atomic_write_json", edit_before_publication)
        assert not active.revoke("two", "gate")
    assert registry(path).blocked == {("external", "gate", "inspection")}
    assert active.is_blocked("two", "gate")
    assert active.revoke("two", "gate")
    assert registry(path).blocked == {
        ("external", "gate", "inspection"), ("one", "door", "*"), ("two", "gate", "*"),
    }


def test_corrupt_ledger_is_not_replaced_or_treated_as_empty(tmp_path):
    path = tmp_path / "ledger.json"
    active = registry(path)
    path.write_text('{"version":2,"blocked":[["broken"]]}')
    assert not active.revoke("one", "door")
    assert active.is_blocked("one", "door")
    with pytest.raises(ValueError, match="Invalid result revocation ledger"):
        registry(path)


def open_demand(active):
    request = DemandRequest(
        consumer_id="demo", result_key="door", purpose="inspection",
        contract={"version": 1}, production_revision="a" * 64,
    )
    active.outputs["door"] = (None, SimpleNamespace(contract=request.contract), request.production_revision)
    return active.open("one", request)


def fail_write(*args, **kwargs):
    raise OSError("private-directory")


def test_automatic_revocation_still_denies_access_when_storage_fails(tmp_path, monkeypatch):
    path = tmp_path / "ledger.json"
    active = registry(path)
    demand = open_demand(active)
    active.authorize = lambda *_: False
    with monkeypatch.context() as patch:
        patch.setattr(demands, "_atomic_write_json", fail_write)
        assert not active.allowed(demand.id)
    active.authorize = lambda *_: True
    assert demand.reason == "access_revoked"
    with pytest.raises(PermissionError):
        open_demand(active)
    assert active.revoke("two", "gate")
    assert registry(path).is_blocked("one", "door", "inspection")


def test_failed_write_closes_active_consumers_and_reports_safe_retry(tmp_path, monkeypatch, caplog):
    path = tmp_path / "ledger.json"
    active = registry(path)
    demand = open_demand(active)
    pipeline = SimpleNamespace(name="source", graph={"meta": {"outputs": [{"key": "door"}]}})
    sessions = {owner: SimpleNamespace(owner=owner, pipeline="source") for owner in ("one", "other")}
    app = FastAPI()
    app.state.pipeline_demands = active
    app.state.config_store = SimpleNamespace(list_pipelines=AsyncMock(return_value=[pipeline]))
    app.state.pipeline_inspection = SimpleNamespace(sessions=sessions, close=sessions.pop)
    app.state.pipelines_orchestrator = SimpleNamespace(_reconcile=AsyncMock())
    install_demand_routes(app, principal=lambda _: "admin", manage=lambda _: None)
    url = "/api/pipeline-results/door/revoke"
    with TestClient(app) as client:
        with monkeypatch.context() as patch:
            patch.setattr(demands, "_atomic_write_json", fail_write)
            result = client.post(url, json={"owner_id": "one"})
        assert result.status_code == 503
        assert "retry before restarting" in result.json()["detail"]
        assert "private-directory" not in result.text + caplog.text
        assert set(sessions) == {"other"}
        assert demand.reason == "access_revoked"
        assert active.is_blocked("one", "door")
        app.state.pipelines_orchestrator._reconcile.assert_awaited_once()
        assert client.post(url, json={"owner_id": "one"}).status_code == 204
    assert registry(path).is_blocked("one", "door")
