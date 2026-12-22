"""Consumer activation is independent of shared capture and saved graph data."""

import asyncio

from test_auth_local import _create_client, _setup_owner
from test_automatic_api import register_capability
from test_automatic_observations import association, configuration, intent, register_observation_operators
from test_config_store_external_edits import _create_store
from toposync.runtime.config_store import Pipeline
from toposync.runtime.notifications import NotificationsRuntime
from toposync.runtime.pipelines import (
    OperatorRegistry, PipelineGraphCompiler, SourceOperatorRuntime, register_builtin_operators,
)
from toposync.runtime.pipelines.distributed.orchestrator import PipelinesOrchestrator
from toposync.runtime.pipelines.templates import build_pipeline_graph_v2
from toposync_ext_cameras.automatic import register_automatic_planner
from toposync_ext_vision.automatic import register_automatic_capabilities


def _register_visits(client):
    register_capability(client, [])
    services = client.app.state.automatic.services
    original = services._services["automatic.plan.fixture"]

    def plan(**kwargs):
        result = original(**kwargs)
        result["sources"].append({"camera_id": "other", "source_id": "main"})
        result["graph"]["nodes"][0]["config"]["visit_continuity_seconds"] = 30
        return result

    services.register("automatic.plan.fixture", plan)
    _register_notice(services)


def _register_notice(services):
    services.register("automatic.catalog.notice", lambda: [{
        "id": "test.notice", "kind": "consequence", "extension_id": "fixture",
        "operators": ["core.notify"], "planner": "automatic.plan.notice",
    }])
    services.register("automatic.plan.notice", lambda **_: {
        "operator": "core.notify", "config": {"visit_scope": {"camera_ids": ["untrusted"]}},
    })


def _intent(identifier, consequence="core.record"):
    return {
        "id": identifier, "name": "Garage", "capability": "test.presence",
        "scope": {"kind": "physical_area", "composition_id": "floor", "area_id": "garage"},
        "condition": {"association": {"scope": "garage"}},
        "consequence": {"capability": consequence},
    }


def _save(client, state):
    saved = client.put("/api/automatic", json={
        "expected_revision": state.get("revision", 0), "configuration": state,
    })
    assert saved.status_code == 200, saved.text
    assert not saved.json()["activation_errors"]
    return saved.json()["configuration"]


def _consumer(client, identifier):
    controller = client.app.state.automatic
    return controller.demands.demands[controller.leases[identifier]].consequence["config"]


def test_review_uses_real_visit_contract_and_only_selected_sources(tmp_path, legacy_automatic, monkeypatch):
    with _create_client(tmp_path, monkeypatch) as client:
        _setup_owner(client)
        controller = client.app.state.automatic
        register_observation_operators(controller.operators)
        register_automatic_planner(controller.services)
        register_automatic_capabilities(controller.services)
        _register_notice(controller.services)
        client.portal.call(controller.store.save_config, configuration())
        value = intent(kind="physical_area", multiple=True, association=association()).model_dump(mode="json")
        value["consequence"] = {"capability": "test.notice"}
        for excluded, cameras in [([], ["a", "b"]), (["a"], ["b"])]:
            value["scope"]["excluded_camera_ids"] = excluded
            preview = client.post("/api/automatic/preview", json={
                "expected_revision": 0, "configuration": {"enabled": True, "intents": [value]},
            })
            assert preview.status_code == 200, preview.text
            [plan] = preview.json()["pipelines"]
            metadata = plan["graph"]["meta"]
            projected = metadata["outputs"][0]["contract"]["payload_keys"]
            assert {"subject", "camera_id", "activity_observation"} <= set(projected)
            assert ("entity_activity" in projected) == (len(cameras) > 1)
            notice = metadata["automatic"]["consequence"]["config"]
            assert notice["visit_scope"]["camera_ids"] == cameras
            assert notice["visit_scope"]["area_ids"] == ["garage"]
            assert notice["dedupe_by_occurrence"]
            assert not controller.leases


def test_recovered_visit_keeps_its_inventory_silent_while_new_rule_can_alert(tmp_path, legacy_automatic, monkeypatch):
    with _create_client(tmp_path, monkeypatch) as client:
        _setup_owner(client)
        _register_visits(client)
        state = _save(client, {"enabled": True, "intents": [
            _intent("history"), _intent("delivery", "test.notice"),
        ]})
        scope = {"camera_ids": ["fixture", "other"], "area_ids": ["garage"], "association_scope": "garage"}
        assert _consumer(client, "history")["scope"] == scope
        assert _consumer(client, "delivery")["visit_scope"] == scope
        assert _consumer(client, "delivery")["dedupe_by_occurrence"]
        for identifier in ("history", "delivery"):
            assert "suppress_initial_inventory" not in _consumer(client, identifier)
    with _create_client(tmp_path, monkeypatch) as resumed:
        _register_visits(resumed)
        login = resumed.post("/api/auth/login", json={"username": "owner", "password": "password123"})
        assert login.status_code == 200
        reconcile = resumed.app.state.pipelines_orchestrator._reconcile
        resumed.portal.call(reconcile)
        for identifier in ("history", "delivery"):
            assert _consumer(resumed, identifier)["suppress_initial_inventory"]
        state["intents"].append(_intent("new"))
        _save(resumed, state)
        resumed.portal.call(reconcile)
        assert "suppress_initial_inventory" not in _consumer(resumed, "new")
        for identifier in ("history", "delivery"):
            assert _consumer(resumed, identifier)["suppress_initial_inventory"]
        saved = resumed.portal.call(resumed.app.state.automatic.store.get_config)
        for pipeline in saved.pipelines:
            effect = pipeline.graph["meta"]["automatic"]["consequence"]
            assert "suppress_initial_inventory" not in effect["config"]


