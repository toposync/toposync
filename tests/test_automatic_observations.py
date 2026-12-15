import asyncio
import time
from dataclasses import replace

import pytest

from toposync.runtime.automatic import AutomaticIntent, AutomaticScope
from toposync.runtime.config_store import (
    AppConfig,
    AppSettings,
    Composition,
    CompositionElement,
    Pipeline,
)
from toposync.runtime.pipelines import (
    OperatorRegistry,
    PipelineGraphCompiler,
    register_builtin_operators,
)
from toposync.runtime.pipelines.runtime import Lifecycle
from toposync.runtime.pipelines.operators_core import StationaryEventRuntime
from toposync.runtime.pipelines.shared_runtime import build_merged_pipeline_plan
from toposync_ext_cameras.automatic import plan_observation
from toposync_ext_cameras.area_events import register_area_occurrence_operator
from toposync_ext_cameras.pipelines.frame_occurrence import (
    FrameOccurrenceRuntime,
    register_frame_occurrence_operator,
)
from toposync_ext_cameras.pipelines.operators import register_camera_pipeline_operators
from toposync_ext_cameras.pipelines.region_occurrence import register_region_occurrence_operator
from toposync_ext_cameras.pipelines.visual_region import register_visual_region_operator
from toposync_ext_vision.entity_activity import (
    EntityActivityRuntime,
    register_entity_activity_operator,
)
from toposync_ext_vision.pipelines.operators import register_vision_pipeline_operators
from test_vision_association_runtime import packet


def configuration():
    points = [
        {"image": {"x": x, "y": z}, "world": {"x": x, "z": z}}
        for x, z in [(0, 0), (1, 0), (1, 1), (0, 1)]
    ]
    elements = [
        CompositionElement(
            id="garage",
            type="com.toposync.structural.area",
            name="Garage",
            props={"vertices": [p["world"] for p in points]},
        )
    ]
    elements += [
        CompositionElement(
            id=camera,
            type="com.toposync.cameras.camera",
            props={
                "camera_id": camera,
                "control_point_sets": [{"id": "fixed", "control_points": points}],
            },
        )
        for camera in ("a", "b")
    ]
    return AppConfig(
        compositions=[Composition(id="ground", name="Ground", elements=elements)],
        active_composition_id="ground",
        settings=AppSettings(
            extensions={
                "com.toposync.cameras": {
                    "devices": [
                        {
                            "id": camera,
                            "clock_domain": "fixture",
                            # Synthetic operators supply their own frames without a shared video engine.
                            "sources": [{"id": camera, "kind": "video", "is_default": True, "ingest": {"mode": "direct"}}],
                        }
                        for camera in ("a", "b")
                    ]
                }
            }
        ),
    )


def association():
    return {
        "scope": "garage",
        "sources": [
            {
                "camera_id": camera,
                "source_id": camera,
                "clock_domain": "fixture",
                "clock_uncertainty_seconds": 0,
                "coordinate_reference": "ground",
                "identity_policy": "anonymous_continuity",
                "position_error_metres": 0.02,
            }
            for camera in ("a", "b")
        ],
        "transitions": [
            {
                "source_camera": "a",
                "target_camera": "b",
                "mode": "overlap",
                "max_seconds": 1,
                "residual_metres": 0.3,
            }
        ],
    }


def registry():
    operators = OperatorRegistry()
    register_builtin_operators(operators)
    register_observation_operators(operators)
    return operators


def register_observation_operators(operators):
    for register in (
        register_camera_pipeline_operators,
        register_vision_pipeline_operators,
        register_area_occurrence_operator,
        register_frame_occurrence_operator,
        register_region_occurrence_operator,
        register_visual_region_operator,
        register_entity_activity_operator,
    ):
        register(operators)


def intent(capability="vision.presence", *, kind="camera", multiple=False, **condition):
    scope = {"kind": kind, "camera_ids": ["a", "b"] if multiple else ["a"]}
    if kind == "physical_area":
        scope.update(composition_id="ground", area_id="garage")
    if kind == "image_region":
        scope["region"] = {
            "camera_id": "a",
            "source_id": "a",
            "name": "Door",
            "reference": {"artifact_id": "fixture", "revision": 1, "geometry_digest": "fixture"},
            "strokes": [{"diameter01": 0.2, "points01": [[0.5, 0.5]]}],
        }
    return AutomaticIntent(
        name=capability,
        capability=capability,
        scope=AutomaticScope.model_validate(scope),
        condition=condition,
    )


@pytest.fixture
def review_client(tmp_path, legacy_automatic, monkeypatch):
    from test_auth_local import _create_client, _setup_owner
    from toposync_ext_cameras.automatic import register_automatic_planner
    from toposync_ext_cameras.pipelines import operators as camera_operators
    from toposync_ext_vision.automatic import register_automatic_capabilities
    from toposync_ext_vision.pipelines import operators as vision_operators

    def forbid_runtime(*args):
        pytest.fail("A review or blocked activation must not start capture or inference")

    monkeypatch.setattr(camera_operators, "CameraSourceRuntime", forbid_runtime)
    monkeypatch.setattr(vision_operators, "VisionDetectRuntime", forbid_runtime)
    with _create_client(tmp_path, monkeypatch) as client:
        _setup_owner(client)
        automatic = client.app.state.automatic
        register_observation_operators(automatic.operators)
        register_automatic_planner(automatic.services)
        register_automatic_capabilities(automatic.services)
        client.portal.call(automatic.store.save_config, configuration())
        models = vision_operators.build_default_model_registry()
        artifact = tmp_path / "detector.onnx"
        models.resolve_detector_manifest("rfdetr_det_medium").artifact_path = str(artifact)
        checks = []

        def checked_registry():
            checks.append("checked")
            return models

        monkeypatch.setattr(vision_operators, "build_default_model_registry", checked_registry)
        yield client, artifact, checks


