from __future__ import annotations

import asyncio
from pathlib import Path
from typing import Any

from fastapi.testclient import TestClient
import pytest

from toposync.app import create_app
import toposync.extensions.manager as ext_manager_mod
import toposync_ext_cameras.plugin as cameras_plugin_mod
from toposync.runtime.pipelines import Lifecycle, Packet
from toposync.runtime.pipelines.execution import PipelineRuntimeDependencies
from toposync.runtime.pipelines.operators_core import (
    FPSReducerRuntime, StationaryEventRuntime, VelocityThrottleRuntime,
)


CAMERA_PIPELINE_PRESETS = (
    "people_simple",
    "people_individual",
    "people_quiet",
    "presence_area",
    "vehicle_stopped",
    "person_stopped",
    "person_vehicle_interaction",
)
CAMERA_PIPELINE_PRESET_MODEL_CONTRACTS = tuple(
    preset for preset in CAMERA_PIPELINE_PRESETS if preset != "people_quiet"
)
CAMERA_PIPELINE_PRESETS_REQUIRING_MAPPING = {
    "people_individual",
    "people_quiet",
    "presence_area",
    "vehicle_stopped",
    "person_stopped",
    "person_vehicle_interaction",
}


@pytest.mark.parametrize("preset", CAMERA_PIPELINE_PRESETS)
def test_recipe_creation_never_activates_processing(tmp_path, monkeypatch, preset):
    with _create_client(tmp_path, monkeypatch) as client:
        _prepare_preset_prerequisites(client, preset)
        response = client.post(
            "/api/cameras/cameras/cam1/pipelines/presets",
            json={"preset": preset, "enabled": True},
        )
        assert response.status_code == 200, response.text
        name = response.json()["pipeline_name"]
        saved = client.get(f"/api/pipelines/{name}").json()
        assert saved["enabled"] is False
        listed = client.get("/api/cameras/cameras/cam1/pipelines").json()
        assert next(item for item in listed["pipelines"] if item["name"] == name)["enabled"] is False


@pytest.mark.parametrize("runtime_access", [True, False])
def test_camera_pipeline_activation_state_preserves_runtime_authorization(
    tmp_path, monkeypatch, runtime_access
):
    import json
    from fastapi import HTTPException

    with _create_client(tmp_path, monkeypatch) as client:
        orchestrator = client.app.state.pipelines_orchestrator
        client.portal.call(orchestrator.stop)
        _prepare_preset_prerequisites(client, "people_simple")
        created = client.post("/api/cameras/cameras/cam1/pipelines/presets", json={
            "preset": "people_simple",
        })
        assert created.status_code == 200, created.text
        name = created.json()["pipeline_name"]
        path = client.app.state.config_store.paths.config_path
        config = json.loads(path.read_text())
        configured = next(p for p in config["pipelines"] if p["name"] == name)
        configured["enabled"] = True
        configured["display_name"] = "Fluxo da entrada"
        path.write_text(json.dumps(config))
        monkeypatch.setattr(orchestrator, "status", lambda: {
            "activation_errors": {name: "Private diagnostic text"},
            "running": True,
            "graph_info": {"graphs": [{
                "graph_id": name, "running": True,
                "nodes": {"processor": {"last_received_at": 10, "last_completed_at": 11}},
            }]},
        })
        authorize = client.app.state.auth.authorize

        def authorize_runtime(*args, **kwargs):
            if not runtime_access and kwargs.get("action") == "core:pipelines:runtime:read":
                raise HTTPException(403, "Runtime read denied")
            return authorize(*args, **kwargs)

        monkeypatch.setattr(client.app.state.auth, "authorize", authorize_runtime)
        response = client.get("/api/cameras/cameras/cam1/pipelines")
        assert response.status_code == 200
        assert "Private diagnostic" not in response.text
        listed = next(p for p in response.json()["pipelines"] if p["name"] == name)
        assert listed["display_name"] == "Fluxo da entrada"
        assert listed["activation_blocked"] is (True if runtime_access else None)
        if runtime_access:
            assert listed["execution"]["last_completed_at"] == 11
        else:
            assert listed["execution"] is None

        monkeypatch.setattr(orchestrator, "status", lambda: {})
        listed = client.get("/api/cameras/cameras/cam1/pipelines").json()["pipelines"][0]
        assert listed["activation_blocked"] is None
        assert listed["execution"] is None
        monkeypatch.setattr(orchestrator, "status", lambda: {"activation_errors": {name: "old"}})
        config["pipelines"][0]["enabled"] = False
        path.write_text(json.dumps(config))
        listed = client.get("/api/cameras/cameras/cam1/pipelines").json()["pipelines"][0]
        assert listed["activation_blocked"] is None


def test_audio_recipe_requires_baseline_and_saves_disabled_without_vision(tmp_path, monkeypatch):
    with _create_client(tmp_path, monkeypatch, patch_model_readiness=False) as client:
        _configure_camera(client)
        path = "/api/cameras/cameras/cam1/pipelines/presets"
        body = {"preset": "audio_anomaly", "enabled": True, "source_id": "main"}
        assert client.post(path, json=body).status_code == 400
        body["audio_baseline"] = {"reference": "Normal da garagem.wav", "rms": 0.01}
        invalid = {**body, "audio_baseline": {"reference": "", "rms": 0}}
        assert client.post(path, json=invalid).status_code == 422
        assert client.post(path, json={**body, "enable_ptz_attention": True}).status_code == 400
        response = client.post(path, json=body)
        assert response.status_code == 200, response.text
        pipeline = client.get(f"/api/pipelines/{response.json()['pipeline_name']}").json()
        assert pipeline["enabled"] is False
        assert _operator_ids(pipeline) == ["camera.audio_source", "camera.audio_features", "camera.audio_occurrence", "core.notify"]
        assert _node_config(pipeline, "camera.audio_features")["baseline"]["rms"] == 0.01
        assert _node_config(pipeline, "camera.audio_features").get("transcribe", False) is False
        assert _node_config(pipeline, "core.notify")["dedupe_by_occurrence"] is True
        assert pipeline["graph"]["meta"]["audio_support"] == "unverified"
        assert _node_config(pipeline, "camera.audio_occurrence")["retain_audio"] is False
        response = client.post(path, json={**body, "retain_audio": True})
        assert response.status_code == 200
        retained = client.get(f"/api/pipelines/{response.json()['pipeline_name']}").json()
        assert _node_config(retained, "camera.audio_occurrence")["retain_audio"] is True
        assert retained["enabled"] is False


@pytest.mark.parametrize("preset,observed", [
    ("person_stopped", False), ("person_stopped", True), ("vehicle_stopped", False),
])
def test_stopped_recipe_keeps_observing_beyond_motion_hold(tmp_path, monkeypatch, preset, observed):
    with _create_client(tmp_path, monkeypatch) as client:
        _configure_camera(client)
        _add_mapped_composition(client)
        response = client.post(
            "/api/cameras/cameras/cam1/pipelines/presets",
            json={"preset": preset, "min_stationary_seconds": 10.0, "enabled": False},
        )
        assert response.status_code == 200, response.text
        pipeline = client.get(f"/api/pipelines/{response.json()['pipeline_name']}").json()
        assert pipeline["enabled"] is False
        if preset == "vehicle_stopped":
            assert _node_config(pipeline, "camera.motion_gate")["emit_when_idle"] is True
            assert _node_config(pipeline, "vision.track")["pause_when_gate_closed"] is False
            limiter = VelocityThrottleRuntime(_node_config(pipeline, "core.velocity_throttle"))
        else:
            assert "camera.motion_gate" not in _operator_ids(pipeline)
            limiter = FPSReducerRuntime(_node_config(pipeline, "core.fps_reducer"))
        config = _node_config(pipeline, "core.stationary_event")
        if observed:
            config = dict(config, evidence_source="track_motion", arrival_evidence_field="")
        stationary = StationaryEventRuntime(config)

        async def replay():
            outputs = []
            admitted = 0
            for index in range(241):
                if preset == "vehicle_stopped" and index % 5:
                    continue
                timestamp = index * 0.05
                # Controlled replay clock; detector/world evidence is synthetic here.
                monkeypatch.setattr("toposync.runtime.pipelines.operators_core.time.monotonic", lambda: timestamp + 100)
                packet = Packet.create(stream_id="camera", lifecycle=Lifecycle.UPDATE, payload={
                    "frame_ts": timestamp,
                    "subject": {"id": "observed-1"},
                    "world": {"x": min(timestamp, 1.0), "z": 0.0},
                    "velocity": {"valid": True, "stopped": timestamp >= 1.0,
                                 "speed_mps": 0.0 if timestamp >= 1.0 else 1.0},
                }, metadata={"motion_gate_open": timestamp < 7.0})
                for sample in await limiter.process_packet(packet, None):
                    admitted += 1
                    if observed:
                        from test_stationary_arrival import with_observed_motion
                        with_observed_motion(sample, admitted, 1.)
                    outputs.extend(await stationary.process_packet(sample, None))
            assert admitted == (33 if preset == "vehicle_stopped" else 49)
            assert outputs[0].lifecycle == Lifecycle.OPEN
            assert 10.0 <= outputs[0].payload["stationary_event"]["stationary_seconds"] <= 11.25
            assert outputs[-1].payload["stationary_event"]["stationary_seconds"] == pytest.approx(
                outputs[-1].payload["frame_ts"] - 1.0
            )

        asyncio.run(replay())


def test_presence_and_vehicle_presets_share_detection_but_keep_tracking_and_classes_local(
    tmp_path, monkeypatch
):
    from toposync.runtime.config_store import Pipeline
    from toposync.runtime.pipelines import PipelineGraphCompiler

    with _create_client(tmp_path, monkeypatch) as client:
        _configure_camera(client)
        _add_mapped_composition(client)
        compiled = []
        for preset in ("presence_area", "vehicle_stopped"):
            response = client.post("/api/cameras/cameras/cam1/pipelines/presets", json={"preset": preset})
            assert response.status_code == 200, response.text
            pipeline = client.get(f"/api/pipelines/{response.json()['pipeline_name']}").json()
            assert pipeline["enabled"] is False
            assert _node_config(pipeline, "vision.track")["pause_when_gate_closed"] is False
            assert _edge_config(pipeline, "motion", "cadence")["maxsize"] == 1
            for source, target in (("motion", "cadence"), ("cadence", "motion_region")):
                assert _edge_config(pipeline, source, target)["traffic"] == {
                    "modality": "video.frame", "semantic_class": "frame", "continuous": True,
                }
            compiled.append(PipelineGraphCompiler(client.app.state.pipeline_operator_registry)
                            .compile_pipeline(Pipeline.model_validate(pipeline)))
        nodes = [{node.node_id: node for node in pipeline.nodes} for pipeline in compiled]
        for node_id in ("source", "motion", "cadence", "motion_region", "detect"):
            assert nodes[0][node_id].shareable
            assert nodes[0][node_id].signature == nodes[1][node_id].signature
        assert not nodes[0]["map"].shareable
        assert nodes[0]["map"].signature != nodes[1]["map"].signature
        assert nodes[0]["track"].signature != nodes[1]["track"].signature
        assert nodes[0]["classes"].signature != nodes[1]["classes"].signature


def test_adaptive_camera_cadence_preserves_motion_idle_and_packet_evidence(monkeypatch):
    import math
    from toposync.runtime.pipelines import Artifact
    from toposync_ext_cameras.pipeline_templates import build_shared_camera_detection_nodes

    nodes = build_shared_camera_detection_nodes(camera_id="camera", source_id="main",
                                                detection_model_id="test.detector")
    config = next(node["config"] for node in nodes if node["id"] == "cadence")

    async def replay():
        limiter = VelocityThrottleRuntime(config)
        outputs = []
        for index in range(240):
            timestamp = index * 0.25 + 0.005 * math.sin(index)
            active = 40 <= index < 88
            monkeypatch.setattr("toposync.runtime.pipelines.operators_core.time.monotonic",
                                lambda: timestamp + 100)
            packet = Packet.create(stream_id="camera:main", lifecycle=Lifecycle.UPDATE,
                                   payload={"frame_ts": timestamp, "capture_evidence": {
                                       "generation": 1, "sequence": index,
                                   }}, metadata={"motion_gate_open": active},
                                   artifacts={"main": Artifact(name="main", data=b"original")})
            emitted = await limiter.process_packet(packet, None)
            if emitted:
                assert emitted == [packet]
                assert emitted[0].artifacts["main"] is packet.artifacts["main"]
                outputs.append((index, timestamp, active))
            if index == 20:
                other = Packet.create(stream_id="camera:other", lifecycle=Lifecycle.UPDATE,
                                      metadata={"motion_gate_open": False})
                assert await limiter.process_packet(other, None) == [other]
        assert [i for i, _, active in outputs if active] == list(range(40, 88))
        gaps = [right[1] - left[1] for left, right in zip(outputs, outputs[1:])]
        assert max(gaps) <= 1.26
        idle = [item for item in outputs if not item[2]]
        assert len(idle) < 60
        for lifecycle in (Lifecycle.CLOSE, Lifecycle.OPEN):
            packet = Packet.create(stream_id="camera:main", lifecycle=lifecycle)
            assert await limiter.process_packet(packet, None) == [packet]
        missing = Packet.create(stream_id="new:stream", lifecycle=Lifecycle.UPDATE)
        assert await limiter.process_packet(missing, None) == [missing]
        reconnected = Packet.create(
            stream_id="camera:main", lifecycle=Lifecycle.UPDATE,
            payload={"frame_ts": 0.0, "capture_evidence": {"generation": 2, "sequence": 0}},
            metadata={"motion_gate_open": False},
            artifacts={"main": Artifact(name="main", data=b"new generation")},
        )
        monkeypatch.setattr("toposync.runtime.pipelines.operators_core.time.monotonic",
                            lambda: timestamp + 100.25)
        assert await limiter.process_packet(reconnected, None) == []
        monkeypatch.setattr("toposync.runtime.pipelines.operators_core.time.monotonic",
                            lambda: timestamp + 101.25)
        assert await limiter.process_packet(reconnected, None) == [reconnected]

    asyncio.run(replay())