def test_visit_result_requires_each_camera_and_composition_on_every_read(tmp_path, legacy_automatic, monkeypatch):
    with _create_client(tmp_path, monkeypatch) as client:
        _setup_owner(client)
        _register_visits(client)
        _save(client, {"enabled": True, "intents": [_intent("history")]})
        member = client.post("/api/access/users", json={
            "username": "member", "display_name": "Member", "role": "member", "password": "password123",
        }).json()["id"]
        auth = client.app.state.auth.store
        key = "automatic.history"
        auth.upsert_grant(user_id=member, action="core:pipeline_results:read",
                          resource_type="core:pipeline_result", include=[key], exclude=[])
        auth.upsert_grant(user_id=member, action="core:compositions:read",
                          resource_type="core:global", include=["*"], exclude=[])
        authorized = client.app.state.automatic.demands.authorized
        for cameras, allowed in [(["fixture"], False), (["fixture", "other"], True), (["other"], False)]:
            auth.upsert_grant(user_id=member, action="core:camera:read",
                              resource_type="core:camera", include=cameras, exclude=[])
            assert authorized(member, key, "read") is allowed
        auth.upsert_grant(user_id=member, action="core:camera:read",
                          resource_type="core:camera", include=["fixture", "other"], exclude=[])
        auth.upsert_grant(user_id=member, action="core:area:read", resource_type="core:area",
                          include=["garage"], exclude=["garage"])
        assert not authorized(member, key, "read")
        auth.upsert_grant(user_id=member, action="core:area:read", resource_type="core:area",
                          include=["garage"], exclude=[])
        assert authorized(member, key, "read")
        auth.upsert_grant(user_id=member, action="core:compositions:read",
                          resource_type="core:global", include=["*"], exclude=["*"])
        assert not authorized(member, key, "read")


def test_restored_manual_recipe_only_binds_inventory_on_the_runtime_copy(tmp_path):
    class Source(SourceOperatorRuntime):
        async def run(self, context):
            await context.cancel_event.wait()

    def recipe(name, *, legacy=False, sinks=("notify",)):
        graph = build_pipeline_graph_v2(graph_uid=name, nodes=[
            {"id": "source", "operator": "test.visit",
             "config": {} if legacy else {"visit_continuity_seconds": 30}},
            *({"id": node, "operator": "core.notify", "config": {"dedupe_by_occurrence": True}} for node in sinks),
        ], edges=[{"from": {"node": "source"}, "to": {"node": node}} for node in sinks])
        return Pipeline(name=name, graph=graph)

    async def scenario():
        store = _create_store(tmp_path)
        operators = OperatorRegistry()
        register_builtin_operators(operators)
        operators.register_operator(
            operator_id="test.visit", inputs=[], outputs=[{"name": "out"}],
            state_kind="runtime_resource", runtime_factory=lambda *_: Source(),
        )
        service = PipelinesOrchestrator(
            config_store=store, operator_registry=operators, compiler=PipelineGraphCompiler(operators),
            notifications=NotificationsRuntime(data_dir=tmp_path / "notifications"),
            files_dir=store.paths.files_dir,
        )
        saved, old, new = recipe("saved"), recipe("old", legacy=True), recipe("new")
        await store.create_pipeline(saved)
        await store.create_pipeline(old)

        def suppressed():
            return {(pipeline.name, node["id"]) for pipeline in service._local_bundle.pipelines
                    for node in pipeline.graph["nodes"] if node["config"].get("suppress_initial_inventory")}

        try:
            await service._reconcile()
            assert suppressed() == {("saved", "notify")}
            assert await store.get_pipeline(saved.name) == saved
            await store.create_pipeline(new)
            await store.replace_pipeline(saved.name, recipe("saved", sinks=("notify", "second")))
            await service._reconcile()
            assert suppressed() == {("saved", "notify")}
            assert not service._activation_errors and not service._last_error
            await store.replace_pipeline(saved.name, saved.model_copy(update={"enabled": False}))
            await service._reconcile()
            await store.replace_pipeline(saved.name, saved)
            await service._reconcile()
            assert suppressed() == set()
        finally:
            await service.stop()

    asyncio.run(scenario())