def test_review_checks_effective_models_once_per_server_and_allows_paused_save(review_client):
    client, artifact, checks = review_client
    body = {"expected_revision": 0, "configuration": {"enabled": False, "intents": [
        {**intent(kind="physical_area").model_dump(mode="json"), "id": "garage"},
        {**intent().model_dump(mode="json"), "id": "gate",
         "customizations": {"model_id": "other_detector"}},
    ]}}
    preview = client.post("/api/automatic/preview", json=body)
    assert preview.status_code == 200, preview.text
    activities = preview.json()["activities"]
    issue = {
        "code": "vision_model_artifact_missing", "severity": "error", "operator": "vision.detect",
        "processing_server_id": "local", "model_id": "rfdetr_det_medium",
    }
    assert activities["garage"]["issues"] == [issue]
    assert activities["gate"]["issues"] == [
        {**issue, "code": "vision_model_unresolved", "model_id": "other_detector"}
    ]
    assert str(artifact) not in preview.text and "Unknown detection model_id" not in preview.text
    assert not artifact.exists() and not client.app.state.pipeline_demands.demands
    saved = client.put("/api/automatic", json=body)
    assert saved.status_code == 200, saved.text
    assert saved.json()["activities"]["garage"]["state"] == "paused"
    assert "issues" not in saved.json()["activities"]["garage"]
    assert not client.app.state.pipeline_demands.demands
    assert checks == ["checked"]


def test_review_and_manual_flow_keep_managed_activity_running(tmp_path, legacy_automatic, monkeypatch):
    from test_auth_local import _create_client, _setup_owner
    from test_automatic_api import register_capability

    with _create_client(tmp_path, monkeypatch) as client:
        _setup_owner(client)
        register_capability(client, [])
        controller = client.app.state.automatic
        configured = {"id": "garage", "name": "Garage", "capability": "test.presence",
                      "scope": {"kind": "camera", "camera_ids": ["fixture"], "composition_id": "ground"}}
        managed = {**configured, "id": "managed_wall", "name": "Wall"}
        controller.services.register("automatic.managed.fixture", lambda **_: [
            {"id": managed["id"], "name": managed["name"], "intent": managed}
        ])
        body = {"expected_revision": 0, "configuration": {"enabled": True, "intents": [configured]}}
        review = client.post("/api/automatic/preview", json=body).json()
        assert review["activities"]["garage"]["issues"] == []
        assert review["activities"]["managed_wall"]["issues"] == []
        saved = client.put("/api/automatic", json=body).json()
        assert saved["managed"][0]["state"] == "waiting"
        assert "issues" not in saved["activities"]["managed_wall"]
        lease = controller.leases["managed_wall"]
        for _ in range(2):
            response = client.post("/api/automatic/garage/flow", json={
                "expected_revision": saved["configuration"]["revision"],
            })
            assert response.status_code == 200, response.text
            assert controller.leases["managed_wall"] == lease
            assert lease in controller.demands.demands


def test_activation_rechecks_removed_model_and_status_and_pause_do_not_retry(review_client):
    client, artifact, checks = review_client
    body = {"expected_revision": 0, "configuration": {"enabled": True, "intents": [
        {**intent().model_dump(mode="json"), "id": "garage"},
    ]}}
    missing = client.post("/api/automatic/preview", json=body).json()["activities"]["garage"]
    assert missing["state"] == "unavailable" and missing["reason"] == "activation_failed"
    artifact.touch()  # The existing detector diagnostic checks presence, not inference.
    preview = client.post("/api/automatic/preview", json=body).json()
    assert preview["activities"]["garage"]["issues"] == []
    assert preview["activities"]["garage"]["state"] == "preparing"
    artifact.unlink()
    body["reviewed_preparations"] = preview["preparations"]
    started = client.put("/api/automatic", json=body)
    assert started.status_code == 200, started.text
    for response in (started, client.get("/api/automatic"), client.get("/api/automatic")):
        snapshot = response.json()
        assert snapshot["activities"]["garage"]["issues"] == missing["issues"]
        assert snapshot["activities"]["garage"]["reason"] == "activation_failed"
        assert list(snapshot["activation_errors"].values()) == ["Pipeline cannot be enabled"]
        assert str(artifact) not in response.text
    body["expected_revision"] = 1
    body["configuration"]["intents"][0]["requested"] = False
    paused = client.put("/api/automatic", json=body)
    assert paused.status_code == 200, paused.text
    assert paused.json()["activities"]["garage"]["state"] == "paused"
    assert "issues" not in paused.json()["activities"]["garage"]
    assert not paused.json()["activation_errors"]
    assert checks == ["checked"] * 3


def test_reviewed_retry_of_unchanged_activity_does_not_resume_its_neighbor(review_client, monkeypatch):
    client, artifact, checks = review_client
    orchestrator = client.app.state.pipelines_orchestrator
    started = []

    async def record_bundle(pipelines, *, catalog):
        started.extend(pipeline.name for pipeline in pipelines)
        return True

    monkeypatch.setattr(orchestrator, "_start_local_bundle", record_bundle)
    body = {"expected_revision": 0, "configuration": {"enabled": True, "intents": [
        {**intent().model_dump(mode="json"), "id": identifier}
        for identifier in ("garage", "gate")
    ]}}
    blocked = client.put("/api/automatic", json=body).json()
    assert len(blocked["activation_errors"]) == 2 and not started
    artifact.touch()
    body["expected_revision"] = 1
    preview = client.post("/api/automatic/preview", json=body).json()
    assert all(not item["issues"] for item in preview["activities"].values())
    assert not started
    body["reviewed_preparations"] = {"garage": preview["preparations"]["garage"]}
    retried = client.put("/api/automatic", json=body).json()
    assert retried["activities"]["garage"]["state"] == "waiting"
    assert retried["activities"]["gate"]["reason"] == "activation_failed"
    client.portal.call(orchestrator._reconcile)
    assert started == ["demand_" + client.app.state.automatic.leases["garage"]]
    assert checks == ["checked"] * 4