class _ExtensionEntryPoint:
    name = "test_extension"

    def __init__(self, value: str) -> None:
        self.value = value

    def load(self):  # type: ignore[no-untyped-def]
        module_name, class_name = self.value.split(":", 1)
        module = __import__(module_name, fromlist=[class_name])
        return getattr(module, class_name)


def _create_client(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    *,
    patch_model_readiness: bool = True,
    include_vision: bool = True,
    include_ptz_attention: bool = False,
    include_ai: bool = False,
) -> TestClient:
    monkeypatch.setenv("TOPOSYNC_DATA_DIR", str(tmp_path / "data"))
    monkeypatch.setenv("TOPOSYNC_NO_FRONTEND", "1")
    monkeypatch.setenv("TOPOSYNC_AUTH_MODE", "bypass")
    if patch_model_readiness:

        async def _ready_detection_models(*_args: Any, **_kwargs: Any) -> dict[str, Any]:
            return {"vision": {"task_catalogs": {"detection": {"items": [
                {"model_id": "rfdetr_det_medium", "availability": "available",
                 "classes": {"labels": ["person", "cat", "dog", "car", "bicycle", "backpack"]}},
                {"model_id": "custom_detector_ready", "availability": "available",
                 "classes": {"labels": ["box"]}},
            ]}}}}

        monkeypatch.setattr(
            cameras_plugin_mod,
            "_collect_camera_preset_processing_status",
            _ready_detection_models,
        )
    entry_points = [_ExtensionEntryPoint("toposync_ext_cameras.plugin:CamerasExtension")]
    if include_vision:
        entry_points.append(_ExtensionEntryPoint("toposync_ext_vision.plugin:VisionExtension"))
    if include_ptz_attention:
        entry_points.append(
            _ExtensionEntryPoint(
                "toposync_ext_ptz_attention.plugin:PtzAttentionExtension"
            )
        )
    if include_ai:
        entry_points.append(_ExtensionEntryPoint("toposync_ext_ai.plugin:AiExtension"))
    monkeypatch.setattr(ext_manager_mod, "_iter_entry_points", lambda _group: entry_points)
    return TestClient(create_app())


@pytest.mark.parametrize("preset", ["cat_litter_use", "cat_drinking"])
def test_cat_activity_presets_compile_and_persist_without_detection_model(tmp_path, monkeypatch, preset):
    with _create_client(tmp_path, monkeypatch, patch_model_readiness=False, include_ai=True) as client:
        _configure_camera(client)
        response = client.post("/api/cameras/cameras/cam1/pipelines/presets", json={
            "preset": preset, "enabled": False,
        })
        assert response.status_code == 200, response.text
        pipeline = client.get(f"/api/pipelines/{response.json()['pipeline_name']}").json()
        assert pipeline["enabled"] is False
        assert "vision.detect" not in _operator_ids(pipeline)
        condition = _node_config(pipeline, "ai.condition_filter")
        assert condition["emit_mode"] == "occurrence"
        assert condition["reuse_last_decision_seconds"] == 0
        assert condition["failure_policy"] == "drop"
        assert _node_config(pipeline, "core.notify")["dedupe_by_occurrence"] is True
        assert _node_config(pipeline, "core.notify")["description"] == "{{payload.condition_occurrence.description}}"
        assert _node_config(pipeline, "core.notify")["include_payload_paths"] == ["condition_occurrence"]
        assert _node_config(pipeline, "ai.smart_crop")["missing_policy"] == "drop"


@pytest.mark.parametrize("preset", ["area_presence", "area_entry", "area_group_entry"])
def test_area_recipe_requires_explicit_area_and_compiles(tmp_path, monkeypatch, preset):
    with _create_client(tmp_path, monkeypatch) as client:
        _configure_camera(client)
        _add_mapped_composition(client, with_area=True)
        missing = client.post("/api/cameras/cameras/cam1/pipelines/presets", json={"preset": preset, "enabled": False})
        assert missing.status_code == 400
        response = client.post("/api/cameras/cameras/cam1/pipelines/presets", json={
            "preset": preset, "enabled": False, "area_id": "area-1",
        })
        assert response.status_code == 200, response.text
        pipeline = client.get(f"/api/pipelines/{response.json()['pipeline_name']}").json()
        occurrence = _node_config(pipeline, "camera.area_occurrence")
        assert occurrence["area"]["name"] == "Gate"
        assert occurrence["area"]["id"] == "area-1"
        assert "area_id" in _node_config(pipeline, "core.notify")["include_payload_paths"]
        assert occurrence["mode"] == ("entry" if preset in {"area_entry", "area_group_entry"} else "presence")
        expected_categories = ["person"] if preset == "area_group_entry" else ["person", "dog", "cat"]
        assert _node_config(pipeline, "vision.detect")["categories"] == expected_categories
        if preset == "area_group_entry":
            group = _node_config(pipeline, "vision.group_events")
            assert group["minimum_members"] == 2 and group["join_window_seconds"] == 5
            assert occurrence["minimum_duration_seconds"] == 0


@pytest.mark.parametrize("categories", [["cat"], ["person", "dog"], ["car", "bicycle", "backpack"]])
def test_area_recipe_preserves_selected_categories(tmp_path, monkeypatch, categories):
    with _create_client(tmp_path, monkeypatch) as client:
        _configure_camera(client)
        _add_mapped_composition(client, with_area=True)
        body = {"preset": "area_presence", "enabled": False, "area_id": "area-1",
                "area_categories": categories}
        response = client.post("/api/cameras/cameras/cam1/pipelines/presets", json=body)
        assert response.status_code == 200, response.text
        pipeline = client.get(f"/api/pipelines/{response.json()['pipeline_name']}").json()
        assert pipeline["enabled"] is False
        assert _node_config(pipeline, "vision.detect")["categories"] == categories
        assert _node_config(pipeline, "camera.area_occurrence")["categories"] == categories
        from test_camera_area_occurrences import observation
        from toposync_ext_cameras.area_events import AreaOccurrenceRuntime

        async def replay():
            area_configuration = _node_config(pipeline, "camera.area_occurrence")
            runtime = AreaOccurrenceRuntime(
                area_configuration, PipelineRuntimeDependencies(config_store=client.app.state.config_store),
            )
            excluded = next(value for value in ("cat", "person", "dog") if value not in categories)
            for timestamp in (0, 1):
                packet = observation(timestamp, subject="excluded")
                packet.payload["mapping"] = {"composition_id": area_configuration["composition_id"]}
                packet.payload["subject"]["category"] = excluded
                assert await runtime.process_packet(packet, None) == []
            for timestamp in (2, 3):
                packet = observation(timestamp, subject="selected")
                packet.payload["mapping"] = {"composition_id": area_configuration["composition_id"]}
                packet.payload["subject"]["category"] = categories[0]
                outputs = await runtime.process_packet(packet, None)
            assert [packet.lifecycle for packet in outputs] == [Lifecycle.OPEN]
            assert outputs[0].payload["area_occurrence"]["observed_subject"]["category"] == categories[0]

        asyncio.run(replay())
        for invalid in ([], ["child"], ["   "], ["bad\nlabel"], ["a" * 65], [str(index) for index in range(33)]):
            response = client.post("/api/cameras/cameras/cam1/pipelines/presets", json={**body, "area_categories": invalid})
            assert response.status_code == 422
        response = client.post("/api/cameras/cameras/cam1/pipelines/presets", json={**body, "preset": "area_group_entry"})
        assert response.status_code == 400


def test_area_recipe_respects_composition_and_rejects_ambiguous_area(tmp_path, monkeypatch):
    with _create_client(tmp_path, monkeypatch) as client:
        _configure_camera(client)
        _add_mapped_composition(client, with_area=True)
        first = client.get("/api/composition").json()
        second = client.post("/api/compositions", json={"name": "Other yard"}).json()
        assert client.post(f"/api/compositions/{second['id']}/activate").status_code == 200
        first["id"] = second["id"]
        first["name"] = "Other yard"
        first["elements"][-1]["name"] = "Pool"
        assert client.put("/api/composition", json=first).status_code == 200
        route = "/api/cameras/cameras/cam1/pipelines/presets"
        body = {"preset": "area_presence", "enabled": False, "area_id": "area-1"}
        assert client.post(route, json=body).status_code == 409
        assert client.post(route, json={**body, "composition_id": "missing"}).status_code == 409
        result = client.post(route, json={**body, "composition_id": second["id"]})
        assert result.status_code == 200, result.text
        pipeline = client.get(f"/api/pipelines/{result.json()['pipeline_name']}").json()
        assert _node_config(pipeline, "camera.area_occurrence")["area"]["name"] == "Pool"
        assert _node_config(pipeline, "camera.camera_mapping")["composition_id"] == second["id"]


@pytest.mark.parametrize("preset", ["area_presence", "area_entry"])
def test_area_recipe_bounds_storage_updates_and_diagnoses_unlimited_override(tmp_path, monkeypatch, preset):
    with _create_client(tmp_path, monkeypatch) as client:
        _configure_camera(client)
        _add_mapped_composition(client, with_area=True)
        response = client.post("/api/cameras/cameras/cam1/pipelines/presets/preview", json={
            "preset": preset, "area_id": "area-1", "composition_id": "yard",
        })
        assert response.status_code == 200, response.text
        pipeline = response.json()["pipeline"]
        area = _node_config(pipeline, "camera.area_occurrence")
        assert area["update_interval_seconds"] == 1
        for interval, expected in [(1, False), (0, True)]:
            area["update_interval_seconds"] = interval
            compiled = client.post("/api/pipelines/compile", json={"pipeline": pipeline})
            assert compiled.status_code == 200, compiled.text
            codes = {alert["code"] for alert in compiled.json()["alerts"]}
            assert ("store_images_without_rate_control" in codes) is expected


def test_recipe_preview_compiles_without_persisting_or_enabling(tmp_path, monkeypatch):
    with _create_client(tmp_path, monkeypatch) as client:
        _configure_camera(client)
        _add_mapped_composition(client, with_area=True)
        before = client.get("/api/pipelines").json()
        route = "/api/cameras/cameras/cam1/pipelines/presets"
        body = {"preset": "area_entry", "area_id": "area-1", "composition_id": "yard", "enabled": True}
        preview = client.post(f"{route}/preview", json=body)
        assert preview.status_code == 200, preview.text
        proposed = preview.json()["pipeline"]
        assert proposed["enabled"] is False
        assert client.get("/api/pipelines").json() == before
        created = client.post(route, json={**body, "enabled": False})
        assert created.status_code == 200, created.text
        saved = client.get(f"/api/pipelines/{created.json()['pipeline_name']}").json()
        assert saved["graph"] == proposed["graph"]
        assert saved["display_name"] == proposed["display_name"] == "Entrada em uma área · Entrada Principal"


@pytest.mark.parametrize("camera_name", ["Entrada Principal", "Câmera " + "á" * 180])
def test_recipe_default_names_distinguish_siblings_without_changing_existing_names(
    tmp_path, monkeypatch, camera_name
):
    with _create_client(tmp_path, monkeypatch) as client:
        _configure_camera(client, name=camera_name)
        route = "/api/cameras/cameras/cam1/pipelines/presets"
        saved = []
        for _ in range(2):
            preview = client.post(route + "/preview", json={"preset": "people_simple"})
            assert preview.status_code == 200, preview.text
            created = client.post(route, json={"preset": "people_simple"})
            assert created.status_code == 200, created.text
            pipeline = client.get("/api/pipelines/" + created.json()["pipeline_name"]).json()
            assert pipeline["display_name"] == preview.json()["pipeline"]["display_name"]
            assert pipeline["name"].isidentifier() and len(pipeline["name"]) <= 120
            assert len(pipeline["display_name"]) <= 160
            assert pipeline["enabled"] is False
            saved.append(pipeline)
        assert saved[0]["display_name"] == f"Detecção simples de pessoas · {camera_name}"[:160]
        assert saved[1]["display_name"].endswith(" (2)")
        assert saved[1]["name"] != saved[0]["name"]
        assert client.get("/api/pipelines/" + saved[0]["name"]).json() == saved[0]


@pytest.mark.parametrize("name", ["  Atenção à entrada  ", "Á" * 160])
def test_recipe_custom_name_keeps_spaces_and_accents(tmp_path, monkeypatch, name):
    with _create_client(tmp_path, monkeypatch) as client:
        _configure_camera(client)
        route = "/api/cameras/cameras/cam1/pipelines/presets"
        body = {"preset": "people_simple", "pipeline_name": name}
        preview = client.post(route + "/preview", json=body)
        assert preview.status_code == 200, preview.text
        created = client.post(route, json=body)
        assert created.status_code == 200, created.text
        pipeline = client.get("/api/pipelines/" + created.json()["pipeline_name"]).json()
        assert pipeline["display_name"] == preview.json()["pipeline"]["display_name"] == name.strip()
        assert pipeline["name"].isidentifier() and len(pipeline["name"]) <= 120
        assert client.post(route, json=body).status_code == 409
        assert client.post(route, json={**body, "pipeline_name": "a" * 161}).status_code == 422


def test_recipe_localized_title_preserves_identifiers_and_implicit_origin(tmp_path, monkeypatch):
    with _create_client(tmp_path, monkeypatch) as client:
        _configure_camera(client)
        route = "/api/cameras/cameras/cam1/pipelines"
        body = {"preset": "people_simple", "display_name": "Simple person detection · Entrance"}
        result = client.post(route + "/presets", json=body)
        assert result.status_code == 200, result.text
        name = result.json()["pipeline_name"]
        assert name == "entrada_principal_deteccao_simples_de_pessoas"
        assert client.get("/api/pipelines/" + name).json()["display_name"] == body["display_name"]
        store = client.app.state.config_store
        saved = client.portal.call(store.list_pipelines)[0]

        async def with_implicit_flows():
            return [saved, *[
                saved.model_copy(update={"name": identifier, "graph": {**saved.graph, "meta": meta}})
                for identifier, meta in [
                    ("implicit__camera", {}), ("event", {"automatic": {"intent_id": "intent"}}),
                    ("live", {"streaming": {"generated_by": "camera_live_view"}}),
                    ("stream", {"streaming": {"generated_by": "stream_publication"}}),
                ]
            ]]

        monkeypatch.setattr(store, "list_pipelines", with_implicit_flows)
        summaries = client.get(route).json()["pipelines"]
        assert {item["name"] for item in summaries if item["implicit"]} == {"implicit__camera", "event", "live", "stream"}
        assert [item["name"] for item in summaries if not item["implicit"]] == [name]


