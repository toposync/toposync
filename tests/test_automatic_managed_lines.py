import asyncio
import time
from functools import partial

from test_auth_local import _create_client, _setup_owner
from test_automatic_api import register_capability
from test_automatic_observations import configuration, registry
from toposync.runtime.automatic import AutomaticIntent
from toposync.runtime.config_store import CompositionElement, Pipeline
from toposync.runtime.pipelines import PipelineGraphCompiler
from toposync.runtime.pipelines.demands import ConsumerChannel, append_consequence
from toposync.runtime.pipelines.runtime import BoundedChannel, Lifecycle, Packet
from toposync.runtime.services import ServiceRegistry
from toposync_ext_cameras.passage_exposure import register_passage_exposure
from toposync_ext_cameras.unusual_passage import register_unusual_passage
from toposync_ext_cameras.automatic import line_notice, managed_line_rules, plan_observation, register_automatic_planner


def wall():
    return CompositionElement(id="wall", name="Muro", type="com.toposync.structural.wall",
                              props={"a": {"x": 0, "z": 0}, "b": {"x": 4, "z": 0}})


def test_managed_graph_observes_people_and_samples_exposure_before_tracking():
    config = configuration()
    assert all(rule.get("intent") is None for rule in managed_line_rules(configuration=config))
    config.compositions[0].elements.append(wall())
    rules = managed_line_rules(configuration=config)
    assert len(rules) == 2
    operators = registry()
    register_passage_exposure(operators)
    register_unusual_passage(operators)
    compiler = PipelineGraphCompiler(operators)
    for rule in rules:
        intent = AutomaticIntent.model_validate(rule["intent"])
        graph = plan_observation(intent=intent, configuration=config)["graph"]
        by_operator = {node["operator"]: node for node in graph["nodes"]}
        assert by_operator["camera.line_crossing"]["config"]["categories"] == ["person"]
        assert by_operator["camera.line_crossing"]["config"]["element_ids"] == []
        assert by_operator["vision.track"]["config"]["default_interval_seconds"] == 0
        assert by_operator["camera.camera_mapping"]["config"]["qualify_passage_exposure"]
        assert not by_operator["camera.unusual_passage"]["config"]["behavioral_alerts_enabled"]
        assert graph["meta"]["outputs"][0]["contract"]["artifacts"] == []
        notifying = append_consequence(graph, line_notice(consequence=intent.consequence, configuration=config),
                                        source="notifiable")
        compiled = compiler.compile_many([Pipeline(name="line_protection", graph=notifying)])
        assert len(compiled.pipelines) == 1
        paths = {(edge["from"]["node"], edge["from"]["port"], edge["to"]["node"], edge["to"]["port"])
                 for edge in graph["edges"]}
        assert ("camera_0_mapping", "out", "exposure", "in") in paths
        assert ("crossing", "passages", "passage_context", "in") in paths
        assert ("exposure", "out", "passage_context", "exposure") in paths
        edited = intent.model_copy(update={"condition": {"learning_enabled": False, "behavioral_alerts_enabled": True}})
        modified = plan_observation(intent=edited, configuration=config)["graph"]
        assert "camera.passage_exposure" not in [node["operator"] for node in modified["nodes"]]
        assert any(node["operator"] == "camera.line_crossing" for node in modified["nodes"])

    # A changed barrier is a new producer revision but leaves the approved physical input intact.
    config.compositions[0].elements[-1].props["b"]["x"] = 2
    changed = managed_line_rules(configuration=config)
    assert [(rule["id"], rule["preparation"]) for rule in rules] == [
        (rule["id"], rule["preparation"]) for rule in changed
    ]
    config.settings.extensions["com.toposync.cameras"]["devices"][0]["sources"][0]["role"] = "zoom"
    assert next(rule for rule in managed_line_rules(configuration=config) if rule["summary"]["camera_id"] == "a")["reason"] == "mapping_required"