def test_activation_issues_do_not_publish_diagnostic_details_or_paths(review_client, monkeypatch, caplog):
    from toposync_ext_vision.pipelines import operators

    client, artifact, _ = review_client

    def unavailable_registry():
        raise ValueError(f"Unable to access {artifact}")

    monkeypatch.setattr(operators, "build_default_model_registry", unavailable_registry)
    body = {"expected_revision": 0, "configuration": {"enabled": True, "intents": [
        {**intent().model_dump(mode="json"), "id": "garage"},
    ]}}
    for response in (
        client.post("/api/automatic/preview", json=body),
        client.put("/api/automatic", json=body),
        client.get("/api/automatic"),
    ):
        assert response.status_code == 200, response.text
        assert str(artifact) not in response.text and "Unable to access" not in response.text
        assert response.json()["activities"]["garage"]["issues"] == [{
            "code": "vision_model_unresolved", "severity": "error", "operator": "vision.detect",
            "processing_server_id": "local", "model_id": "rfdetr_det_medium",
        }]
    assert str(artifact) not in caplog.text and "vision_model_unresolved" in caplog.text


@pytest.mark.parametrize(
    "capability,kind",
    [
        (name, scope)
        for name in (
            "vision.presence",
            "vision.dwell",
            "vision.recognition",
            "vision.pose",
            "vision.gestures",
            "vision.segmentation",
        )
        for scope in ("camera", "image_region", "physical_area")
    ]
    + [
        ("vision.entry", "physical_area"),
        ("vision.entry", "image_region"),
        ("vision.stationary", "physical_area"),
    ],
)
def test_real_observation_graphs_compile_without_capture_or_inference(capability, kind):
    value = intent(capability, kind=kind)
    plan = plan_observation(intent=value, configuration=configuration())
    graph = plan["graph"]
    compiled = PipelineGraphCompiler(registry()).compile_many(
        [Pipeline(name="automatic_" + value.id, graph=graph)]
    )
    assert len(compiled.pipelines) == 1
    assert not any(
        node["operator"] in {"camera.motion_gate", "camera.image_crop", "camera.onvif_state_gate"}
        for node in graph["nodes"]
    )
    assert (
        next(node for node in graph["nodes"] if node["operator"] == "vision.track")["config"][
            "pause_when_gate_closed"
        ]
        is False
    )


@pytest.mark.parametrize("estimate_hands", [False, True])
def test_gesture_plan_delivers_each_sampled_person_with_rounded_media_timestamps(estimate_hands):
    from test_vision_track_events import _packet, _track
    from toposync_ext_vision.pipelines.schemas import VisionTrackConfig
    from toposync_ext_vision.processing.tasks.event_assembler import TrackEventAssembler

    value = intent("vision.gestures", resource_parameters={"estimate_hands": estimate_hands})
    graph = plan_observation(intent=value, configuration=configuration())["graph"]
    config = {node["operator"]: node["config"] for node in graph["nodes"]}
    assembler = TrackEventAssembler(VisionTrackConfig.model_validate(config["vision.track"]))
    rate = config["camera.source"]["fps"]
    # Camera timestamps are in milliseconds and one frame arrives 1 ms early.
    times = [round(17 + index / rate, 3) for index in range(6)]
    times[1] -= .001
    delivered = {"person": [], "car": []}
    for timestamp in times:
        packet = _packet(timestamp, [_track("one"), _track("two", label="car")])
        for event in asyncio.run(assembler.process_packet(packet, None)):
            delivered[event.payload["subject"]["category"]].append(timestamp)
    assert delivered["person"] == times
    assert times[0] in delivered["car"] and times[1] not in delivered["car"]


def test_recognition_refinement_reuses_policy_contract_without_changing_duration():
    from test_identity_store import policy
    from toposync.runtime.services import ServiceRegistry
    from toposync_ext_vision.automatic import register_automatic_capabilities

    services = ServiceRegistry()
    register_automatic_capabilities(services)
    entry = next(item for item in asyncio.run(services.call("automatic.catalog.vision")) if item["id"] == "vision.recognition")
    assert entry["resource_operator"] == "vision.recognize_identity"
    assert entry["resource_consent_fields"] == ["policies"]
    policies = [policy().model_dump()]
    value = intent("vision.recognition", minimum_duration_seconds=17, resource_parameters={"policies": policies})
    plan = plan_observation(intent=value, configuration=configuration())
    graph = plan["graph"]
    recognize = next(node for node in plan["enrichment"]["nodes"] if node["operator"] == "vision.recognize_identity")
    assert recognize["config"] == {"enabled": True, "policies": policies, "late_enrichment": True}
    occurrence = next(node for node in graph["nodes"] if node["operator"] == "camera.frame_occurrence")
    assert occurrence["config"]["minimum_duration_seconds"] == 17


def test_shared_detection_and_independent_conditions_use_one_physical_prefix():
    producers = []
    for duration in (1, 10):
        value = intent("vision.dwell", minimum_duration_seconds=duration)
        producers.append(
            Pipeline(
                name="automatic_" + value.id,
                graph=plan_observation(intent=value, configuration=configuration())["graph"],
            )
        )
    merged = build_merged_pipeline_plan(
        PipelineGraphCompiler(registry()).compile_many(producers)
    ).merged_pipeline
    for operator in ("camera.source", "vision.detect", "vision.track"):
        assert sum(node.operator_id == operator for node in merged.nodes) == 1
    assert sum(node.operator_id == "camera.frame_occurrence" for node in merged.nodes) == 2