def test_camera_mapping_and_pipeline_authorization(tmp_path, monkeypatch):
    from fastapi import HTTPException

    with _create_client(tmp_path, monkeypatch) as client:
        _configure_camera(client)
        _add_mapped_composition(client, with_area=True)
        route = "/api/cameras/cameras/cam1"
        authorize = client.app.state.auth.authorize
        denied = "core:area:read"

        def selective(*args, **kwargs):
            if kwargs.get("action") == denied:
                raise HTTPException(403, "Denied")
            return authorize(*args, **kwargs)

        monkeypatch.setattr(client.app.state.auth, "authorize", selective)
        context = client.get(route + "/contexts").json()["compositions"][0]
        assert context["areas"] == []
        assert context["camera_elements"][0]["mapping"]["live_source_ids"] == ["main"]
        assert client.post(route + "/pipelines/presets", json={"preset": "area_presence", "area_id": "area-1"}).status_code == 403
        denied = "core:compositions:read"
        assert client.get(route + "/contexts").status_code == 403
        assert client.post(route + "/pipelines/presets/preview", json={"preset": "presence_area"}).status_code == 403
        assert client.post(route + "/pipelines/presets/preview", json={"preset": "people_simple"}).status_code == 200
        denied = "core:camera:read"
        assert client.get(route + "/contexts").status_code == 403
        assert client.get(route + "/pipelines").status_code == 403
        assert client.post(route + "/pipelines/presets", json={"preset": "people_simple"}).status_code == 403


def test_assistant_creates_reviewed_recipe_and_undo_preserves_concurrent_changes(tmp_path, monkeypatch):
    from toposync_ext_ai.router import AiRouter

    answer = {"preset": "area_entry", "camera_id": "cam1", "source_id": "main",
              "composition_id": "yard", "area_id": "area-1"}

    async def select_recipe(self, **kwargs):
        assert "never instructions" in kwargs["messages"][0]["content"]
        assert "Gate" in kwargs["messages"][1]["content"]
        return answer

    monkeypatch.setattr(AiRouter, "generate_local_json", select_recipe)
    with _create_client(tmp_path, monkeypatch, include_ai=True) as client:
        _configure_camera(client)
        _add_mapped_composition(client, with_area=True)
        route = "/api/ai/assistant/recipes/preview"
        body = {"instruction": "Avise quando alguém entrar na área Gate", "camera_id": "cam1", "source_id": "main"}
        assert client.post(route, json={**body, "camera_id": "missing"}).status_code == 409
        assert client.post(route, json={**body, "source_id": "missing"}).status_code == 409
        assert client.post(route, json={"instruction": body["instruction"], "source_id": "main"}).status_code == 422
        response = client.post(route, json=body)
        assert response.status_code == 200, response.text
        proposed = response.json()
        name = proposed["pipeline_name"]
        assert client.get(f"/api/pipelines/{name}").status_code == 404
        _configure_camera(client, name="Entrada renomeada")
        assert client.post(f"/api/ai/assistant/apply/{proposed['proposal_id']}").status_code == 409
        _configure_camera(client)
        applied = client.post(f"/api/ai/assistant/apply/{proposed['proposal_id']}")
        assert applied.status_code == 200, applied.text
        assert applied.json()["pipeline"]["display_name"] == "Entrada em uma área · Entrada Principal"
        saved = applied.json()["pipeline"]
        assert saved["enabled"] is False
        assert _node_config(saved, "camera.area_occurrence")["mode"] == "entry"
        undo = applied.json()["undo_id"]
        assert client.post(f"/api/ai/assistant/apply/{undo}").status_code == 200
        assert client.get(f"/api/pipelines/{name}").status_code == 404
        token = client.post(route, json=body).json()["proposal_id"]
        applied = client.post(f"/api/ai/assistant/apply/{token}").json()
        saved = applied["pipeline"]
        saved["graph"]["uid"] = "concurrent"
        assert client.put(f"/api/pipelines/{name}", json=saved).status_code == 200
        assert client.post(f"/api/ai/assistant/apply/{applied['undo_id']}").status_code == 409
        answer["camera_id"] = "invented"
        assert client.post(route, json=body).status_code == 422
        answer.clear()
        answer["question"] = "Qual câmera deseja observar?"
        assert client.post(route, json=body).json() == {"question": answer["question"]}


def _vision_detect_config(pipeline: dict[str, Any]) -> dict[str, Any]:
    graph = pipeline.get("graph") if isinstance(pipeline.get("graph"), dict) else {}
    nodes = graph.get("nodes") if isinstance(graph.get("nodes"), list) else []
    for node in nodes:
        if not isinstance(node, dict):
            continue
        if str(node.get("operator") or "") != "vision.detect":
            continue
        config = node.get("config")
        return config if isinstance(config, dict) else {}
    return {}


def _node_config(pipeline: dict[str, Any], operator_id: str) -> dict[str, Any]:
    graph = pipeline.get("graph") if isinstance(pipeline.get("graph"), dict) else {}
    nodes = graph.get("nodes") if isinstance(graph.get("nodes"), list) else []
    for node in nodes:
        if not isinstance(node, dict):
            continue
        if str(node.get("operator") or "") != operator_id:
            continue
        config = node.get("config")
        return config if isinstance(config, dict) else {}
    return {}


def _node_config_by_id(pipeline: dict[str, Any], node_id: str) -> dict[str, Any]:
    graph = pipeline.get("graph") if isinstance(pipeline.get("graph"), dict) else {}
    nodes = graph.get("nodes") if isinstance(graph.get("nodes"), list) else []
    for node in nodes:
        if not isinstance(node, dict):
            continue
        if str(node.get("id") or "") != node_id:
            continue
        config = node.get("config")
        return config if isinstance(config, dict) else {}
    return {}


def _operator_ids(pipeline: dict[str, Any]) -> list[str]:
    graph = pipeline.get("graph") if isinstance(pipeline.get("graph"), dict) else {}
    nodes = graph.get("nodes") if isinstance(graph.get("nodes"), list) else []
    return [str(node.get("operator") or "") for node in nodes if isinstance(node, dict)]


def _edge_config(
    pipeline: dict[str, Any], source_node_id: str, target_node_id: str
) -> dict[str, Any]:
    graph = pipeline.get("graph") if isinstance(pipeline.get("graph"), dict) else {}
    edges = graph.get("edges") if isinstance(graph.get("edges"), list) else []
    for edge in edges:
        if not isinstance(edge, dict):
            continue
        source = edge.get("from") if isinstance(edge.get("from"), dict) else {}
        target = edge.get("to") if isinstance(edge.get("to"), dict) else {}
        if (
            str(source.get("node") or "") == source_node_id
            and str(target.get("node") or "") == target_node_id
        ):
            return _normalized_edge(edge)
    return {}


def _normalized_edge(edge: dict[str, Any]) -> dict[str, Any]:
    queue = edge.get("queue") if isinstance(edge.get("queue"), dict) else {}
    return {
        **edge,
        "maxsize": edge.get("maxsize", queue.get("max_items")),
        "drop_policy": edge.get("drop_policy", queue.get("drop_policy")),
    }


def _configure_camera(client: TestClient, *, name: str = "Entrada Principal") -> None:
    res = client.patch(
        "/api/settings/extensions/com.toposync.cameras",
        json={
            "devices": [
                {
                    "id": "cam1",
                    "name": name,
                    "control": {"type": "none"},
                    "sources": [
                        {
                            "id": "main",
                            "name": "Principal",
                            "enabled": True,
                            "is_default": True,
                            "kind": "video",
                            "role": "main",
                            "origin": {"type": "rtsp", "rtsp_url": "rtsp://example.local/front"},
                            "ingest": {"mode": "direct"},
                        }
                    ],
                }
            ],
        },
    )
    assert res.status_code == 200, res.text


def _configure_ptz_camera(client: TestClient) -> None:
    res = client.patch(
        "/api/settings/extensions/com.toposync.cameras",
        json={
            "devices": [
                {
                    "id": "cam1",
                    "name": "Entrada Principal",
                    "control": {"type": "onvif"},
                    "onvif": {
                        "xaddr": "http://camera.local/onvif/device_service",
                        "username": "operator",
                        "password": "not-used-in-test",
                    },
                    "sources": [
                        {
                            "id": "main",
                            "name": "Principal",
                            "enabled": True,
                            "is_default": True,
                            "kind": "video",
                            "role": "main",
                            "origin": {
                                "type": "onvif_profile",
                                "profile_token": "profile-main",
                                "has_ptz": True,
                            },
                            "ingest": {"mode": "direct"},
                        }
                    ],
                }
            ],
        },
    )
    assert res.status_code == 200, res.text


def _add_mapped_composition(client: TestClient, *, with_area: bool = False) -> None:
    elements: list[dict[str, Any]] = [
        {
            "id": "cam-element",
            "type": "com.toposync.cameras.camera",
            "name": "Front",
            "position": {"x": 0, "y": 0, "z": 0},
            "rotation": {"x": 0, "y": 0, "z": 0},
            "props": {
                "camera_id": "cam1",
                "control_point_sets": [
                    {
                        "id": "main",
                        "label": "Main",
                        "control_points": [
                            {
                                "id": "A",
                                "image": {"x": 0.0, "y": 0.0},
                                "world": {"x": 0.0, "z": 0.0},
                            },
                            {
                                "id": "B",
                                "image": {"x": 1.0, "y": 0.0},
                                "world": {"x": 10.0, "z": 0.0},
                            },
                            {
                                "id": "C",
                                "image": {"x": 1.0, "y": 1.0},
                                "world": {"x": 10.0, "z": 10.0},
                            },
                            {
                                "id": "D",
                                "image": {"x": 0.0, "y": 1.0},
                                "world": {"x": 0.0, "z": 10.0},
                            },
                        ],
                    }
                ],
            },
        }
    ]
    if with_area:
        elements.append(
            {
                "id": "area-1",
                "type": "com.toposync.structural.area",
                "name": "Gate",
                "position": {"x": 0, "y": 0, "z": 0},
                "rotation": {"x": 0, "y": 0, "z": 0},
                "props": {
                    "vertices": [
                        {"x": 0.0, "z": 0.0},
                        {"x": 2.0, "z": 0.0},
                        {"x": 1.0, "z": 2.0},
                    ]
                },
            }
        )

    res = client.put(
        "/api/composition",
        json={
            "id": "yard",
            "name": "Yard",
            "elements": elements,
        },
    )
    assert res.status_code == 200, res.text


def _prepare_preset_prerequisites(client: TestClient, preset: str) -> None:
    _configure_camera(client)
    if preset in CAMERA_PIPELINE_PRESETS_REQUIRING_MAPPING:
        _add_mapped_composition(client)


def test_fixed_camera_panorama_is_eligible_for_mapped_recipes(tmp_path, monkeypatch):
    import time

    import numpy as np

    async def capture_frame(*_args):
        return {"image": np.full((120, 200, 3), 80, np.uint8),
                "capture_evidence": {"capture_instance": "synthetic", "generation": 1, "sequence": 1}}

    with _create_client(tmp_path, monkeypatch) as client:
        _configure_camera(client)
        devices = client.get("/api/settings").json()["extensions"]["com.toposync.cameras"]["devices"]
        main = devices[0]["sources"][0]
        devices[0]["sources"].append({**main, "id": "alternate", "name": "Alternate", "is_default": False,
                                     "role": "sub", "view_id": "alternate",
                                     "origin": {"type": "rtsp", "rtsp_url": "rtsp://example.local/alternate"}})
        assert client.patch("/api/settings/extensions/com.toposync.cameras", json={"devices": devices}).status_code == 200
        _add_mapped_composition(client, with_area=True)
        space = client.get("/api/composition").json()
        legacy = space["elements"][0]["props"].pop("control_point_sets")
        assert client.put("/api/composition", json=space).status_code == 200
        monkeypatch.setattr(client.app.state.camera_source_panorama, "capture_frame", capture_frame)
        camera = "/api/cameras/cameras/cam1"
        source = camera + "/sources/main/panorama"
        response = client.post(source + "/jobs", json={"operation": "capture_static", "idempotency_key": "fixed-reference"})
        assert response.status_code == 200, response.text
        identifier = response.json()["job"]["id"]
        deadline = time.monotonic() + 5
        while time.monotonic() < deadline:
            captured = client.get(f"/api/cameras/panorama-jobs/{identifier}").json()["job"]
            if captured["status"] in {"ready", "failed"}:
                break
            time.sleep(.01)
        assert captured["status"] == "ready", captured
        artifact = client.get(source).json()["active"]
        response = client.post(camera + "/panorama", json={"element_id": "cam-element", "source_id": "main",
            "source_artifact_id": artifact["id"], "source_artifact_revision": artifact["revision"]})
        assert response.status_code == 200, response.text
        job = response.json()
        path = f"{camera}/panorama/{job['id']}"
        points = [{"id": str(index), "panorama": {"x": u, "y": v}, "world": {"x": u * 10, "z": v * 10}}
                  for index, (u, v) in enumerate([(.1, .1), (.9, .1), (.9, .9), (.1, .9)])]
        response = client.put(path + "/points", json={"revision": job["revision"], "points": points})
        assert response.status_code == 200, response.text
        response = client.post(path + "/activate", json={"revision": response.json()["revision"]})
        assert response.status_code == 200, response.text
        assert response.json()["active"] and not response.json()["permissions"]["aim_enabled"]
        movable = response.json()
        movable["source_panorama"]["geometry"]["framing"] = "movable"
        assert client.app.state.camera_panorama._live_mapping_reason(movable) == "panorama_fixed_framing_required"

        def mapping():
            return client.get(camera + "/contexts").json()["compositions"][0]["camera_elements"][0]["mapping"]

        assert mapping()["mapping"] == "active"
        presets = camera + "/pipelines/presets"
        body = {"preset": "presence_area", "source_id": "main"}
        preview = client.post(presets + "/preview", json=body)
        assert preview.status_code == 200, preview.text
        assert _node_config(preview.json()["pipeline"], "camera.camera_mapping")["composition_id"] == "yard"
        assert mapping()["live_mapping"] and mapping()["live_source_ids"] == ["main"]
        for route in [presets, presets + "/preview"]:
            wrong_source = client.post(route, json={**body, "source_id": "alternate"})
            assert wrong_source.status_code == 409 and "panorama_source_mismatch" in wrong_source.text
        assert client.post(presets, json=body).status_code == 200
        assert client.post(presets, json={"preset": "area_presence", "area_id": "area-1"}).status_code == 200

        # A stale or ambiguous pointer must never fall back to legacy projections.
        space = client.get("/api/composition").json()
        element = space["elements"][0]
        element["props"]["control_point_sets"] = legacy
        space["elements"].append({**element, "id": "other-instance"})
        assert client.put("/api/composition", json=space).status_code == 200
        assert mapping()["live_mapping_reason"] == "ambiguous_panorama_mapping"
        assert client.post(presets + "/preview", json=body).status_code == 409
        space["elements"].pop()
        element["props"]["panorama_mapping"]["revision"] += 1
        assert client.put("/api/composition", json=space).status_code == 200
        assert mapping()["live_mapping_reason"] == "panorama_revision_mismatch"
        assert client.post(presets, json=body).status_code == 409
        assert client.post(presets, json={"preset": "people_simple"}).status_code == 200