def test_managed_lifecycle_keeps_owner_and_qualification_across_pause_and_reconcile(tmp_path, monkeypatch):
    with _create_client(tmp_path, monkeypatch) as client:
        _setup_owner(client)
        controller = client.app.state.automatic
        register_capability(client, [])
        identifier = "managed_fixture"
        camera = {"kind": "camera", "camera_ids": ["fixture"], "composition_id": "ground"}
        rule = {"id": identifier, "name": "Muro", "sources": [{"camera_id": "fixture", "source_id": "main"}],
                "intent": {"id": identifier, "name": "Muro", "capability": "test.presence", "scope": camera},
                "preparation": "view-1"}
        services = controller.services
        services.register("automatic.managed.fixture", lambda **_: [dict(rule)])
        original = services._services["automatic.plan.fixture"]
        services.register("automatic.plan.fixture", lambda **kw: {**original(**kw), "preparation": rule["preparation"]})
        body = {"expected_revision": 0, "configuration": {"enabled": True, "intents": [],
                "managed_owner_id": "forged", "managed_preparations": {identifier: "forged"}}}
        response = client.put("/api/automatic", json=body)
        assert response.status_code == 200, response.text
        saved = response.json()["configuration"]
        assert saved["intents"] == []
        assert saved["managed_owner_id"] not in ("", "forged")
        assert saved["managed_preparations"][identifier] == "view-1"
        assert identifier in controller.leases
        assert "automatic_" + identifier not in [p.name for p in client.portal.call(controller.store.get_config).pipelines]
        result_key = "automatic." + identifier
        auth = client.app.state.auth.store
        member = client.post("/api/access/users", json={"username": "viewer", "display_name": "Viewer",
                             "role": "member", "password": "password123"}).json()["id"]
        auth.upsert_grant(user_id=member, action="core:pipeline_results:read", resource_type="core:pipeline_result",
                          include=[result_key], exclude=[])
        auth.upsert_grant(user_id=member, action="core:camera:read", resource_type="core:camera",
                          include=["outside-this-composition"], exclude=[])
        assert not controller.demands.authorized(member, result_key, "read")
        assert controller.demands.authorized(saved["managed_owner_id"], result_key, "automatic")
        initial_lease = controller.leases[identifier]
        async def deliver_pulse():
            channel = ConsumerChannel(BoundedChannel(name="events", maxsize=2), controller.demands, initial_lease)
            for phase in (Lifecycle.OPEN, Lifecycle.CLOSE):
                packet = Packet.create(stream_id="event", lifecycle=phase, payload={"subject": {"id": "episode"}, "activity_observation": {}})
                assert (await channel.put(packet)).accepted
                delivery = await channel.get()
                assert delivery.accepted
                controller.demands.receive(initial_lease, delivery.item)
            await asyncio.sleep(1.05)  # Latest projected packet has expired, counters remain.
        client.portal.call(deliver_pulse)
        reconcile = client.app.state.pipelines_orchestrator._reconcile
        client.portal.call(reconcile)
        assert controller.leases[identifier] == initial_lease
        assert controller.statuses[identifier]["state"] == "active"
        assert controller.statuses[identifier]["last_result"]["received"] == 2
        rule["preparation"] = "view-2"
        config = client.portal.call(controller.store.get_config)
        client.portal.call(partial(controller.store.rename_composition, config.compositions[0].id, name="changed"))
        client.portal.call(reconcile)
        assert identifier not in controller.leases
        assert controller.statuses[identifier]["reason"] == "source_preparation_changed"
        saved["managed_preparations"][identifier] = "view-2"
        body = {"configuration": saved, "expected_revision": saved["revision"]}
        assert client.put("/api/automatic", json=body).json()["activities"][identifier]["reason"] == "source_preparation_changed"
        saved = client.get("/api/automatic").json()["configuration"]
        body = {"configuration": saved, "expected_revision": saved["revision"]}
        preparations = client.post("/api/automatic/preview", json=body).json()["preparations"]
        assert preparations[identifier] == "view-2"
        body["reviewed_preparations"] = preparations
        response = client.put("/api/automatic", json=body)
        assert response.status_code == 200 and identifier in controller.leases, response.text
        saved = response.json()["configuration"]
        # New qualified source slots are enrolled once, separately from source replacements.
        new_identifier = "managed_second"
        second = {**rule, "id": new_identifier,
                  "intent": {**rule["intent"], "id": new_identifier}, "preparation": "view-2"}
        services.register("automatic.managed.fixture", lambda **_: [dict(rule), dict(second)])
        client.portal.call(partial(controller.store.rename_composition, config.compositions[0].id, name="new camera"))
        client.portal.call(reconcile)
        client.portal.call(reconcile)
        assert new_identifier in controller.leases
        stored = client.portal.call(controller.store.get_config)
        assert stored.settings.core["automatic"]["managed_preparations"][new_identifier] == "view-2"
        response = client.put("/api/automatic", json={"expected_revision": saved["revision"],
                              "configuration": {**saved, "enabled": False}})
        assert response.status_code == 200 and identifier not in controller.leases