@pytest.mark.parametrize("capability,task,limit", [
    ("vision.pose", "pose", "max_poses_per_frame"),
    ("vision.gestures", "pose", "max_poses_per_frame"),
    ("vision.segmentation", "segmentation", "max_instances_per_frame"),
])
def test_detail_catalog_and_parameters_preserve_duration_scope_and_consequence(monkeypatch, capability, task, limit):
    from types import SimpleNamespace
    from toposync.runtime.services import ServiceRegistry
    from toposync_ext_vision import automatic

    class Models:
        def list_manifests(self, *, task):
            return [SimpleNamespace(model_id="fixture_" + task, display_name="Fixture " + task)]

    monkeypatch.setattr(automatic, "build_default_model_registry", Models)
    services = ServiceRegistry()
    automatic.register_automatic_capabilities(services)
    catalog = asyncio.run(services.call("automatic.catalog.vision"))
    entry = next(item for item in catalog if item["id"] == capability)
    fields = entry["resource_fields"]
    assert fields[0]["type"] == "select" and fields[0]["required"]
    assert fields[0]["choices"] == [{"value": "fixture_" + task, "title": {"en": "Fixture " + task}}]
    assert fields[1]["name"] == limit and fields[1]["step"] == 1
    parameters = {"model_id": "fixture_" + task, limit: 3}
    hand_fields = [field for field in fields if field["name"] == "estimate_hands"]
    if capability == "vision.gestures":
        hand_field, = hand_fields
        assert hand_field["type"] == "boolean" and hand_field["default"] is False
        parameters["estimate_hands"] = True
    else:
        assert not hand_fields
    original = intent(capability, minimum_duration_seconds=27)
    refined = original.model_copy(update={"condition": {
        **original.condition, "resource_parameters": parameters,
    }})
    before = plan_observation(intent=original, configuration=configuration())["graph"]
    after = plan_observation(intent=refined, configuration=configuration())["graph"]
    changed = [node["id"] for node, other in zip(before["nodes"], after["nodes"], strict=True) if node != other]
    detail_id = "detail" if task == "segmentation" else "camera_0_detail"
    if capability == "vision.gestures":
        assert changed == ["camera_0_source", detail_id, "camera_0_track"]
        for graph, rate in ((before, 4), (after, 12)):
            config = {node["operator"]: node["config"] for node in graph["nodes"]}
            assert config["camera.source"]["fps"] == rate
            assert config["vision.track"]["default_interval_seconds"] == 1 / rate
    else:
        assert changed == [detail_id]
    detail = next(node for node in after["nodes"] if node["id"] == detail_id)
    assert detail["config"]["model_id"] == "fixture_" + task
    assert detail["config"][limit] == 3
    if capability == "vision.gestures":
        initial = next(node for node in before["nodes"] if node["id"] == detail_id)
        assert initial["config"].get("estimate_hands", False) is False
        assert detail["config"]["estimate_hands"] is True
    assert refined.scope == original.scope and refined.consequence == original.consequence
    assert refined.consents == original.consents == []
    assert refined.condition["minimum_duration_seconds"] == 27
    compiled = PipelineGraphCompiler(registry()).compile_many([Pipeline(name="detail", graph=after)])
    assert len(compiled.pipelines) == 1


@pytest.mark.parametrize("capability", ["vision.stationary", "vision.route", "vision.presence"])
def test_two_camera_one_intent_uses_m3_and_removing_camera_preserves_intent(capability):
    value = intent(
        capability,
        kind="physical_area",
        multiple=True,
        association=association(),
        categories=["car"],
    )
    plan = plan_observation(intent=value, configuration=configuration())
    compiled = PipelineGraphCompiler(registry()).compile_many(
        [Pipeline(name="automatic_" + value.id, graph=plan["graph"])]
    )
    assert len(compiled.pipelines) == 1 and len(plan["sources"]) == 2
    assert (
        sum(node.operator_id == "vision.associate_entities" for node in compiled.pipelines[0].nodes)
        == 1
    )
    removed = value.model_copy(
        update={"scope": value.scope.model_copy(update={"excluded_camera_ids": ["b"]})}
    )
    single = plan_observation(intent=removed, configuration=configuration())
    assert removed.id == value.id and len(single["sources"]) == 1
    if capability == "vision.route":
        assert single["reason"] == "multiple_sources_required" and "graph" not in single
    else:
        assert not any(
            node["operator"] == "vision.associate_entities" for node in single["graph"]["nodes"]
        )


def test_unprepared_spatial_scope_never_silently_becomes_whole_camera():
    value = intent("vision.stationary")
    assert (
        plan_observation(intent=value, configuration=configuration())["reason"]
        == "spatial_scope_required"
    )
    value = intent("vision.stationary", kind="physical_area", multiple=True)
    assert (
        plan_observation(intent=value, configuration=configuration())["reason"]
        == "association_preparation_required"
    )
    value.scope.area_id = "removed"
    assert (
        plan_observation(intent=value, configuration=configuration())["reason"]
        == "area_unavailable"
    )


def observed(camera="a", sequence=1, *, lifecycle=Lifecycle.OPEN, entity="vehicle", age=0):
    track = "local-" + camera
    original = packet(camera=camera, stamp=sequence, track=track, frame_tracks=[track])
    return replace(
        original,
        lifecycle=lifecycle,
        payload={
            **original.payload,
            "association": {"scope": "garage", "entity_id": entity},
            "subject": {
                **original.payload["subject"],
                "category": "car",
                "bbox01": [0.2, 0.2, 0.5, 0.8],
            },
            "capture_evidence": {
                **original.payload["capture_evidence"],
                "published_at": time.time() - age,
            },
        },
    )