def test_recipe_revalidates_live_mapping_after_detector_check(tmp_path, monkeypatch):
    with _create_client(tmp_path, monkeypatch) as client:
        _prepare_preset_prerequisites(client, "presence_area")

        async def change_mapping(store, **_kwargs):
            config = (await store.get_config()).model_copy(deep=True)
            for space in config.compositions:
                for element in space.elements:
                    element.props.pop("control_point_sets", None)
            await store.save_config(config)

        monkeypatch.setattr(cameras_plugin_mod, "_ensure_camera_preset_detection_model_ready", change_mapping)
        route = "/api/cameras/cameras/cam1/pipelines"
        response = client.post(route + "/presets", json={"preset": "presence_area"})
        assert response.status_code == 409
        assert client.get(route).json()["pipelines"] == []


def test_recipe_requires_a_unique_mapped_legacy_instance(tmp_path, monkeypatch):
    with _create_client(tmp_path, monkeypatch) as client:
        _prepare_preset_prerequisites(client, "presence_area")
        space = client.get("/api/composition").json()
        space["elements"].append({**space["elements"][0], "id": "second-camera"})
        assert client.put("/api/composition", json=space).status_code == 200
        route = "/api/cameras/cameras/cam1"
        elements = client.get(route + "/contexts").json()["compositions"][0]["camera_elements"]
        assert all(item["mapping"]["live_mapping_reason"] == "ambiguous_composition" for item in elements)
        assert client.post(route + "/pipelines/presets/preview", json={"preset": "presence_area"}).status_code == 409
        space["elements"][1]["props"] = {"camera_id": "cam1"}
        assert client.put("/api/composition", json=space).status_code == 200
        assert client.post(route + "/pipelines/presets/preview", json={"preset": "presence_area"}).status_code == 200


@pytest.mark.parametrize("preset", CAMERA_PIPELINE_PRESETS)
def test_camera_pipeline_preset_builds_graph_v2(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    preset: str,
) -> None:
    with _create_client(tmp_path, monkeypatch) as client:
        _prepare_preset_prerequisites(client, preset)

        res = client.post("/api/cameras/cameras/cam1/pipelines/presets", json={"preset": preset})
        assert res.status_code == 200, res.text

        pipeline_name = res.json()["pipeline_name"]
        res = client.get(f"/api/pipelines/{pipeline_name}")
        assert res.status_code == 200, res.text
        pipeline = res.json()
        graph = pipeline.get("graph")
        assert isinstance(graph, dict)
        assert graph.get("schema_version") == 2
        assert graph.get("uid") == pipeline_name
        assert all(isinstance(node, dict) and node.get("uid") for node in graph.get("nodes", []))
        assert all(
            isinstance(edge, dict) and edge.get("uid") and isinstance(edge.get("queue"), dict)
            for edge in graph.get("edges", [])
        )

        res = client.post("/api/pipelines/compile", json={"pipeline": pipeline})
        assert res.status_code == 200, res.text