def test_eligible_alternate_view_preflight_and_model_recovery(tmp_path, monkeypatch):
    from toposync_ext_streaming.streaming.ingest_resolver import configured_ingest_blocker
    from toposync_ext_vision.automatic import register_automatic_capabilities
    from toposync_ext_vision.registry.manifests import ModelManifest

    config = configuration()
    config.compositions[0].elements.append(wall())
    camera = config.settings.extensions["com.toposync.cameras"]["devices"][0]
    camera["sources"] = [
        {"id": "zoom", "role": "zoom", "is_default": True},
        {"id": "wide", "role": "main", "is_default": False},
    ]
    rules = managed_line_rules(configuration=config)
    first = next(rule for rule in rules if rule["summary"]["camera_id"] == "a")
    assert [source["source_id"] for source in first["sources"]] == ["wide"]
    assert len([rule for rule in rules if rule["summary"]["camera_id"] == "a"]) == 1
    intent = AutomaticIntent.model_validate(first["intent"])
    services = ServiceRegistry()
    register_automatic_planner(services)
    register_automatic_capabilities(services)
    services.register("streaming.ingest.config_blocker", configured_ingest_blocker)
    artifact = tmp_path / "test-model.onnx"
    monkeypatch.setattr(ModelManifest, "resolve_artifact_path", lambda self: artifact)
    async def plan():
        return await services.call("automatic.plan.camera_observation", intent=intent, configuration=config)
    result = asyncio.run(plan())
    assert result["state"] == "unavailable" and "graph" not in result
    assert "streaming_engine_disabled" in result["summary"]["blocking_reasons"]
    assert any(reason.startswith("vision_model_") for reason in result["summary"]["blocking_reasons"])
    config.settings.extensions["com.toposync.streaming"] = {"engine": {"enabled": True}, "camera_ingest": {"enabled": False}}
    assert "camera_ingest_disabled" in asyncio.run(plan())["summary"]["blocking_reasons"]
    # Direct video does not depend on central ingest; the model can be installed after activation.
    camera["sources"][1]["ingest"] = {"mode": "direct"}
    assert asyncio.run(plan())["summary"]["blocking_reasons"] == ["vision_model_artifact_missing"]
    artifact.touch()
    time.sleep(3.1)
    result = asyncio.run(plan())
    assert "graph" in result
    assert next(node for node in result["graph"]["nodes"] if node["operator"] == "camera.source")["config"]["source_id"] == "wide"


def test_legacy_enabled_mode_without_owner_requires_a_reviewed_source(tmp_path, monkeypatch):
    from toposync.runtime.automatic import AutomaticState

    with _create_client(tmp_path, monkeypatch) as client:
        _setup_owner(client)
        controller = client.app.state.automatic
        register_capability(client, [])
        key = "managed_legacy"
        scope = {"kind": "camera", "camera_ids": ["fixture"], "composition_id": "ground"}
        rule = {"id": key, "name": "Muro", "sources": [{"camera_id": "fixture", "source_id": "main"}],
                "intent": {"id": key, "name": "Muro", "capability": "test.presence", "scope": scope},
                "preparation": "view-1"}
        services = controller.services
        services.register("automatic.managed.fixture", lambda **_: [rule])
        original = services._services["automatic.plan.fixture"]
        services.register("automatic.plan.fixture", lambda **kw: {**original(**kw), "preparation": "view-1"})
        config = client.portal.call(controller.store.get_config)
        client.portal.call(partial(controller.store.commit_automatic, AutomaticState(enabled=True, revision=1),
                                   expected_config=config, derived_pipelines=[]))
        client.portal.call(client.app.state.pipelines_orchestrator._reconcile)
        assert controller.statuses[key]["reason"] == "owner_review_required"
        assert not controller.leases
        body = {"configuration": {**controller.state.model_dump(), "managed_owner_id": "supplied"},
                "expected_revision": controller.state.revision, "reviewed_preparations": {"managed_forged": "fake"}}
        unchanged = client.put("/api/automatic", json=body)
        assert unchanged.status_code == 200 and not controller.leases
        assert unchanged.json()["configuration"]["managed_owner_id"] == ""
        saved = unchanged.json()["configuration"]
        body = {"configuration": saved, "expected_revision": saved["revision"], "reviewed_preparations": {key: "view-1"}}
        approved = client.put("/api/automatic", json=body)
        assert approved.status_code == 200 and key in controller.leases