def test_automatic_result_keeps_observed_duration_through_manual_projection_and_record():
    from types import SimpleNamespace
    from toposync.runtime.pipelines.demands import DemandRequest, ResourceDemandRegistry
    from test_pipeline_notify_timing import sink
    from toposync_ext_vision.activity_evidence import ActivityEvidenceRuntime

    async def scenario():
        planned = plan_observation(intent=intent("vision.presence"), configuration=configuration())
        producer = Pipeline(name="automatic_presence", enabled=False, graph=planned["graph"])
        demands = ResourceDemandRegistry(lambda *_: True, compiler=PipelineGraphCompiler(registry()))
        demands.bind([producer])
        key, (_, output, revision) = next(iter(demands.outputs.items()))
        demand = demands.open("fixture", DemandRequest(
            consumer_id="manual", purpose="manual", result_key=key,
            contract=output.contract, production_revision=revision,
            payload_keys=output.contract.payload_keys,
        ))
        occurrence = FrameOccurrenceRuntime({"categories": ["car"], "minimum_duration_seconds": 1})
        notify, records = sink({"update_interval_seconds": 0, "include_payload_paths": output.contract.payload_keys})
        try:
            for timestamp in (10, 11, 12):
                raw = observed(sequence=timestamp)
                raw = replace(raw, payload={**raw.payload, "frame_ts": timestamp})
                for event in await occurrence.process_packet(raw, None):
                    event = (await ActivityEvidenceRuntime().process_packet(event, None))[0]
                    projected = demands.project(demand.id, event)
                    assert projected is not None
                    assert "frame_occurrence" in projected.payload
                    assert not projected.artifacts
                    await notify.process_packet(projected, SimpleNamespace(pipeline_name="fixture", node_id="record"))
            event = records[-1]["payload"]["event"]
            assert event["duration_status"] == "observed" and event["time_basis"] == "media"
            assert event["duration_seconds"] == 2
            assert records[-1]["payload"]["data"]["frame_occurrence"]["duration_seconds"] == 2
        finally:
            demands.release(demand.id)
            await notify.shutdown()

    asyncio.run(scenario())


def test_frame_duration_requires_fresh_observation_and_never_invents_a_stop(monkeypatch):
    async def scenario():
        runtime = FrameOccurrenceRuntime({"categories": ["car"], "minimum_duration_seconds": 2})
        assert await runtime.process_packet(observed(sequence=1), None) == []
        assert await runtime.process_packet(observed(sequence=2), None) == []
        opened = await runtime.process_packet(observed(sequence=3), None)
        assert len(opened) == 1 and opened[0].lifecycle == Lifecycle.OPEN
        assert "stationary_event" not in opened[0].payload
        assert await runtime.process_packet(observed(sequence=4, age=10), None) == []
        later = time.monotonic() + 10
        with monkeypatch.context() as patch:
            patch.setattr(time, "monotonic", lambda: later)
            closed = await runtime.on_idle(None)
        assert len(closed) == 1 and closed[0].lifecycle == Lifecycle.CLOSE
        assert closed[0].payload["frame_occurrence"]["duration_seconds"] == 2

    asyncio.run(scenario())


def test_entity_activity_deduplicates_views_without_merging_different_entities():
    async def scenario():
        runtime = EntityActivityRuntime({"scope": "garage"})
        first = (await runtime.process_packet(observed(), None))[0]
        second = (await runtime.process_packet(observed("b"), None))[0]
        assert first.lifecycle == Lifecycle.OPEN and second.lifecycle == Lifecycle.UPDATE
        assert first.payload["subject"]["id"] == second.payload["subject"]["id"]
        assert second.payload["entity_activity"]["origins"] == [("a", "a"), ("b", "b")]
        assert await runtime.process_packet(observed("a", lifecycle=Lifecycle.CLOSE), None) == []
        assert await runtime.process_packet(observed("a", sequence=2), None) == []
        different = await runtime.process_packet(observed("a", entity="other"), None)
        assert different == []  # A closed local occurrence cannot be rebound by a queued update.
        last = (await runtime.process_packet(observed("b", lifecycle=Lifecycle.CLOSE), None))[0]
        assert (
            last.lifecycle == Lifecycle.CLOSE
            and last.payload["subject"]["id"] == first.payload["subject"]["id"]
        )

    asyncio.run(scenario())


@pytest.mark.parametrize("kind", ["presence", "stationary"])
def test_derived_episodes_remain_bounded_and_closed_after_many_visits(kind):
    async def scenario():
        producer = (FrameOccurrenceRuntime({"categories": ["car"], "minimum_duration_seconds": 0})
                    if kind == "presence" else StationaryEventRuntime({
                        "min_stationary_seconds": 0, "min_valid_samples": 1,
                        "require_arrival": False, "close_after_moving_seconds": 0,
                    }))
        activity = EntityActivityRuntime({"scope": "garage", "maximum_entities": 2})
        delayed = None
        for episode in range(1200):
            emitted = []
            for inside in (True, False):
                for camera in ("a", "b"):
                    value = observed(camera, sequence=episode * 2 + (1 if inside else 2), lifecycle=Lifecycle.UPDATE)
                    value.payload["world"] = {"x": 0, "z": 0}
                    value.payload["velocity"] = {"valid": True, "stopped": inside, "speed_mps": 0 if inside else 2}
                    if not inside:
                        value.payload["subject"]["bbox01"] = [2, 2, 3, 3]
                    for output in await producer.process_packet(value, None):
                        if delayed is None:
                            delayed = output
                        emitted += await activity.process_packet(output, None)
            assert [p.lifecycle for p in emitted] == [Lifecycle.OPEN, Lifecycle.UPDATE, Lifecycle.CLOSE]
            assert len({p.payload["event_id"] for p in emitted}) == 1
            assert not activity.closed.capacity_reached
            assert len(activity.closed) == 1
        assert not activity.entities
        # Refresh delivery freshness, not the producer's terminal occurrence coordinates.
        replay = replace(delayed, payload={**delayed.payload, "capture_evidence": {
            **delayed.payload["capture_evidence"], "published_at": time.time(),
        }})
        assert await activity.process_packet(replay, None) == []

    asyncio.run(scenario())