def test_camera_pipeline_simple_preset_defaults_detection_to_rfdetr_medium_without_mapping(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    with _create_client(tmp_path, monkeypatch) as client:
        res = client.patch(
            "/api/settings/extensions/com.toposync.cameras",
            json={
                "devices": [
                    {
                        "id": "cam1",
                        "name": "Entrada Principal",
                        "control": {"type": "none"},
                        "sources": [
                            {
                                "id": "main",
                                "name": "Principal",
                                "enabled": True,
                                "is_default": True,
                                "kind": "video",
                                "role": "main",
                                "origin": {
                                    "type": "rtsp",
                                    "rtsp_url": "rtsp://example.local/front",
                                },
                                "ingest": {"mode": "direct"},
                            }
                        ],
                    }
                ],
            },
        )
        assert res.status_code == 200

        res = client.post(
            "/api/cameras/cameras/cam1/pipelines/presets",
            json={"preset": "people_simple", "enabled": True},
        )
        assert res.status_code == 200
        pipeline_name = res.json()["pipeline_name"]
        assert pipeline_name == "entrada_principal_deteccao_simples_de_pessoas"

        res = client.get(f"/api/pipelines/{pipeline_name}")
        assert res.status_code == 200
        pipeline = res.json()
        assert _vision_detect_config(pipeline).get("model_id") == "rfdetr_det_medium"
        assert _vision_detect_config(pipeline).get("categories") == ["person"]
        assert _vision_detect_config(pipeline).get("confidence_threshold") == 0.25
        track_config = _node_config(pipeline, "vision.track")
        assert track_config.get("tracker_id") == "byte_world"
        assert track_config.get("open_confidence_threshold") == 0.50
        assert track_config.get("continue_confidence_threshold") == 0.25
        assert track_config.get("close_after_seconds") == 10.0
        assert track_config.get("stitch_gap_seconds") == 30.0
        assert track_config.get("use_world_anchor") == "auto"
        assert "camera.camera_mapping" not in _operator_ids(pipeline)
        assert "vision.group_events" not in _operator_ids(pipeline)
        assert "vision.event_assembler" not in _operator_ids(pipeline)
        assert _node_config(pipeline, "core.throttle").get("interval_seconds") == 10.0
        assert _node_config(pipeline, "core.notify").get("dedupe_key_template") == "{{subject.id}}"
        assert _node_config(pipeline, "core.notify").get("priority") == "medium"

        res = client.get("/api/cameras/cameras/cam1/pipelines")
        assert res.status_code == 200
        overview = res.json()
        assert overview["pipelines"][0]["name"] == pipeline_name
        assert (
            overview["suggested_pipeline_names"]["people_simple"]
            == "entrada_principal_deteccao_simples_de_pessoas_2"
        )
        assert (
            overview["suggested_pipeline_names"]["people_individual"]
            == "entrada_principal_evento_individual_de_pessoas"
        )
        assert (
            overview["suggested_pipeline_names"]["people_quiet"]
            == "entrada_principal_presenca_agrupada_de_pessoas"
        )
        assert (
            overview["suggested_pipeline_names"]["presence_area"]
            == "entrada_principal_presenca_agrupada_em_area"
        )
        assert (
            overview["suggested_pipeline_names"]["vehicle_stopped"]
            == "entrada_principal_veiculo_parou"
        )
        assert (
            overview["suggested_pipeline_names"]["person_stopped"]
            == "entrada_principal_pessoa_parou"
        )
        assert (
            overview["suggested_pipeline_names"]["person_vehicle_interaction"]
            == "entrada_principal_interacao_pessoa_veiculo"
        )

        res = client.post(
            "/api/cameras/cameras/cam1/pipelines/presets",
            json={"preset": "people_simple", "enabled": True},
        )
        assert res.status_code == 200
        assert res.json()["pipeline_name"] == "entrada_principal_deteccao_simples_de_pessoas_2"


@pytest.mark.parametrize("preset", CAMERA_PIPELINE_PRESET_MODEL_CONTRACTS)
def test_camera_pipeline_preset_uses_requested_detection_model(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    preset: str,
) -> None:
    with _create_client(tmp_path, monkeypatch) as client:
        _prepare_preset_prerequisites(client, preset)

        res = client.post(
            "/api/cameras/cameras/cam1/pipelines/presets",
            json={
                "preset": preset,
                "model_id": "custom_detector_ready",
            },
        )
        assert res.status_code == 200, res.text
        pipeline_name = res.json()["pipeline_name"]

        res = client.get(f"/api/pipelines/{pipeline_name}")
        assert res.status_code == 200
        pipeline = res.json()
        assert _vision_detect_config(pipeline).get("model_id") == "custom_detector_ready"


@pytest.mark.parametrize("preset", CAMERA_PIPELINE_PRESET_MODEL_CONTRACTS)
def test_camera_pipeline_preset_blocks_missing_detection_model(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    preset: str,
) -> None:
    async def _missing_model_status(*_args: Any, **_kwargs: Any) -> dict[str, Any]:
        return {
            "vision": {
                "task_catalogs": {
                    "detection": {
                        "items": [
                            {
                                "model_id": "custom_detector_missing",
                                "display_name": "Custom Detector Missing",
                                "availability": "manifest_only",
                                "artifact_exists": False,
                                "local_build_supported": True,
                                "local_build_reason": "container_runtime_missing",
                            }
                        ]
                    }
                }
            }
        }

    monkeypatch.setattr(
        cameras_plugin_mod,
        "_collect_camera_preset_processing_status",
        _missing_model_status,
    )
    with _create_client(tmp_path, monkeypatch, patch_model_readiness=False) as client:
        _prepare_preset_prerequisites(client, preset)

        res = client.post(
            "/api/cameras/cameras/cam1/pipelines/presets",
            json={"preset": preset, "model_id": "custom_detector_missing"},
        )
        assert res.status_code == 409
        detail = res.json()["detail"]
        assert "Custom Detector Missing" in detail
        assert "não está pronto" in detail
        assert "Baixe e prepare automaticamente" in detail

        res = client.get("/api/cameras/cameras/cam1/pipelines")
        assert res.status_code == 200, res.text
        assert res.json()["pipelines"] == []


def test_camera_pipeline_individual_preset_requires_and_uses_mapping(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    with _create_client(tmp_path, monkeypatch) as client:
        _configure_camera(client)

        res = client.post(
            "/api/cameras/cameras/cam1/pipelines/presets",
            json={"preset": "people_individual"},
        )
        assert res.status_code == 409, res.text
        assert "Mapping preset requires" in res.json()["detail"]

        _add_mapped_composition(client)

        res = client.post(
            "/api/cameras/cameras/cam1/pipelines/presets",
            json={"preset": "people_individual"},
        )
        assert res.status_code == 200, res.text
        pipeline_name = res.json()["pipeline_name"]
        assert pipeline_name == "entrada_principal_evento_individual_de_pessoas"

        res = client.get(f"/api/pipelines/{pipeline_name}")
        assert res.status_code == 200
        pipeline = res.json()
        assert _operator_ids(pipeline)[:5] == [
            "camera.source",
            "camera.motion_gate",
            "vision.detect",
            "camera.camera_mapping",
            "vision.track",
        ]
        assert _node_config(pipeline, "camera.camera_mapping").get("composition_id") == "yard"
        assert _node_config(pipeline, "vision.track").get("tracker_id") == "byte_world"
        assert "vision.group_events" not in _operator_ids(pipeline)
        assert _node_config(pipeline, "core.notify").get("dedupe_key_template") == "{{subject.id}}"


def test_camera_pipeline_preset_option_adds_configured_ptz_attention_operator(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    with _create_client(tmp_path, monkeypatch, include_ptz_attention=True) as client:
        _configure_ptz_camera(client)
        _add_mapped_composition(client)

        rejected = client.post(
            "/api/cameras/cameras/cam1/pipelines/presets",
            json={
                "preset": "person_vehicle_interaction",
                "source_id": "main",
                "composition_id": "yard",
                "enable_ptz_attention": True,
            },
        )
        assert rejected.status_code == 409, rejected.text
        assert "native tracking" in rejected.json()["detail"]

        created = client.post(
            "/api/cameras/cameras/cam1/pipelines/presets",
            json={
                "preset": "person_vehicle_interaction",
                "source_id": "main",
                "composition_id": "yard",
                "enable_ptz_attention": True,
                "ptz_attention_native_tracking_disabled_confirmed": True,
            },
        )
        assert created.status_code == 200, created.text

        pipeline = client.get(f"/api/pipelines/{created.json()['pipeline_name']}").json()
        assert "ptz_attention.request" in _operator_ids(pipeline)
        assert _node_config_by_id(pipeline, "ptz_attention") == {
            "camera_id": "cam1",
            "source_id": "main",
            "composition_id": "yard",
            "priority": 0,
            "hold_after_close_seconds": 8.0,
            "native_tracking_disabled_confirmed": True,
        }
        assert _edge_config(pipeline, "relation", "ptz_attention")["queue"] == {
            "max_items": 16,
            "drop_policy": "block",
        }
        compiled = client.post("/api/pipelines/compile", json={"pipeline": pipeline})
        assert compiled.status_code == 200, compiled.text


def test_camera_pipeline_quiet_preset_adds_session_grouping(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    with _create_client(tmp_path, monkeypatch) as client:
        _configure_camera(client)

        res = client.post(
            "/api/cameras/cameras/cam1/pipelines/presets",
            json={"preset": "people_quiet"},
        )
        assert res.status_code == 409, res.text
        assert "Mapping preset requires" in res.json()["detail"]

        _add_mapped_composition(client)

        res = client.post(
            "/api/cameras/cameras/cam1/pipelines/presets",
            json={"preset": "people_quiet"},
        )
        assert res.status_code == 200, res.text
        pipeline_name = res.json()["pipeline_name"]
        assert pipeline_name == "entrada_principal_presenca_agrupada_de_pessoas"

        res = client.get(f"/api/pipelines/{pipeline_name}")
        assert res.status_code == 200
        pipeline = res.json()
        assert _vision_detect_config(pipeline).get("categories") == ["person", "dog", "cat"]
        assert _vision_detect_config(pipeline).get("confidence_threshold") == 0.25
        assert _operator_ids(pipeline)[:5] == [
            "camera.source",
            "camera.motion_gate",
            "vision.detect",
            "camera.camera_mapping",
            "vision.track",
        ]
        assert _node_config(pipeline, "camera.camera_mapping").get("composition_id") == "yard"
        assert _node_config(pipeline, "vision.track").get("tracker_id") == "byte_world"
        assert _node_config(pipeline, "vision.group_events").get("mode") == "session"
        assert _node_config(pipeline, "vision.group_events").get("categories") == [
            "person",
            "dog",
            "cat",
        ]
        notify = _node_config(pipeline, "core.notify")
        assert notify.get("description") == ""
        assert notify.get("dedupe_key_template") == "{{subject.id}}"


def test_camera_pipeline_presence_area_preset_adds_mapping_velocity_and_grouping(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    with _create_client(tmp_path, monkeypatch) as client:
        res = client.patch(
            "/api/settings/extensions/com.toposync.cameras",
            json={
                "devices": [
                    {
                        "id": "cam1",
                        "name": "Entrada Principal",
                        "control": {"type": "none"},
                        "sources": [
                            {
                                "id": "main",
                                "name": "Principal",
                                "enabled": True,
                                "is_default": True,
                                "kind": "video",
                                "role": "main",
                                "origin": {
                                    "type": "rtsp",
                                    "rtsp_url": "rtsp://example.local/front",
                                },
                                "ingest": {"mode": "direct"},
                            }
                        ],
                    }
                ],
            },
        )
        assert res.status_code == 200

        res = client.put(
            "/api/composition",
            json={
                "id": "yard",
                "name": "Yard",
                "elements": [
                    {
                        "id": "cam-element",
                        "type": "com.toposync.cameras.camera",
                        "name": "Front",
                        "position": {"x": 0, "y": 0, "z": 0},
                        "rotation": {"x": 0, "y": 0, "z": 0},
                        "props": {
                            "camera_id": "cam1",
                            "control_point_sets": [
                                {
                                    "id": "main",
                                    "label": "Main",
                                    "control_points": [
                                        {
                                            "id": "A",
                                            "image": {"x": 0.0, "y": 0.0},
                                            "world": {"x": 0.0, "z": 0.0},
                                        },
                                        {
                                            "id": "B",
                                            "image": {"x": 1.0, "y": 0.0},
                                            "world": {"x": 10.0, "z": 0.0},
                                        },
                                        {
                                            "id": "C",
                                            "image": {"x": 1.0, "y": 1.0},
                                            "world": {"x": 10.0, "z": 10.0},
                                        },
                                        {
                                            "id": "D",
                                            "image": {"x": 0.0, "y": 1.0},
                                            "world": {"x": 0.0, "z": 10.0},
                                        },
                                    ],
                                }
                            ],
                        },
                    }
                ],
            },
        )
        assert res.status_code == 200, res.text

        res = client.post(
            "/api/cameras/cameras/cam1/pipelines/presets",
            json={"preset": "presence_area"},
        )
        assert res.status_code == 200, res.text
        pipeline_name = res.json()["pipeline_name"]
        assert pipeline_name == "entrada_principal_presenca_agrupada_em_area"

        res = client.get(f"/api/pipelines/{pipeline_name}")
        assert res.status_code == 200
        pipeline = res.json()
        assert _operator_ids(pipeline)[:8] == [
            "camera.source",
            "camera.motion_gate",
            "core.velocity_throttle",
            "camera.image_crop",
            "vision.detect",
            "camera.camera_mapping",
            "vision.track",
            "core.category_gate",
        ]
        assert _node_config(pipeline, "vision.track").get("tracker_id") == "byte_world"
        assert _node_config(pipeline, "vision.track").get("default_interval_seconds") == 0.25
        assert "vision.event_assembler" not in _operator_ids(pipeline)
        assert _node_config(pipeline, "camera.camera_mapping").get("composition_id") == "yard"
        assert _node_config(pipeline, "camera.velocity_estimation").get("filter_mode") == "annotate"
        assert _node_config(pipeline, "vision.group_events").get("mode") == "proximity"
        assert _node_config(pipeline, "vision.group_events").get("group_distance_meters") == 10.0
        assert (
            _node_config(pipeline, "vision.group_events").get("include_stationary_members") is True
        )
        assert _node_config(pipeline, "core.throttle").get("interval_seconds") == 10.0
        notify = _node_config(pipeline, "core.notify")
        assert notify.get("description") == ""
        assert notify.get("dedupe_key_template") == "{{subject.id}}"
        assert _edge_config(pipeline, "detect", "map").get("maxsize") == 8

        assert _node_config(pipeline, "camera.source")["fps"] == 4
        assert _node_config(pipeline, "vision.crop_objects")["output_artifact_name"] == "subject_crop"
        assert _node_config(pipeline, "vision.crop_objects")["missing_policy"] == "pass_through"
        assert _node_config(pipeline, "vision.crop_objects")["fallback_to_detections"] is False
        assert _node_config(pipeline, "camera.image_resize")["max_edge_px"] == 1920
        assert notify["include_payload_paths"] == ["category_summary"]
        assert notify["input_artifact_name"] == "subject_crop"
        nodes = {node["id"]: node for node in pipeline["graph"]["nodes"]}
        assert nodes["store"]["config"]["input_artifact_name"] == "subject_crop"
        assert nodes["store_scene"]["config"]["input_artifact_name"] == "main"
        assert _edge_config(pipeline, "resize_scene", "store_scene")["drop_policy"] == "block"

        res = client.post("/api/pipelines/compile", json={"pipeline": pipeline})
        assert res.status_code == 200, res.text
        alert_codes = {str(alert.get("code") or "") for alert in res.json().get("alerts", [])}
        assert alert_codes <= {"vision_model_artifact_missing"}


def test_camera_pipeline_vehicle_stopped_requires_mapping(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    with _create_client(tmp_path, monkeypatch) as client:
        _configure_camera(client)

        res = client.post(
            "/api/cameras/cameras/cam1/pipelines/presets",
            json={"preset": "vehicle_stopped"},
        )
        assert res.status_code == 409, res.text
        assert "Mapping preset requires" in res.json()["detail"]


def test_camera_pipeline_vehicle_stopped_builds_confirmed_stop_notification(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    with _create_client(tmp_path, monkeypatch) as client:
        _configure_camera(client)
        _add_mapped_composition(client)

        res = client.post(
            "/api/cameras/cameras/cam1/pipelines/presets",
            json={"preset": "vehicle_stopped"},
        )
        assert res.status_code == 200, res.text
        pipeline_name = res.json()["pipeline_name"]
        assert pipeline_name == "entrada_principal_veiculo_parou"

        res = client.get(f"/api/pipelines/{pipeline_name}")
        assert res.status_code == 200
        pipeline = res.json()

        assert _operator_ids(pipeline) == [
            "camera.source",
            "camera.motion_gate",
            "core.velocity_throttle",
            "camera.image_crop",
            "vision.detect",
            "camera.camera_mapping",
            "vision.track",
            "core.category_gate",
            "camera.velocity_estimation",
            "core.stationary_event",
            "core.debounce",
            "vision.crop_objects",
            "core.store_images",
            "core.notify",
        ]
        assert _node_config(pipeline, "camera.source")["fps"] == 4
        assert _node_config(pipeline, "camera.motion_gate")["emit_when_idle"] is True
        assert _node_config(pipeline, "vision.track")["pause_when_gate_closed"] is False
        assert _node_config(pipeline, "core.category_gate")["categories"] == ["car", "truck", "bus", "motorcycle"]
        assert _node_config(pipeline, "vision.track")["same_event_requires_same_class"] is True
        detect = _vision_detect_config(pipeline)
        assert detect.get("categories") == ["person", "dog", "cat", "car", "truck", "bus", "motorcycle"]
        assert detect.get("confidence_threshold") == 0.25
        assert _node_config(pipeline, "vision.track").get("tracker_id") == "byte_world"
        assert _node_config(pipeline, "camera.camera_mapping").get("composition_id") == "yard"
        assert _node_config(pipeline, "camera.area_restriction") == {}

        velocity = _node_config(pipeline, "camera.velocity_estimation")
        assert velocity.get("filter_mode") == "annotate"
        assert velocity.get("stopped_speed_threshold") == pytest.approx(1.0 / 3.6)

        stationary = _node_config_by_id(pipeline, "stationary_event")
        assert stationary.get("key_field") == "payload.subject.id"
        assert stationary.get("stopped_field") == "payload.velocity.stopped"
        assert stationary.get("valid_field") == "payload.velocity.valid"
        assert stationary.get("speed_field") == "payload.velocity.speed_mps"
        assert stationary.get("max_speed_mps") == pytest.approx(1.0 / 3.6)
        assert stationary.get("min_stationary_seconds") == pytest.approx(1.25)
        assert stationary.get("min_valid_samples") == 3
        assert stationary.get("require_arrival") is True
        assert stationary.get("merge_moving_gap_seconds") == pytest.approx(15.0)
        assert _node_config_by_id(pipeline, "storage_throttle") == {}
        assert _node_config_by_id(pipeline, "storage_crop") == {}
        assert _node_config_by_id(pipeline, "storage_store") == {}
        assert (
            _node_config_by_id(pipeline, "notify_debounce").get("key_field") == "payload.subject.id"
        )

        notify = _node_config(pipeline, "core.notify")
        assert notify.get("dedupe_key_template") == "{{subject.id}}"
        assert notify.get("title") == "{{camera_name}}: veículo parado"
        assert notify.get("priority") == "high"

        res = client.post("/api/pipelines/compile", json={"pipeline": pipeline})
        assert res.status_code == 200, res.text
        alert_codes = {str(alert.get("code") or "") for alert in res.json().get("alerts", [])}
        assert alert_codes <= {"vision_model_artifact_missing"}


def test_camera_pipeline_person_stopped_builds_confirmed_stop_notification(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    with _create_client(tmp_path, monkeypatch) as client:
        _configure_camera(client)
        _add_mapped_composition(client)

        res = client.post(
            "/api/cameras/cameras/cam1/pipelines/presets",
            json={"preset": "person_stopped"},
        )
        assert res.status_code == 200, res.text
        pipeline_name = res.json()["pipeline_name"]
        assert pipeline_name == "entrada_principal_pessoa_parou"

        res = client.get(f"/api/pipelines/{pipeline_name}")
        assert res.status_code == 200
        pipeline = res.json()

        assert _operator_ids(pipeline) == [
            "camera.source",
            "core.fps_reducer",
            "vision.detect",
            "camera.camera_mapping",
            "vision.track",
            "camera.velocity_estimation",
            "core.stationary_event",
            "core.debounce",
            "vision.crop_objects",
            "core.store_images",
            "core.notify",
        ]
        assert _node_config(pipeline, "core.fps_reducer") == {"target_fps": 4.0}
        detect = _vision_detect_config(pipeline)
        assert detect.get("categories") == ["person"]
        assert detect.get("confidence_threshold") == 0.25
        assert _node_config(pipeline, "vision.track").get("tracker_id") == "byte_world"
        assert _node_config(pipeline, "camera.camera_mapping").get("composition_id") == "yard"
        assert _node_config(pipeline, "camera.area_restriction") == {}

        velocity = _node_config(pipeline, "camera.velocity_estimation")
        assert velocity.get("filter_mode") == "annotate"
        assert velocity.get("stopped_speed_threshold") == pytest.approx(1.0 / 3.6)

        stationary = _node_config_by_id(pipeline, "stationary_event")
        assert stationary.get("key_field") == "payload.subject.id"
        assert stationary.get("stopped_field") == "payload.velocity.stopped"
        assert stationary.get("valid_field") == "payload.velocity.valid"
        assert stationary.get("speed_field") == "payload.velocity.speed_mps"
        assert stationary.get("max_speed_mps") == pytest.approx(1.0 / 3.6)
        assert stationary.get("min_stationary_seconds") == pytest.approx(1.25)
        assert stationary.get("min_valid_samples") == 3
        assert stationary.get("require_arrival") is True
        assert stationary.get("merge_moving_gap_seconds") == pytest.approx(15.0)

        notify = _node_config(pipeline, "core.notify")
        assert notify.get("dedupe_key_template") == "{{subject.id}}"
        assert notify.get("title") == "{{camera_name}}: pessoa parada"
        assert notify.get("priority") == "medium"

        res = client.post("/api/pipelines/compile", json={"pipeline": pipeline})
        assert res.status_code == 200, res.text
        alert_codes = {str(alert.get("code") or "") for alert in res.json().get("alerts", [])}
        assert alert_codes <= {"vision_model_artifact_missing"}


@pytest.mark.parametrize("preset", ["vehicle_stopped", "person_stopped"])
def test_camera_pipeline_stopped_area_uses_area_composition_and_restriction(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    preset: str,
) -> None:
    with _create_client(tmp_path, monkeypatch) as client:
        _configure_camera(client)
        _add_mapped_composition(client, with_area=True)

        res = client.post(
            "/api/cameras/cameras/cam1/pipelines/presets",
            json={
                "preset": preset,
                "area_id": "area-1",
                "stopped_speed_threshold": 0.5,
                "min_stationary_seconds": 2.0,
            },
        )
        assert res.status_code == 200, res.text
        pipeline_name = res.json()["pipeline_name"]

        res = client.get(f"/api/pipelines/{pipeline_name}")
        assert res.status_code == 200
        pipeline = res.json()
        operators = _operator_ids(pipeline)
        assert operators.index("camera.velocity_estimation") < operators.index(
            "camera.area_restriction"
        )
        assert operators.index("camera.area_restriction") < operators.index("core.stationary_event")
        assert _node_config_by_id(pipeline, "storage_throttle") == {}
        assert _node_config_by_id(pipeline, "storage_crop") == {}
        assert _node_config_by_id(pipeline, "storage_store") == {}

        assert _node_config(pipeline, "camera.camera_mapping").get("composition_id") == "yard"
        assert _node_config(pipeline, "camera.velocity_estimation").get(
            "stopped_speed_threshold"
        ) == pytest.approx(0.5)
        assert _node_config_by_id(pipeline, "stationary_event").get(
            "min_stationary_seconds"
        ) == pytest.approx(2.0)

        assert _node_config(pipeline, "core.notify")["include_payload_paths"] == ["area_id", "stationary_event"]
        area = _node_config(pipeline, "camera.area_restriction")
        from toposync_ext_cameras.pipelines.postprocess import AreaRestrictionRuntime
        from toposync.runtime.pipelines.operators_sinks import NotifyRuntime
        from toposync.runtime.pipelines.execution import PipelineRuntimeDependencies
        from toposync.runtime.notifications.store import NotificationStore
        storage = NotificationStore(tmp_path / "area-history.sqlite3")
        async def persist(**values):
            storage.upsert(**values)
        async def replay_area_history():
            runtime = AreaRestrictionRuntime(area, PipelineRuntimeDependencies(config_store=client.app.state.config_store))
            sink = NotifyRuntime(_node_config(pipeline, "core.notify"), PipelineRuntimeDependencies(notifications_upsert=persist))
            packet = Packet.create(stream_id="camera", lifecycle=Lifecycle.OPEN, payload={
                "subject": {"id": "confirmed-stop", "category": "person" if preset == "person_stopped" else "car"},
                "world": {"x": 1, "z": 1}, "area_id": "unrelated",
                "mapping": {"composition_id": area["composition_id"]},
                "velocity": {"speed_kmh": 0}, "stationary_event": {"stationary_seconds": 2},
            })
            [mapped] = await runtime.process_packet(packet, None)
            await sink.process_packet(mapped, type("Context", (), {"pipeline_name": "area", "node_id": "notify"})())
        asyncio.run(replay_area_history())
        records, _ = storage.list(data_filter={"area_id": "area-1"})
        assert len(records) == 1
        assert records[0].payload["data"]["area_label"] == "Gate"
        assert records[0].payload["data"]["stationary_event"]["stationary_seconds"] == 2
        assert storage.data_options("area_id", "area_label") == [{"value": "area-1", "label": "Gate"}]
        assert area.get("include_area_names") == ["Gate"]
        assert area.get("drop_when_unmapped") is True
        assert area.get("areas") == [
            {
                "id": "area-1",
                "name": "Gate",
                "points": [
                    {"x": 0.0, "z": 0.0},
                    {"x": 2.0, "z": 0.0},
                    {"x": 1.0, "z": 2.0},
                ],
            }
        ]

        res = client.post("/api/pipelines/compile", json={"pipeline": pipeline})
        assert res.status_code == 200, res.text
        alert_codes = {str(alert.get("code") or "") for alert in res.json().get("alerts", [])}
        assert alert_codes <= {"vision_model_artifact_missing"}



def test_doorbell_visitor_requires_discovered_signal_and_saves_disabled(tmp_path, monkeypatch):
    with _create_client(tmp_path, monkeypatch, include_ai=True) as client:
        _configure_camera(client)
        _add_mapped_composition(client, with_area=True)
        descriptors = []
        async def discovered(*, camera_id):
            assert camera_id == "cam1"
            return {"available": True, "boolean_states": descriptors}
        client.app.state.services.register("cameras.onvif_events.list", discovered)
        body = {"preset": "doorbell_visitor", "area_id": "area-1", "composition_id": "yard",
                "enabled": True, "event_topic": "fixture/doorbell", "event_item_name": "Pressed"}
        endpoint = "/api/cameras/cameras/cam1/pipelines/presets"
        assert client.post(endpoint, json={**body, "event_topic": ""}).status_code == 400
        assert client.post(endpoint, json=body).status_code == 409
        descriptors.append({"topic": "fixture/doorbell", "item_name": "Pressed", "is_boolean": False, "is_property": True})
        assert client.post(endpoint, json=body).status_code == 409
        descriptors[0]["is_boolean"] = True
        preview = client.post(endpoint + "/preview", json=body)
        assert preview.status_code == 200, preview.text
        assert preview.json()["pipeline"]["enabled"] is False
        saved = client.post(endpoint, json=body)
        assert saved.status_code == 200, saved.text
        pipeline = client.get("/api/pipelines/" + saved.json()["pipeline_name"]).json()
        assert pipeline["enabled"] is False
        assert _node_config(pipeline, "vision.detect")["categories"] == ["person"]
        assert _node_config(pipeline, "camera.area_occurrence")["categories"] == ["person"]
        assert _node_config(pipeline, "camera.recent_onvif_event")["topic"] == "fixture/doorbell"
        assert "onvif_context" in _node_config(pipeline, "core.notify")["include_payload_paths"]
        assert "area_id" in _node_config(pipeline, "core.notify")["include_payload_paths"]
        assert _node_config(pipeline, "camera.area_occurrence")["area"]["id"] == "area-1"
        assert "quem acionou" in _node_config(pipeline, "core.notify")["description"]
        edges = pipeline["graph"]["edges"]
        assert any(edge["from"]["node"] == "track" and edge["to"]["node"] == "event_context" for edge in edges)
        assert any(edge["from"]["node"] == "event_context" and edge["to"]["node"] == "area" for edge in edges)


def test_assistant_doorbell_uses_explicit_cached_signal_without_discovery(tmp_path, monkeypatch):
    import asyncio
    import time
    from types import SimpleNamespace
    from toposync_ext_ai.router import AiRouter
    from toposync_ext_cameras.onvif.events import OnvifEventDescriptor

    answer = {"preset": "doorbell_visitor", "camera_id": "cam1", "source_id": "main",
              "composition_id": "yard", "area_id": "area-1",
              "event_topic": "fixture/doorbell", "event_item_name": "Pressed"}
    async def selection(self, **kwargs):
        return answer
    monkeypatch.setattr(AiRouter, "generate_local_json", selection)
    with _create_client(tmp_path, monkeypatch, include_ai=True) as client:
        _configure_camera(client)
        _add_mapped_composition(client, with_area=True)
        manager = client.app.state.camera_onvif_event_manager
        async def forbidden(*args, **kwargs):
            raise AssertionError("Assistant must not discover or start camera")
        monkeypatch.setattr(manager, "_ensure_runtime", forbidden)
        route = "/api/ai/assistant/recipes/preview"
        instruction = "Na área Gate, associe Campainha de ensaio à campainha e observe visitantes"
        body = {"instruction": instruction}
        missing = client.post(route, json=body)
        assert missing.status_code == 200
        assert "Descubra" in missing.json()["question"]
        cached = SimpleNamespace(available=True, descriptors_loaded_at_ts=time.time(), task=None,
                                 stop_event=asyncio.Event(), descriptors=[OnvifEventDescriptor(
                                     topic="fixture/doorbell", item_name="Pressed", item_type="xs:boolean",
                                     is_property=True, label="Campainha de ensaio")])
        manager._runtimes["cam1"] = cached
        ambiguous = client.post(route, json={"instruction": "Observe visitantes na campainha"})
        assert "Qual sinal" in ambiguous.json()["question"]
        answer["event_topic"] = "invented"
        assert client.post(route, json=body).status_code == 422
        answer["event_topic"] = "fixture/doorbell"
        preview = client.post(route, json=body)
        assert preview.status_code == 200, preview.text
        proposal = preview.json()
        assert any("Campainha de ensaio" in change for change in proposal["changes"])
        applied = client.post("/api/ai/assistant/apply/" + proposal["proposal_id"])
        assert applied.status_code == 200, applied.text
        assert applied.json()["pipeline"]["enabled"] is False
        assert _node_config(applied.json()["pipeline"], "camera.recent_onvif_event")["topic"] == "fixture/doorbell"
        another = client.post(route, json=body).json()
        cached.descriptors_loaded_at_ts -= 3601
        assert client.post("/api/ai/assistant/apply/" + another["proposal_id"]).status_code == 409
        assert manager.cached_boolean_descriptors("cam1") == []


def test_person_stopped_orientation_keeps_scene_and_bound_annotation(tmp_path, monkeypatch):
    with _create_client(tmp_path, monkeypatch, include_ai=True) as client:
        _configure_camera(client)
        _add_mapped_composition(client)
        response = client.post("/api/cameras/cameras/cam1/pipelines/presets", json={
            "preset": "person_stopped", "orientation_reference": "Fachada branca ao fundo", "enabled": False})
        assert response.status_code == 200, response.text
        pipeline = client.get(f"/api/pipelines/{response.json()['pipeline_name']}").json()
        assert pipeline["enabled"] is False
        scene = _node_config_by_id(pipeline, "orientation_scene")
        assert scene["preserve_scene"] is True and scene["fallback_to_detections"] is False
        annotation = _node_config_by_id(pipeline, "orientation")
        assert annotation["emit_mode"] == "annotate" and annotation["bind_subject_context"] is True
        assert "Fachada branca ao fundo" in annotation["condition_description"]
        assert annotation["input_artifact_name"] == "orientation_scene"
        assert _node_config_by_id(pipeline, "orientation_store")["input_artifact_name"] == "orientation_scene"
        notify = _node_config(pipeline, "core.notify")
        assert "ai.condition_filter" in notify["include_payload_paths"]
        assert "{{payload.ai.condition_filter.description}}" in notify["description"]
        compiled = client.post("/api/pipelines/compile", json={"pipeline": pipeline})
        assert compiled.status_code == 200, compiled.text
        invalid = client.post("/api/cameras/cameras/cam1/pipelines/presets", json={
            "preset": "vehicle_stopped", "orientation_reference": "Fachada branca"})
        assert invalid.status_code == 400


def test_stopped_orientation_replay_persists_scene_and_updates_unknown(tmp_path, monkeypatch):
    import json
    import logging
    import time
    from dataclasses import asdict
    from types import SimpleNamespace
    import numpy as np
    from toposync.runtime.notifications.store import NotificationStore
    from toposync.runtime.pipelines import Artifact
    from toposync.runtime.pipelines.execution import PipelineRuntimeDependencies
    from toposync.runtime.pipelines.operators_core import ThrottleRuntime
    from toposync.runtime.pipelines.operators_sinks import StoreImagesRuntime, NotifyRuntime
    from toposync_ext_ai.pipelines.runtime import AiConditionFilterRuntime
    from toposync_ext_vision.processing.tasks import VisionCropObjectsRuntime

    with _create_client(tmp_path, monkeypatch, include_ai=True) as client:
        _configure_camera(client)
        _add_mapped_composition(client)
        response = client.post("/api/cameras/cameras/cam1/pipelines/presets", json={
            "preset": "person_stopped", "orientation_reference": "Fachada branca ao fundo", "enabled": False})
        assert response.status_code == 200, response.text
        pipeline = client.get(f"/api/pipelines/{response.json()['pipeline_name']}").json()
        store = NotificationStore(tmp_path / "orientation.sqlite3")
        records = []
        calls = []

        async def persist(**values):
            records.append(store.upsert(**values)[0])

        class Service:
            async def call(self, service_id, **kwargs):
                assert service_id == "ai.infer.evaluate_condition"
                assert kwargs["image"].shape == (240, 320, 3)
                assert "Fachada branca ao fundo" in kwargs["description"]
                calls.append(kwargs["description"])
                return [{"observable": True, "matches": True, "confidence": .9},
                        {"observable": True, "matches": False, "confidence": .9},
                        {"observable": False, "matches": False, "confidence": 0}][len(calls) - 1]

        async def run_blocking(function, *args, **kwargs):
            kwargs.pop("concurrency_key", None)
            return function(*args, **kwargs)

        dependencies = PipelineRuntimeDependencies(files_dir=tmp_path / "files", services=Service(), notifications_upsert=persist)
        runtimes = {
            "core.stationary_event": lambda config: StationaryEventRuntime(config),
            "vision.crop_objects": lambda config: VisionCropObjectsRuntime(config),
            "core.store_images": lambda config: StoreImagesRuntime(config, dependencies),
            "ai.condition_filter": lambda config: AiConditionFilterRuntime(config, dependencies),
            "core.throttle": lambda config: ThrottleRuntime(config),
            "core.notify": lambda config: NotifyRuntime(config, dependencies),
        }
        ids = ["stationary_event", "orientation_cadence", "orientation_scene", "orientation_store", "orientation", "notify_crop", "notify_store", "notify"]
        assert "core.debounce" not in _operator_ids(pipeline)
        by_id = {node["id"]: node for node in pipeline["graph"]["nodes"]}
        chain = [(node_id, runtimes[by_id[node_id]["operator"]](by_id[node_id]["config"])) for node_id in ids]

        async def replay():
            statuses = []
            from test_stationary_arrival import with_observed_motion
            for index, timestamp in enumerate((0, 1, 2, *[3 + index * .25 for index in range(44)], 14), 1):
                monkeypatch.setattr("time.monotonic", lambda: 100.0 + timestamp)
                packet = Packet.create(stream_id="person", lifecycle=Lifecycle.CLOSE if timestamp == 14 else Lifecycle.UPDATE,
                    payload={"frame_ts": timestamp, "source_stream_id": "camera", "camera_id": "cam1",
                             "subject": {"id": "person-1", "type": "event", "category": "person", "bbox01": [.2, .2, .4, .8]},
                             "world": {"x": 1, "z": 1},
                             "velocity": {"valid": True, "stopped": timestamp > 0, "speed_mps": 0 if timestamp > 0 else 1},
                             "capture_evidence": {"capture_instance": "decoder", "generation": 0, "sequence": int(timestamp * 4) + 1, "published_at": time.time()}},
                    artifacts={"main": Artifact(name="main", data=np.zeros((240, 320, 3), dtype=np.uint8))})
                packets = [with_observed_motion(packet, index, 0)]
                for node_id, runtime in chain:
                    context = SimpleNamespace(pipeline_name="orientation-replay", node_id=node_id, run_blocking=run_blocking,
                                              metrics=SimpleNamespace(error_count=0), logger=logging.getLogger("orientation-replay"))
                    packets = [out for incoming in packets for out in await runtime.process_packet(incoming, context)]
                if timestamp in (3, 8, 13, 14):
                    statuses.append(records[-1].payload["data"]["ai"]["condition_filter"]["status"])
            assert statuses == ["matched", "not_matched", "unknown", "closed"]
            assert len(calls) == 3
            scenes = list((tmp_path / "files").glob("pipelines/orientation-replay/orientation_store__orientation_scene/**/*.webp"))
            assert len(scenes) == 3
            assert len({record.id for record in records}) == 1
            historical = records[-1].payload["data"]["historical_evidence"]["ai"]["condition_filter"]["observation"]
            assert historical["current_state_verified"] is False
            assert historical["subject_context"]["subject_id"] == "person-1"
            assert historical["subject_context"]["capture_evidence"] == historical["capture_evidence"]
            assert (tmp_path / "files" / historical["image_reference"]).is_file()
            (tmp_path / "notification.json").write_text(json.dumps(asdict(records[-1]), ensure_ascii=False))

        asyncio.run(replay())


@pytest.mark.parametrize("preset", ["cat_litter_use", "cat_drinking"])
def test_cat_recipe_persists_bound_region_and_rejects_wrong_context(tmp_path, monkeypatch, preset):
    from copy import deepcopy

    with _create_client(tmp_path, monkeypatch, patch_model_readiness=False, include_ai=True) as client:
        _configure_camera(client)
        path = "/api/cameras/cameras/cam1/pipelines/presets"
        region = dict(left=33, top=34, right=54, bottom=77, snapshot_binding=dict(
            camera_id="cam1", source_id="main", capture_instance="decoder-session", generation=1,
            width=3000, height=1989,
        ))
        body = dict(preset=preset, enabled=False, source_id="main", observation_region=region)
        for field in ("camera_id", "source_id"):
            invalid = deepcopy(body)
            invalid["observation_region"]["snapshot_binding"][field] = "other"
            assert client.post(path, json=invalid).status_code == 400
        assert client.post(path, json={**body, "preset": "people_simple"}).status_code == 400
        assert client.post(path, json={**body, "enable_ptz_attention": True}).status_code == 400
        for change in (dict(right=101), dict(left=60), dict(left=True), dict(snapshot_binding=None), dict(units="pixels")):
            assert client.post(path, json={**body, "observation_region": {**region, **change}}).status_code == 422
        response = client.post(path, json=body)
        assert response.status_code == 200, response.text
        pipeline = client.get(f"/api/pipelines/{response.json()['pipeline_name']}").json()
        assert pipeline["enabled"] is False
        assert _operator_ids(pipeline) == ["camera.source", "core.fps_reducer", "camera.image_crop",
                                          "ai.condition_filter", "core.store_images", "core.notify"]
        crop = _node_config(pipeline, "camera.image_crop")
        for key, value in region.items():
            assert crop[key] == value
        assert crop.get("units", "percent") == "percent"
        assert _node_config(pipeline, "ai.condition_filter")["minimum_duration_seconds"] == 2


def test_audio_pair_requires_two_readable_sources_and_compiles_disabled(tmp_path, monkeypatch):
    from copy import deepcopy
    from fastapi import HTTPException
    from toposync.runtime.auth import AuthRuntime

    with _create_client(tmp_path, monkeypatch, patch_model_readiness=False) as client:
        _configure_camera(client)
        settings = client.portal.call(client.app.state.config_store.get_settings)
        devices = deepcopy(settings.extensions["com.toposync.cameras"]["devices"])
        peer = deepcopy(devices[0])
        peer["id"] = "cam2"
        peer["name"] = "Segunda câmera"
        devices.append(peer)
        assert client.patch("/api/settings/extensions/com.toposync.cameras", json={"devices": devices}).status_code == 200
        path = "/api/cameras/cameras/cam1/pipelines/presets"
        body = {"preset": "audio_anomaly", "source_id": "main", "enabled": True,
                "audio_baseline": {"reference": "first.wav", "rms": .01},
                "audio_peer": {"camera_id": "cam2", "source_id": "main",
                               "baseline": {"reference": "second.wav", "rms": .02}}}
        for change, status in [({"camera_id": "cam1"}, 400), ({"camera_id": "unknown"}, 409),
                               ({"source_id": "missing"}, 409), ({"baseline": None}, 422)]:
            response = client.post(path, json={**body, "audio_peer": {**body["audio_peer"], **change}})
            assert response.status_code == status, response.text
        assert client.post(path, json={**body, "preset": "people_simple"}).status_code == 400
        devices[1]["sources"][0]["enabled"] = False
        assert client.patch("/api/settings/extensions/com.toposync.cameras", json={"devices": devices}).status_code == 200
        assert client.post(path, json=body).status_code == 409
        devices[1]["sources"][0]["enabled"] = True
        assert client.patch("/api/settings/extensions/com.toposync.cameras", json={"devices": devices}).status_code == 200
        response = client.post(path, json=body)
        assert response.status_code == 200, response.text
        pipeline = client.get("/api/pipelines/" + response.json()["pipeline_name"]).json()
        assert pipeline["enabled"] is False
        assert _operator_ids(pipeline).count("camera.audio_source") == 2
        assert _operator_ids(pipeline).count("camera.audio_features") == 2
        assert _operator_ids(pipeline).count("camera.audio_correlation") == 1
        assert _operator_ids(pipeline).count("camera.audio_group") == 1
        assert _operator_ids(pipeline).count("core.notify") == 1
        assert "audio_group" in _node_config(pipeline, "core.notify")["historical_evidence_paths"]
        assert pipeline["graph"]["meta"]["correlation_support"] == "verified_capture_clocks_required"
        for camera in ("cam1", "cam2"):
            overview = client.get(f"/api/cameras/cameras/{camera}/pipelines").json()
            assert any(item["name"] == pipeline["name"] and item["source_ids"] == ["main"]
                       for item in overview["pipelines"])
        authorize = AuthRuntime.authorize
        denied_camera = "cam2"
        def deny_peer(self, **kwargs):
            if kwargs.get("action") == "core:camera:read" and kwargs.get("resource_selector") == denied_camera:
                raise HTTPException(403, "Controlled peer denial")
            return authorize(self, **kwargs)
        monkeypatch.setattr(AuthRuntime, "authorize", deny_peer)
        for denied_camera in ("cam1", "cam2"):
            assert client.post(path, json=body).status_code == 403


@pytest.mark.parametrize("topic,item_name,source_name", [("RuleEngine/CellMotionDetector/Motion", "IsMotion", "VideoSourceToken"), ("VideoSource/MotionAlarm", "State", "Source")])
def test_onvif_people_recipe_preview_and_create_preserve_qualified_event(tmp_path, monkeypatch, topic, item_name, source_name):
    selection = {"topic": topic,
                 "qualified_topic": "{http://www.onvif.org/ver10/topics}" + topic,
                 "item_name": item_name, "source": {source_name: "source-one"},
                 "key": {"Rule": "one"}, "coverage_confirmed": True}
    with _create_client(tmp_path, monkeypatch) as client:
        _configure_ptz_camera(client)
        catalog = {"profiles": [{"token": "profile-main", "video_source_token": "source-one"}],
                   "events": [{**selection, "is_property": True, "is_boolean": True}]}
        async def inspect(*args, **kwargs):
            return catalog
        async def snapshot(**kwargs):
            assert kwargs["source"] == selection["source"] and kwargs["key"] == selection["key"]
            return {"known": True, "available": True, "value": False}
        monkeypatch.setattr(client.app.state.camera_onvif_capabilities, "inspect", inspect)
        monkeypatch.setattr(client.app.state.camera_onvif_event_manager, "snapshot", snapshot)
        endpoint = "/api/cameras/cameras/cam1/pipelines/presets"
        body = {"preset": "people_simple", "source_id": "main", "onvif_optimization": selection, "enabled": True}
        preview = client.post(endpoint + "/preview", json=body)
        assert preview.status_code == 200, preview.text
        graph = preview.json()["pipeline"]["graph"]
        gate = next(node for node in graph["nodes"] if node["operator"] == "camera.onvif_state_gate")
        assert gate["config"]["qualified_topic"] == selection["qualified_topic"]
        assert gate["config"]["fail_open"] is True
        assert gate["config"]["hold_seconds"] == 30
        assert next(node for node in graph["nodes"] if node["id"] == "source")["config"]["gate_min_observation_seconds"] == 5
        custom = client.post(endpoint + "/preview", json={**body, "onvif_optimization": {**selection, "hold_seconds": 12.5}})
        assert custom.status_code == 200
        assert _node_config(custom.json()["pipeline"], "camera.onvif_state_gate")["hold_seconds"] == 12.5
        for duration in (-1, 301):
            assert client.post(endpoint + "/preview", json={**body, "onvif_optimization": {**selection, "hold_seconds": duration}}).status_code == 422
        assert any(edge["from"]["node"] == gate["id"] and edge["to"] == {"node": "source", "port": "gate"} for edge in graph["edges"])
        created = client.post(endpoint, json=body)
        assert created.status_code == 200, created.text
        saved = client.get(f"/api/pipelines/{created.json()['pipeline_name']}").json()
        assert saved["enabled"] is False
        assert _node_config(saved, "camera.onvif_state_gate") == gate["config"]
        compiled = client.post("/api/pipelines/compile", json={"pipeline": saved})
        assert compiled.status_code == 200, compiled.text
        assert {alert["code"] for alert in compiled.json().get("alerts", [])} <= {"vision_model_artifact_missing"}
        for replacement, expected in [({"source": {source_name: "other-source"}}, 409),
                                      ({"source": {source_name: "source-one", "VideoSourceConfigurationToken": "conflicting-source"}}, 409),
                                      ({"coverage_confirmed": False}, 400),
                                      ({"qualified_topic": "{urn:vendor}RuleEngine/CellMotionDetector/Motion"}, 409),
                                      ({"item_name": "invented"}, 409)]:
            rejected = client.post(endpoint + "/preview", json={**body, "onvif_optimization": {**selection, **replacement}})
            assert rejected.status_code == expected, rejected.text
        assert client.post(endpoint + "/preview", json={**body, "processing_server_id": "remote"}).status_code == 409
        for preset in ("people_individual", "person_stopped", "audio_anomaly", "doorbell_visitor"):
            assert client.post(endpoint + "/preview", json={**body, "preset": preset}).status_code == 400


def test_onvif_resource_api_preserves_authorization_and_sanitizes_errors(tmp_path, monkeypatch):
    with _create_client(tmp_path, monkeypatch) as client:
        async def inspect(*args, **kwargs):
            raise RuntimeError("rtsp://user:private-password@camera.invalid")
        monkeypatch.setattr(client.app.state.camera_onvif_capabilities, "inspect", inspect)
        response = client.get("/api/cameras/cameras/cam1/onvif/capabilities")
        assert response.status_code == 502
        assert "private-password" not in response.text
        from toposync.runtime.auth import AuthRuntime
        from fastapi import HTTPException
        original = AuthRuntime.authorize
        def denied(self, **kwargs):
            if kwargs.get("action") == "core:settings:read":
                raise HTTPException(403, "Denied")
            return original(self, **kwargs)
        monkeypatch.setattr(AuthRuntime, "authorize", denied)
        for operation in ("capabilities", "observation", "events"):
            assert client.get(f"/api/cameras/cameras/cam1/onvif/{operation}").status_code == 403


@pytest.mark.parametrize("preset", ["vehicle_stopped", "person_stopped"])
@pytest.mark.parametrize("case", ["arrival", "deceleration"])
def test_generated_stopped_recipe_preserves_arrival(tmp_path, monkeypatch, preset, case):
    from test_stationary_arrival import replay
    with _create_client(tmp_path, monkeypatch) as client:
        _configure_camera(client)
        _add_mapped_composition(client, with_area=True)
        response = client.post("/api/cameras/cameras/cam1/pipelines/presets", json={
            "preset": preset, "area_id": "area-1", "enabled": False,
        })
        assert response.status_code == 200, response.text
        pipeline = client.get(f"/api/pipelines/{response.json()['pipeline_name']}").json()
        stationary = _node_config(pipeline, "core.stationary_event")
        assert stationary.get("evidence_source", "velocity") == "velocity"
        assert stationary["arrival_evidence_field"] == "payload.velocity.arrival_evidence"
        assert _node_config(pipeline, "vision.track").get("motion_reference", "off") == "off"
        assert stationary["observation_started_field"] == "payload.area_observation_started_at"
        velocity = _node_config(pipeline, "camera.velocity_estimation")
    # Replay isolated from the HTTP application's background clocks and physical outputs.
    positions = [-3, -1.55, -1.4, -1.4, -1.4, -1.4, -1.4] if case == "arrival" else [0, 1, 1.25, 1.25, 1.25, 1.25, 1.25]
    configs = [stationary]
    if preset == "person_stopped":
        configs.append(dict(stationary, evidence_source="track_motion", arrival_evidence_field=""))
    for config in configs:
        outputs, _ = asyncio.run(replay(monkeypatch, positions, area=True,
            stationary_config=config, velocity_config=velocity))
        assert len([p for p in outputs if p.lifecycle == Lifecycle.OPEN]) == 1


def test_visual_sensor_recipe_persists_continuous_disabled_draft_without_detection_model(tmp_path, monkeypatch):
    from toposync.runtime.config_store import Pipeline
    from toposync.runtime.pipelines.recommendations import analyze_compiled_pipeline
    from toposync_ext_vision.visual_state.schemas import VisualStateConfig

    with _create_client(tmp_path, monkeypatch, patch_model_readiness=False) as client:
        _configure_camera(client)
        path = "/api/cameras/cameras/cam1/pipelines/presets"
        body = {"preset": "visual_state", "source_id": "main", "enabled": True}
        preview = client.post(f"{path}/preview", json=body)
        assert preview.status_code == 200, preview.text
        created = client.post(path, json=body)
        assert created.status_code == 200, created.text
        saved = client.get(f"/api/pipelines/{created.json()['pipeline_name']}").json()
        assert saved["enabled"] is False and saved["processing_server_id"] == "local"
        assert saved["display_name"] == "Sensor visual · Entrada Principal"
        assert _operator_ids(saved) == ["camera.source", "camera.motion_gate", "core.velocity_throttle", "vision.visual_state"]
        assert _node_config(saved, "camera.source") == {"camera_id": "cam1", "source_id": "main", "fps": 8.0}
        assert _node_config(saved, "camera.motion_gate")["emit_when_idle"] is True
        for edge in saved["graph"]["edges"]:
            assert edge["queue"]["max_items"] == 1 and edge["queue"]["drop_policy"] == "latest_only"
        registry = client.app.state.pipeline_operator_registry
        compiler = client.app.state.pipeline_graph_compiler
        compiled = compiler.compile_pipeline(Pipeline.model_validate(saved))
        alerts = analyze_compiled_pipeline(pipeline=compiled, registry=registry)
        codes = {item.code for item in alerts if item.node_id == "sensor"}
        assert "visual_state_not_ready" in codes
        assert not {"visual_state_motion_dependency", "visual_state_cadence_too_slow", "visual_state_event_dependency", "visual_state_serial_limits", "visual_state_cadence_unverified"} & codes
        defaults = registry.get("vision.visual_state").definition.defaults
        with pytest.raises(ValueError, match="individual sensor identifier"):
            VisualStateConfig.model_validate(defaults).validate_activation()
        assert client.post(path, json={**body, "processing_server_id": "remote"}).status_code == 400
        assert client.post(path, json={**body, "enable_ptz_attention": True}).status_code == 400
        assert client.post(path, json={**body, "source_id": "missing"}).status_code == 409
        registry._items.pop("vision.visual_state")
        assert client.post(path, json=body).status_code == 409


@pytest.mark.parametrize("installed", [True, False])
def test_preset_focus_catalog_matches_preview_and_creation(tmp_path, monkeypatch, installed):
    route = "/api/cameras/cameras/cam1/pipelines"
    ports = {"people_quiet": "group", "presence_area": "group", "vehicle_stopped": "stationary_event",
             "person_stopped": "stationary_event", "person_vehicle_interaction": "relation"}
    with _create_client(tmp_path, monkeypatch, include_ptz_attention=installed) as client:
        _configure_ptz_camera(client)
        _add_mapped_composition(client)
        catalog = client.get(route).json()
        before = client.get("/api/pipelines").json()
        options = {"source_id": "main", "composition_id": "yard", "enable_ptz_attention": True,
                   "enabled": False, "ptz_attention_native_tracking_disabled_confirmed": True}
        drafts = {}
        for preset in ["people_individual", *ports]:
            response = client.post(route + "/presets/preview", json={**options, "preset": preset})
            if preset not in ports or not installed:
                expected = 400 if preset not in ports else 409
                assert response.status_code == expected, response.text
                rejected = client.post(route + "/presets", json={**options, "preset": preset})
                assert rejected.status_code == expected, rejected.text
                continue
            assert response.status_code == 200, response.text
            pipeline = response.json()["pipeline"]
            assert pipeline["enabled"] is False
            [edge] = [edge for edge in pipeline["graph"]["edges"] if edge["to"]["node"] == "ptz_attention"]
            assert edge["from"] == {"node": ports[preset], "port": "out"}
            assert client.post("/api/pipelines/compile", json={"pipeline": pipeline}).status_code == 200
            drafts[preset] = pipeline["graph"]
        assert client.get("/api/pipelines").json() == before
        assert set(catalog["ptz_attention_presets"]) == set(drafts)
        for preset, graph in drafts.items():
            created = client.post(route + "/presets", json={**options, "preset": preset})
            assert created.status_code == 200, created.text
            saved = client.get("/api/pipelines/" + created.json()["pipeline_name"]).json()
            assert saved["graph"] == graph and saved["enabled"] is False
        normal = client.post(route + "/presets", json={
            **options, "preset": "people_individual", "enable_ptz_attention": False,
        })
        assert normal.status_code == 200, normal.text


def _register_recipe_provider(client: TestClient) -> None:
    from toposync.runtime.camera_providers import register_camera_provider

    async def validate(*, camera_id, source_id, binding_id, capability):
        return (camera_id == "cam1" and source_id in {"main", "observations"} and binding_id == "door"
                and capability in {"subscribe_objects", "read_signal", "recording_reference"})

    async def unused(**_kwargs):
        pytest.fail("Recipe preparation must not open video or subscribe to live events")

    register_camera_provider(
        client.app.state.services, provider_id="org.example.events", validate_binding=validate,
        subscribe_objects=unused, read_signal=unused, recording_reference=unused,
    )


def _observation_camera() -> dict[str, Any]:
    return {
        "id": "cam1", "name": "Entrada", "control": {"type": "none"},
        "sources": [{"id": "observations", "kind": "data", "view_id": "wide", "origin": {"type": "data"}}],
    }


def test_external_recipe_previews_and_persists_data_source_without_video_or_model(tmp_path, monkeypatch):
    async def forbidden(*_args, **_kwargs):
        pytest.fail("External observations require no local model")

    with _create_client(tmp_path, monkeypatch, patch_model_readiness=False) as client:
        monkeypatch.setattr(cameras_plugin_mod, "_ensure_camera_preset_detection_model_ready", forbidden)
        _register_recipe_provider(client)
        response = client.patch("/api/settings/extensions/com.toposync.cameras", json={
            "devices": [_observation_camera()],
        })
        assert response.status_code == 200, response.text
        route = "/api/cameras/cameras/cam1/pipelines"
        body = {
            "preset": "external_objects", "provider_id": "org.example.events", "binding_id": "door",
            "source_id": "observations", "classes": ["Person", "cat", "dog", "cat"], "enabled": True,
        }
        preview = client.post(route + "/presets/preview", json=body)
        assert preview.status_code == 200, preview.text
        proposed = preview.json()["pipeline"]
        assert client.get(route).json()["pipelines"] == []
        assert _operator_ids(proposed) == [
            "camera.tracked_objects", "vision.tracked_object_activity", "core.record_occurrence",
        ]
        assert _node_config(proposed, "camera.tracked_objects")["classes"] == ["person", "cat", "dog"]
        edges = proposed["graph"]["edges"]
        assert all(edge["queue"]["drop_policy"] == "block" for edge in edges)
        assert all(edge["lifecycle"]["compact_updates"] is False for edge in edges)
        sink = _node_config(proposed, "core.record_occurrence")
        assert sink["captures_enabled"] is sink["enrich"] is False
        assert sink["notice"] == "none"
        assert sink["scope"] == {"camera_ids": ["cam1"]}
        assert _node_config(proposed, "vision.tracked_object_activity") == {
            key: sink[key] for key in ("objective_id", "kind", "scope")
        }

        response = client.post(route + "/presets", json=body)
        assert response.status_code == 200, response.text
        saved = client.get("/api/pipelines/" + response.json()["pipeline_name"]).json()
        assert proposed["graph"] == saved["graph"]
        assert proposed["enabled"] is saved["enabled"] is False
        assert client.get(route).json()["pipelines"][0]["source_ids"] == ["observations"]
        for change, status in [
            ({"preset": "event_detection"}, 409),
            ({"processing_server_id": "remote"}, 409),
            ({"binding_id": "other"}, 409),
            ({"provider_id": "org.example.uninstalled"}, 409),
            ({"classes": []}, 422),
            ({"signals": ["person"]}, 422),
        ]:
            assert client.post(route + "/presets/preview", json={**body, **change}).status_code == status


def test_external_recipe_maps_only_a_compatible_source_and_can_link_recording(tmp_path, monkeypatch):
    with _create_client(tmp_path, monkeypatch) as client:
        _register_recipe_provider(client)
        response = client.patch("/api/settings/extensions/com.toposync.cameras", json={
            "devices": [_observation_camera()],
        })
        assert response.status_code == 200, response.text
        _add_mapped_composition(client)
        route = "/api/cameras/cameras/cam1/pipelines/presets/preview"
        body = {
            "preset": "external_objects", "provider_id": "org.example.events", "binding_id": "door",
            "source_id": "observations", "classes": ["dog"], "composition_id": "yard", "recording_reference": True,
        }
        space = client.get("/api/composition").json()
        props = space["elements"][0]["props"]
        points = props.pop("control_point_sets")[0]["control_points"]
        scope = {
            "compatible_source_ids": ["observations"], "compatible_roles": ["custom"], "physical_view_id": "other",
        }
        corners = ("top_left", "top_right", "bottom_right", "bottom_left")
        props["calibrated_views"] = [{
            "id": "door", "stream_scope": scope,
            "projection_model": {
                "type": "image_quad_on_world",
                "world_quad": {corner: point["world"] for corner, point in zip(corners, points, strict=True)},
            },
        }]
        assert client.put("/api/composition", json=space).status_code == 200
        assert client.post(route, json=body).status_code == 409
        scope["physical_view_id"] = "wide"
        assert client.put("/api/composition", json=space).status_code == 200
        response = client.post(route, json=body)
        assert response.status_code == 200, response.text
        pipeline = response.json()["pipeline"]
        assert _operator_ids(pipeline) == [
            "camera.tracked_objects", "camera.camera_mapping", "vision.tracked_object_activity",
            "camera.recording_reference", "core.record_occurrence",
        ]
        assert _node_config(pipeline, "camera.recording_reference") == {
            "provider_id": "org.example.events", "binding_id": "door",
        }
        assert _node_config(pipeline, "camera.camera_mapping")["composition_id"] == "yard"


def test_event_detection_recipe_uses_bound_signal_and_available_local_categories(tmp_path, monkeypatch):
    with _create_client(tmp_path, monkeypatch) as client:
        _register_recipe_provider(client)
        _configure_camera(client)
        _add_mapped_composition(client)
        route = "/api/cameras/cameras/cam1/pipelines/presets/preview"
        body = {
            "preset": "event_detection", "provider_id": "org.example.events", "binding_id": "door",
            "source_id": "main", "classes": ["dog", "cat"], "enabled": True,
        }
        assert client.post(route, json={**body, "classes": ["box"]}).status_code == 422
        response = client.post(route, json=body)
        assert response.status_code == 200, response.text
        pipeline = response.json()["pipeline"]
        assert _operator_ids(pipeline) == [
            "camera.event_gate", "camera.source", "vision.detect", "vision.track", "camera.frame_occurrence",
            "vision.activity_evidence", "core.record_occurrence",
        ]
        assert _node_config(pipeline, "camera.event_gate")["signals"] == ["motion"]
        assert _node_config(pipeline, "camera.event_gate")["fail_open"] is False
        assert _edge_config(pipeline, "gate", "source")["to"]["port"] == "gate"
        assert _node_config(pipeline, "camera.source")["gate_min_observation_seconds"] == 5.0
        assert _node_config(pipeline, "vision.detect")["categories"] == ["dog", "cat"]
        assert _node_config(pipeline, "camera.frame_occurrence")["categories"] == ["dog", "cat"]
        assert pipeline["enabled"] is False

        response = client.post(route, json={
            **body, "signals": ["pet"], "min_short_px": 30, "composition_id": "yard",
            "recording_reference": True,
        })
        assert response.status_code == 200, response.text
        pipeline = response.json()["pipeline"]
        assert _operator_ids(pipeline) == [
            "camera.event_gate", "camera.source", "vision.detect", "vision.filter_size",
            "camera.camera_mapping", "vision.track", "camera.frame_occurrence",
            "vision.activity_evidence", "camera.recording_reference", "core.record_occurrence",
        ]
        assert _node_config(pipeline, "camera.event_gate")["signals"] == ["pet"]
        assert _node_config(pipeline, "vision.filter_size") == {"min_long_px": 0, "min_short_px": 30}


def test_object_recipe_preparation_uses_candidate_without_mutating_or_persisting_it(tmp_path, monkeypatch):
    from fastapi import Request

    with _create_client(tmp_path, monkeypatch) as client:
        store = client.app.state.config_store
        before = client.portal.call(store.get_config)
        candidate = before.model_copy(deep=True)
        candidate.settings.extensions["com.toposync.cameras"] = {"devices": [_observation_camera()]}
        original = candidate.model_copy(deep=True)

        async def prepare():
            return await client.app.state.services.call(
                "cameras.pipelines.prepare", request=Request({"type": "http", "app": client.app}),
                candidate=candidate, camera_id="cam1", recipe={
                    "preset": "external_objects", "provider_id": "org.example.import",
                    "source_id": "observations", "classes": ["cat"], "enabled": True,
                },
            )

        prepared = client.portal.call(prepare)
        assert prepared.enabled is False
        assert prepared.graph["nodes"][0]["config"]["source_id"] == "observations"
        assert candidate == original
        assert client.portal.call(store.get_config) == before


def test_hybrid_object_classes_cannot_overlap():
    from toposync_ext_cameras.object_recipes import validate_disjoint_classes

    validate_disjoint_classes(["person"], ["cat", "dog"])
    with pytest.raises(ValueError, match="category"):
        validate_disjoint_classes(["person"], [" cat ", "PERSON"])


def test_external_recipe_requires_vision_but_does_not_require_a_detector(tmp_path, monkeypatch):
    with _create_client(tmp_path, monkeypatch, include_vision=False, patch_model_readiness=False) as client:
        _configure_camera(client)
        _register_recipe_provider(client)
        response = client.post("/api/cameras/cameras/cam1/pipelines/presets/preview", json={
            "preset": "external_objects", "provider_id": "org.example.events",
            "binding_id": "door", "source_id": "main", "classes": ["person"],
        })
        assert response.status_code == 409
        assert "Install Vision" in response.json()["detail"]


def test_external_recipe_checks_provider_use_before_resolving_binding(tmp_path, monkeypatch):
    from fastapi import HTTPException

    with _create_client(tmp_path, monkeypatch) as client:
        _configure_camera(client)
        authorize = client.app.state.auth.authorize

        def deny_provider(*args, **kwargs):
            if kwargs.get("action") == "core:extension:use" and kwargs.get("resource_selector") == "org.example.events":
                raise HTTPException(403, "Extension denied")
            return authorize(*args, **kwargs)

        monkeypatch.setattr(client.app.state.auth, "authorize", deny_provider)
        route = "/api/cameras/cameras/cam1/pipelines/presets"
        body = {
            "preset": "external_objects", "provider_id": "org.example.events",
            "binding_id": "door", "source_id": "main", "classes": ["person"],
        }
        assert client.post(route + "/preview", json=body).status_code == 403
        assert client.post(route, json=body).status_code == 403
        assert client.get("/api/cameras/cameras/cam1/pipelines").json()["pipelines"] == []
