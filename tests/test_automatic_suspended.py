"""Release policy at the persisted configuration, API and runtime boundaries."""

import asyncio
import time
from unittest.mock import AsyncMock

from test_auth_local import _create_client, _setup_owner
from test_automatic_api import register_capability
from toposync.runtime import automatic
from toposync.runtime.config_store import ConfigStore, ConfigWriteError, Pipeline, UserDataPaths
from toposync.runtime.pipelines import OperatorRegistry, PipelineGraphCompiler
from toposync.runtime.services import ServiceRegistry
from toposync.runtime.pipelines.distributed.processing_server import ProcessingServerRuntime
from toposync.runtime.pipelines.templates import CAMERAS_EXTENSION_ID, build_pipeline_graph_v2


def add_cameras(client):
    store = client.app.state.config_store
    config = client.portal.call(store.get_config).model_copy(deep=True)
    config.settings.extensions[CAMERAS_EXTENSION_ID] = {"devices": [{"id": "fixture"}, {"id": "other"}]}
    client.portal.call(store.save_config, config)


def manual_pipeline(camera_id):
    return Pipeline(name="manual_" + camera_id, graph=build_pipeline_graph_v2(
        graph_uid=camera_id, nodes=[
            {"id": "source", "operator": "test.automatic", "config": {"camera_id": camera_id}},
        ], edges=[],
    ))


def running(client):
    orchestrator = client.app.state.pipelines_orchestrator
    client.portal.call(orchestrator._reconcile)
    return {item["name"] for item in orchestrator.status()["pipelines"]}


def test_fresh_camera_never_enrolls_or_prepares_and_old_clients_cannot_activate(tmp_path, monkeypatch):
    with _create_client(tmp_path, monkeypatch) as client:
        _setup_owner(client)
        controller = client.app.state.automatic
        calls = []
        for kind in ("managed", "catalog", "targets"):
            controller.services.register("automatic." + kind + ".fixture", lambda **_: calls.append("invoked"))
        add_cameras(client)
        assert not running(client)
        assert not controller.state.enabled and not controller.state.observes_sources
        assert not controller.state.managed_owner_id and not controller.managed_pipelines
        assert not client.get("/api/auth/status").json()["suspended_activities"]
        assert client.get("/api/automatic/positions?composition_id=test").json() == {
            "observing": False, "positions": [],
        }
        response = client.get("/api/automatic").json()
        assert not response["available"] and not response["catalog"] and not response["targets"]
        for method, route in (
            ("PUT", ""), ("POST", "/preview"), ("POST", "/garage/flow"), ("POST", "/providers/retry"),
        ):
            response = client.request(method, "/api/automatic" + route, json={
                "configuration": {"enabled": True}, "expected_revision": 0,
            })
            assert response.status_code == 409 and response.json()["detail"] == "automatic_suspended"
        assert not calls and not controller.demands.demands
        assert client.post("/api/access/users", json={
            "username": "reader", "password": "password123", "role": "member",
        }).status_code == 200
        client.cookies.clear()
        assert client.get("/api/automatic/privacy").status_code == 401
        assert client.post("/api/automatic/providers/retry").status_code == 401
        assert client.post("/api/auth/login", json={"username": "reader", "password": "password123"}).status_code == 200
        assert client.get("/api/automatic/privacy").status_code == 403
        assert client.patch("/api/automatic/privacy", json={
            "expected_revision": 0, "camera_id": "fixture", "blocked": False,
        }).status_code == 403
        assert client.post("/api/automatic/providers/retry").status_code == 403