def test_route_retains_observed_origin_across_an_explicit_handoff_gap():
    async def scenario():
        runtime = EntityActivityRuntime({"scope": "garage", "mode": "route"})
        assert await runtime.process_packet(observed("a"), None) == []
        assert await runtime.process_packet(observed("a", lifecycle=Lifecycle.CLOSE), None) == []
        assert await runtime.on_idle(None) == []
        [route] = await runtime.process_packet(observed("b", sequence=2), None)
        assert route.lifecycle == Lifecycle.OPEN
        assert route.payload["entity_activity"]["mode"] == "route"
        stale = observed("b", sequence=1, lifecycle=Lifecycle.CLOSE)
        assert await runtime.process_packet(stale, None) == []

    asyncio.run(scenario())


def test_post_tracker_garage_uses_real_m3_stationary_and_one_simulated_notice(tmp_path):
    from pydantic import BaseModel
    from test_config_store_external_edits import _create_store
    from toposync.runtime.pipelines import (
        PipelineRuntimeDependencies,
        SinkRuntime,
        SourceOperatorRuntime,
    )
    from toposync.runtime.pipelines.shared_runtime import PipelineBundleRuntime
    from toposync.runtime.services import ServiceRegistry
    from toposync_ext_home_assistant.pipelines import register_home_assistant_pipeline_operators
    from toposync_ext_vision.association_api import AssociationRepository

    async def scenario():
        store = _create_store(tmp_path)
        await store.save_config(configuration())
        operators = registry()
        register_home_assistant_pipeline_operators(operators)
        calls, receipts = [], []
        completed = asyncio.Event()
        services = ServiceRegistry()
        repository = AssociationRepository(tmp_path / "association")
        services.register("vision.association.store", repository.get)
        services.register("home_assistant.call_service", lambda **kwargs: calls.append(kwargs))

        class SourceConfig(BaseModel):
            camera_id: str = "a"

        class Source(SourceOperatorRuntime):
            def __init__(self, camera):
                self.camera = camera

            async def run(self, context):
                for sequence in range(12):
                    value = observed(self.camera, sequence=sequence + 1)
                    stamp = sequence / 4
                    value = replace(
                        value,
                        lifecycle=Lifecycle.OPEN if sequence == 0 else Lifecycle.UPDATE,
                        payload={
                            **value.payload,
                            "media": {"ts": stamp},
                            "frame_ts": stamp,
                            "event_id": value.payload["subject"]["id"],
                            "world": {"x": 0.5, "z": 0.5},
                            "source": {**value.payload["source"], "clock_domain": "fixture"},
                            "subject": {
                                **value.payload["subject"],
                                "world_anchor": {"x": 0.5, "z": 0.5},
                            },
                        },
                    )
                    await context.emit(value)
                    await context.sleep(0.003)
                await context.cancel_event.wait()

        class Sink(SinkRuntime):
            async def process_packet(self, value, context):
                receipts.append(value)
                if len(value.payload["entity_activity"]["origins"]) == 2:
                    completed.set()
                return []

        operators.register_operator(
            operator_id="test.post_tracker",
            config_model=SourceConfig,
            inputs=[],
            outputs=[{"name": "out"}],
            produces_payload_keys=[
                "subject",
                "source",
                "capture_evidence",
                "mapping",
                "world",
                "frame_ts",
                "camera_id",
            ],
            runtime_factory=lambda config, _: Source(config["camera_id"]),
        )
        operators.register_operator(
            operator_id="test.receipts",
            inputs=[{"name": "in", "required": True}],
            outputs=[],
            share_strategy="never",
            runtime_factory=lambda *_: Sink(),
        )
        value = intent(
            "vision.stationary",
            kind="physical_area",
            multiple=True,
            association=association(),
            categories=["car"],
            minimum_duration_seconds=0.5,
        )
        graph = plan_observation(intent=value, configuration=configuration())["graph"]
        # This fixture begins at the tracker boundary; no source, detector or mapping runtime runs.
        removed = {
            node["id"]
            for node in graph["nodes"]
            if node["operator"] in {"camera.source", "vision.detect", "camera.camera_mapping"}
        }
        graph["nodes"] = [node for node in graph["nodes"] if node["id"] not in removed]
        graph["edges"] = [
            edge
            for edge in graph["edges"]
            if edge["from"]["node"] not in removed and edge["to"]["node"] not in removed
        ]
        for index, camera in enumerate(("a", "b")):
            node = next(node for node in graph["nodes"] if node["id"] == f"camera_{index}_track")
            node.update(operator="test.post_tracker", config={"camera_id": camera})
        graph["nodes"] += [
            {"id": "receipts", "uid": "receipts", "operator": "test.receipts", "config": {}},
            {
                "id": "notify",
                "uid": "notify",
                "operator": "home_assistant.notify",
                "config": {"server_id": "simulated", "notify_service": "notify.fixture"},
            },
        ]
        graph["edges"] += [
            {
                "uid": target,
                "from": {"node": "entity_activity", "port": "out"},
                "to": {"node": target, "port": "in"},
            }
            for target in ("receipts", "notify")
        ]
        compiled = PipelineGraphCompiler(operators).compile_many(
            [Pipeline(name="garage", graph=graph)]
        )
        runtime = PipelineBundleRuntime(
            compiled, operators, PipelineRuntimeDependencies(config_store=store, services=services)
        )
        await runtime.start()
        try:
            try:
                await asyncio.wait_for(completed.wait(), 2)
            except TimeoutError:
                pytest.fail(
                    f"No combined activity: {len(receipts)} receipts; nodes={runtime.snapshot()['runtime']['nodes']!r}"
                )
            for _ in range(50):
                if calls:
                    break
                await asyncio.sleep(0.005)
            assert len(calls) == 1
            assert len({packet.payload["subject"]["id"] for packet in receipts}) == 1
            assert sum(packet.lifecycle == Lifecycle.OPEN for packet in receipts) == 1
            assert all(packet.payload["stationary_event"]["confirmed"] for packet in receipts)
            assert all(
                packet.payload["stationary_event"]["stationary_seconds"] >= 0.5
                for packet in receipts
            )
        finally:
            await runtime.stop()
            await runtime.dependencies.execution_scheduler.shutdown()

    asyncio.run(asyncio.wait_for(scenario(), 5))


def test_targets_expose_places_and_source_references_without_capture_credentials():
    from toposync_ext_cameras.automatic import observation_targets

    config = configuration()
    config.settings.extensions["com.toposync.cameras"]["devices"][0]["onvif"] = {
        "password": "private-secret"
    }
    targets = observation_targets(configuration=config)
    assert {target["scope"]["kind"] for target in targets} == {
        "camera",
        "physical_area",
        "image_region",
    }
    area = next(target for target in targets if target["scope"]["kind"] == "physical_area")
    assert area["composition"] == {"name": "Ground"}
    assert area["area_name"] == "Garage" and area["name"] == "Ground · Garage"
    assert {source["camera_id"] for source in area["sources"]} == {"a", "b"}
    assert "private-secret" not in str(targets)


def test_automatic_area_target_keeps_identity_and_exposes_only_the_composition_label(tmp_path, legacy_automatic, monkeypatch):
    from test_auth_local import _create_client, _setup_owner
    from toposync_ext_cameras.automatic import register_automatic_planner

    with _create_client(tmp_path, monkeypatch) as client:
        _setup_owner(client)
        register_automatic_planner(client.app.state.automatic.services)
        ground = client.get("/api/composition").json()
        ground["meta"] = {"private": "internal data"}
        ground["elements"] = [configuration().compositions[0].elements[0].model_dump(mode="json")]
        client.put("/api/composition", json=ground).raise_for_status()
        snapshot = client.get("/api/automatic").json()
        target, = snapshot["targets"]
        assert target["id"] == "area:ground:garage" and target["name"] == "Térreo · Garage"
        assert target["composition"] == {"name": "Térreo", "default_name_key": "ground"}
        rule, = snapshot["managed"]
        assert rule["composition"] == target["composition"]
        assert rule["camera_name"] == "" and "internal data" not in str(rule)
        assert target["area_name"] == "Garage"
        assert "internal data" not in str(target)
        client.patch("/api/compositions/ground", json={"name": "Térreo"}).raise_for_status()
        snapshot = client.get("/api/automatic").json()
        renamed, = snapshot["targets"]
        assert renamed == {**target, "composition": {"name": "Térreo"}}
        assert snapshot["managed"][0]["composition"] == renamed["composition"]


def test_physical_area_accepts_current_panorama_references_and_rechecks_their_revision():
    from toposync_ext_cameras.automatic import observation_preparation, observation_targets

    config = configuration()
    for element in config.compositions[0].elements[1:]:
        element.props = {"camera_id": element.id, "panorama_mapping": {
            "job_id": "panorama-" + element.id, "revision": 5,
            "source_id": element.id, "status": "ready",
        }}
    activity = intent("vision.presence", kind="physical_area", multiple=True, association=association())
    targets = observation_targets(configuration=config)
    area = next(target for target in targets if target["scope"]["kind"] == "physical_area")
    assert {source["camera_id"] for source in area["sources"]} == {"a", "b"}
    planned = plan_observation(intent=activity, configuration=config)
    assert "graph" in planned
    assert "mapping_is_not_a_coverage_certificate" in planned["limitations"]
    preparation = observation_preparation(intent=activity, configuration=config)
    config.compositions[0].elements[1].props["panorama_mapping"]["revision"] += 1
    assert observation_preparation(intent=activity, configuration=config) != preparation
    config.compositions[0].elements[1].props["panorama_mapping"]["status"] = "draft"
    area = next(target for target in observation_targets(configuration=config)
                if target["scope"]["kind"] == "physical_area")
    assert [source["camera_id"] for source in area["sources"]] == ["b"]


def test_source_preparation_detects_default_removal_clock_and_mapping_changes_without_names_or_credentials():
    from copy import deepcopy
    from toposync_ext_cameras.automatic import observation_preparation, validate_observation_preparation

    config = configuration()
    activity = intent("vision.presence", kind="physical_area", multiple=True, association=association())
    preparation = observation_preparation(intent=activity, configuration=config)
    assert validate_observation_preparation(intent=activity, configuration=config, preparation=preparation)
    renamed = deepcopy(config)
    camera = renamed.settings.extensions["com.toposync.cameras"]["devices"][0]
    camera["name"] = "Renamed"
    camera["sources"][0]["name"] = "Renamed source"
    camera["sources"][0]["origin"] = {"stream_password": "private-secret"}
    assert observation_preparation(intent=activity, configuration=renamed) == preparation
    for change in ("default", "remove", "clock", "mapping", "area", "profile", "endpoint"):
        changed = deepcopy(config)
        camera = changed.settings.extensions["com.toposync.cameras"]["devices"][0]
        if change == "default":
            camera["sources"][0]["is_default"] = False
            camera["sources"].append({"id": "alternate", "is_default": True})
        elif change == "remove":
            camera["enabled"] = False
        elif change == "clock":
            camera["clock_domain"] = "another-clock"
        elif change == "mapping":
            changed.compositions[0].elements[1].props["control_point_sets"][0]["control_points"][0]["world"]["x"] = 0.1
        elif change == "area":
            changed.compositions[0].elements[0].props["vertices"][0]["x"] = 0.1
        elif change == "profile":
            camera["sources"][0]["origin"] = {"profile_token": "another-view"}
        else:
            camera["sources"][0]["origin"] = {"rtsp_url": "rtsp://fixture.invalid/another-view"}
        assert not validate_observation_preparation(intent=activity, configuration=changed, preparation=preparation), change
    original_scope = plan_observation(intent=activity, configuration=config)["graph"]["meta"]["outputs"][0]["production_scope"]
    changed_scope = plan_observation(intent=activity, configuration=changed)["graph"]["meta"]["outputs"][0]["production_scope"]
    assert changed_scope != original_scope
    camera["sources"][0]["origin"]["rtsp_url"] = "rtsp://owner:rotated-password@fixture.invalid/another-view"
    assert plan_observation(intent=activity, configuration=changed)["graph"]["meta"]["outputs"][0]["production_scope"] == changed_scope