def test_upgrade_pauses_legacy_producers_and_consumers_and_keeps_history_and_manual_work(tmp_path, monkeypatch):
    calls = []
    with monkeypatch.context() as legacy:
        legacy.setattr(automatic, "AUTOMATIC_AVAILABLE", True)
        with _create_client(tmp_path, legacy) as client:
            _setup_owner(client)
            add_cameras(client)
            register_capability(client, calls)
            saved = client.put("/api/automatic", json={
                "expected_revision": 0, "configuration": {
                    "enabled": True, "blocked_camera_ids": ["other"], "denied_features": {"*": ["recognition"]},
                    "intents": [{"id": "garage", "name": "Garage", "capability": "test.presence",
                                 "scope": {"camera_ids": ["fixture"]}}],
                },
            })
            assert saved.status_code == 200, saved.text
            state = saved.json()["configuration"]
            created = client.post("/api/automatic/garage/flow", json={"expected_revision": state["revision"]})
            assert created.status_code == 200, created.text
            consumer = created.json()["pipeline"]["name"]
            assert consumer in running(client) and client.app.state.automatic.leases
            manual = Pipeline(name="independent", graph=build_pipeline_graph_v2(
                graph_uid="independent", nodes=[
                    {"id": "source", "operator": "core.demo_frame_sequence_source", "config": {"frames": 2}},
                    {"id": "notify", "operator": "core.notify", "config": {"title": "Manual notice"}},
                ], edges=[{
                    "from": {"node": "source"}, "to": {"node": "notify"},
                    "traffic": {"modality": "video.frame", "semantic_class": "frame", "continuous": True},
                }],
            ))
            client.portal.call(client.app.state.config_store.create_pipeline, manual)
            assert "independent" in running(client)
            client.app.state.notifications.store.upsert(type="pipelines.event", title="Previous notice", payload={
                "automatic_rule_id": "garage", "subject": {"type": "event", "id": "previous"},
                "access_scope": {"camera_ids": ["fixture"], "area_ids": [], "complete": True},
            })
            legacy.setattr(automatic, "AUTOMATIC_AVAILABLE", False)
            assert running(client) == {"independent"}
            assert not client.app.state.automatic.leases and not client.app.state.pipeline_demands.demands

    calls.clear()
    upgraded_at = time.time()
    with _create_client(tmp_path, monkeypatch) as client:
        register_capability(client, calls)
        assert not client.get("/api/auth/status").json()["suspended_activities"]
        assert client.post("/api/auth/login", json={"username": "owner", "password": "password123"}).status_code == 200
        assert client.get("/api/auth/status").json()["suspended_activities"]
        controller = client.app.state.automatic
        for _ in range(2):
            assert running(client) == {"independent"}
        assert not controller.leases and not controller.demands.demands and not controller.demands.outputs
        assert not calls and controller.state.model_dump(mode="json") == state
        snapshot = client.get("/api/automatic").json()
        assert not snapshot["available"] and not snapshot["configuration"]["enabled"]
        assert snapshot["activities"]["garage"]["reason"] == "automatic_suspended"
        assert snapshot["manual_flows"][consumer]["reason"] == "automatic_source_unavailable"
        assert client.app.state.pipelines_orchestrator.status()["activation_errors"][consumer] == "automatic_source_unavailable"
        producer = next(item for item in controller.config.pipelines if item.graph.get("meta", {}).get("automatic"))
        for name in (producer.name, consumer):
            assert client.post(f"/api/pipelines/{name}/inspection").status_code in (403, 409)
        assert client.post("/api/pipelines/preview/frame", json={
            "pipeline": producer.model_dump(mode="json"),
        }).status_code == 409
        assert client.delete("/api/pipelines/" + producer.name).status_code in (400, 422)
        assert not calls
        for camera in ("fixture", "other"):
            client.portal.call(controller.store.create_pipeline, manual_pipeline(camera))
        assert running(client) == {"independent", "manual_fixture"}
        restrictions = client.get("/api/automatic/privacy").json()
        assert restrictions["blocked_camera_ids"] == ["other"] and restrictions["suspended_activities"]
        changed = client.patch("/api/automatic/privacy", json={
            "expected_revision": state["revision"], "camera_id": "other", "blocked": False,
        })
        assert changed.status_code == 200 and changed.json()["blocked_camera_ids"] == []
        assert running(client) == {"independent", "manual_fixture", "manual_other"}
        assert controller.state.model_dump(mode="json") == {
            **state, "revision": state["revision"] + 1, "blocked_camera_ids": [],
        }
        history = client.get("/api/notifications", params={"automatic_rule_id": "garage"}).json()
        assert [item["title"] for item in history["notifications"]] == ["Previous notice"]
        deadline = time.monotonic() + 3
        while True:
            recent = client.get("/api/notifications", params={"created_after": upgraded_at}).json()["notifications"]
            if recent or time.monotonic() >= deadline:
                break
            time.sleep(0.02)
        assert {item["title"] for item in recent} == {"Manual notice"}
        assert not controller.demands.demands and "planned" not in calls


def test_privacy_restricts_before_persistence_and_survives_a_failed_write(tmp_path, monkeypatch):
    with _create_client(tmp_path, monkeypatch) as client:
        _setup_owner(client)
        register_capability(client, [])
        add_cameras(client)
        store = client.app.state.config_store
        client.portal.call(store.create_pipeline, manual_pipeline("fixture"))
        assert running(client) == {"manual_fixture"}
        url = "/api/automatic/privacy"
        body = {"expected_revision": 0, "camera_id": "fixture", "blocked": True}
        for invalid in ({"camera_id": "missing"}, {"enabled": True}, {"blocked": "false"}):
            assert client.patch(url, json={**body, **invalid}).status_code == 422
        with monkeypatch.context() as write:
            write.setattr(store, "_persist_locked", AsyncMock(side_effect=ConfigWriteError()))
            assert client.patch(url, json=body).status_code == 503
        assert not running(client)
        assert client.get(url).json()["pending_privacy_restriction"]
        assert client.patch(url, json=body).status_code == 200
        assert not client.get(url).json()["pending_privacy_restriction"]
        assert client.patch(url, json={**body, "blocked": False}).status_code == 409
        assert not running(client)
        assert client.patch(url, json={**body, "expected_revision": 1, "blocked": False}).status_code == 200
        assert running(client) == {"manual_fixture"}


def test_processing_server_excludes_legacy_producers_and_demands_from_old_origins(tmp_path, monkeypatch):
    manual = manual_pipeline("fixture")
    manual.graph["meta"] = {"outputs": [{"key": "automatic.lights"}]}
    producer = manual_pipeline("other")
    producer.graph["meta"] = {"automatic": {"intent_id": "garage"}, "outputs": [{"key": "automatic.garage"}]}
    consumer = manual_pipeline("consumer")
    consumer.graph["nodes"][0].update(operator="core.result_input", config={"key": "automatic.garage"})
    consumer.graph["meta"] = {"outputs": [{"key": "alias"}]}
    downstream = manual_pipeline("downstream")
    downstream.graph["nodes"][0].update(operator="core.result_input", config={"key": "alias"})
    independent = manual_pipeline("independent")
    independent.graph["nodes"][0].update(operator="core.result_input", config={"key": "automatic.lights"})
    registry = OperatorRegistry()
    paths = UserDataPaths(data_dir=tmp_path, config_path=tmp_path / "config.json", files_dir=tmp_path / "files")
    runtime = ProcessingServerRuntime(
        config_store=ConfigStore(paths=paths), services=ServiceRegistry(),
        operator_registry=registry, compiler=PipelineGraphCompiler(registry),
    )
    apply = AsyncMock()
    monkeypatch.setattr(runtime, "_apply", apply)
    asyncio.run(runtime.apply_config({"pipelines": [producer, manual, consumer, downstream, independent]}))
    apply.assert_awaited_once()
    assert apply.await_args.args == ([manual, independent],)