@pytest.mark.parametrize("active", [
    {"applies": True, "reason": "composition_changed"},
    {"applies": True, "reason": "panorama_revision_mismatch"},
    {"applies": False},
    {"applies": True},
    {"applies": True, "job": {"id": "replacement", "revision": 5, "source_id": "a"}},
    {"applies": True, "job": {"id": "panorama-a", "revision": 6, "source_id": "a"}},
    RuntimeError("private validation error"),
    None,
])
def test_automatic_rejects_stored_ready_panorama_when_current_mapping_is_unavailable(active):
    from toposync.runtime.services import ServiceRegistry
    from toposync_ext_cameras.automatic import observation_preparation, register_automatic_planner

    config = configuration()
    config.compositions[0].elements[1].props = {"camera_id": "a", "panorama_mapping": {
        "job_id": "panorama-a", "revision": 5, "source_id": "a", "status": "ready",
    }}
    activity = intent("vision.presence", kind="physical_area", multiple=True, association=association())
    services = ServiceRegistry()
    calls = []
    def get_active(**kwargs):
        calls.append(kwargs)
        if isinstance(active, Exception):
            raise active
        return active
    if active is not None:
        services.register("cameras.panorama.get_active", get_active)
    register_automatic_planner(services)
    preparation = observation_preparation(intent=activity, configuration=config)
    result = asyncio.run(services.call("automatic.plan.camera_observation", intent=activity, configuration=config))
    assert "graph" not in result
    assert result["state"] == "unavailable"
    assert result["reason"] == "source_preparation_changed"
    assert "private validation error" not in str(result)
    assert asyncio.run(services.call("automatic.validate.camera_observation", intent=activity,
        configuration=config, preparation=preparation)) is False
    assert all(call == {"camera_id": "a", "source_id": "a", "composition_id": "ground"} for call in calls)


def test_automatic_checks_current_panorama_only_for_mapped_area_sources():
    from toposync.runtime.services import ServiceRegistry
    from toposync_ext_cameras.automatic import observation_preparation, register_automatic_planner

    config = configuration()
    services = ServiceRegistry()
    calls = []
    def get_active(**kwargs):
        calls.append(kwargs)
        return {"applies": True, "job": {"id": "panorama-a", "revision": 5, "source_id": "a"}}
    services.register("cameras.panorama.get_active", get_active)
    register_automatic_planner(services)
    activity = intent("vision.presence", kind="physical_area", multiple=True, association=association())
    assert "graph" in asyncio.run(services.call("automatic.plan.camera_observation", intent=activity, configuration=config))
    assert not calls
    config.compositions[0].elements[1].props = {"camera_id": "a", "panorama_mapping": {
        "job_id": "panorama-a", "revision": 5, "source_id": "a", "status": "ready",
    }}
    preparation = observation_preparation(intent=activity, configuration=config)
    assert "graph" in asyncio.run(services.call("automatic.plan.camera_observation", intent=activity, configuration=config))
    assert asyncio.run(services.call("automatic.validate.camera_observation", intent=activity,
        configuration=config, preparation=preparation)) is True
    assert len(calls) == 2
    calls.clear()
    camera = intent("vision.presence")
    assert "graph" in asyncio.run(services.call("automatic.plan.camera_observation", intent=camera, configuration=config))
    assert not calls


@pytest.mark.parametrize(
    "field,value,reason",
    [
        ("clock_domain", "unknown", "association_clock_unverified"),
        ("clock_uncertainty_seconds", None, "association_uncertainty_unverified"),
        ("position_error_metres", None, "association_uncertainty_unverified"),
        ("coordinate_reference", "other-floor", "association_coordinate_mismatch"),
        ("identity_policy", "keep_confirmed_identity", "anonymous_continuity_required"),
    ],
)
def test_multicamera_preparation_cannot_assume_clock_geometry_or_identity(field, value, reason):
    prepared = association()
    prepared["sources"][0][field] = value
    activity = intent(
        "vision.stationary", kind="physical_area", multiple=True, association=prepared
    )
    result = plan_observation(intent=activity, configuration=configuration())
    assert result["reason"] == reason and "graph" not in result


def test_preparation_requires_connections_and_targets_never_invent_calibration():
    from toposync_ext_cameras.automatic import observation_targets

    prepared = association()
    prepared["transitions"] = []
    activity = intent(
        "vision.stationary", kind="physical_area", multiple=True, association=prepared
    )
    assert (
        plan_observation(intent=activity, configuration=configuration())["reason"]
        == "association_transitions_required"
    )
    area = next(
        target
        for target in observation_targets(configuration=configuration())
        if target["scope"]["kind"] == "physical_area"
    )
    for profile in area["preparations"]["vision.associate_entities"]["sources"]:
        assert profile["clock_uncertainty_seconds"] is None
        assert profile["position_error_metres"] is None
        assert profile["identity_policy"] == "no_identification"


def test_area_requires_shared_service_only_for_selected_shared_sources():
    from toposync_ext_cameras.automatic import register_automatic_planner
    from toposync.runtime.services import ServiceRegistry

    config = configuration()
    services = ServiceRegistry()
    register_automatic_planner(services)
    activity = intent(kind="physical_area")

    def plan():
        return asyncio.run(services.call("automatic.plan.camera_observation", intent=activity, configuration=config))

    assert "graph" in plan()
    camera = config.settings.extensions["com.toposync.cameras"]["devices"][0]
    camera["sources"][0]["ingest"] = {"mode": "centralized"}
    assert plan()["reason"] == "source_ingest_unavailable"
    services.register("streaming.ingest.resolve_camera_source", lambda **kwargs: None)
    assert "graph" in plan()
