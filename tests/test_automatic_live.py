import asyncio
import time
from dataclasses import replace

import pytest

from test_auth_ingress import _create_ingress_client
from test_auth_local import _create_client, _setup_owner
from test_automatic_managed_lines import wall
from test_automatic_observations import configuration, register_observation_operators, registry
from toposync.runtime.automatic import AutomaticIntent, LIVE_OBSERVATION
from toposync.runtime.config_store import ConfigWriteError, Pipeline
from toposync.runtime.pipelines import PipelineGraphCompiler, SourceOperatorRuntime, TransformOperatorRuntime
from toposync.runtime.pipelines.runtime import Packet
from toposync.runtime.pipelines.shared_runtime import build_merged_pipeline_plan
from toposync_ext_cameras.automatic import (
    managed_line_rules, managed_live_rules, plan_observation, register_automatic_planner,
)
from toposync_ext_cameras.passage_exposure import register_passage_exposure
from toposync_ext_cameras.unusual_passage import register_unusual_passage

pytestmark = pytest.mark.usefixtures("legacy_automatic")


def test_fresh_owner_pause_restart_and_legacy(tmp_path, monkeypatch):
    with _create_client(tmp_path, monkeypatch) as client:
        owner = _setup_owner(client)["user"]["id"]
        state = client.get("/api/automatic").json()["configuration"]
        assert state["enabled"] and state["managed_owner_id"] == owner
        assert state["defaults"][LIVE_OBSERVATION]["enabled"]
        result = client.put("/api/automatic", json={"configuration": {"enabled": False}, "expected_revision": 0})
        assert result.status_code == 200
        paused = result.json()["configuration"]
        assert paused["defaults"] == state["defaults"]
    with _create_client(tmp_path, monkeypatch) as client:
        controller = client.app.state.automatic
        assert not controller.state.enabled
        assert controller.state.managed_owner_id == owner
        config = client.portal.call(controller.store.get_config).model_copy(deep=True)
        del config.settings.core["automatic"]
        client.portal.call(controller.store.save_config, config)
    with _create_client(tmp_path, monkeypatch) as client:
        assert not client.app.state.automatic.state.enabled
        assert not client.app.state.automatic.state.observes_sources


@pytest.mark.parametrize("mode", ["ingress", "hybrid", "bypass"])
def test_first_authorized_owner_only(tmp_path, monkeypatch, mode):
    with _create_ingress_client(tmp_path, monkeypatch, mode=mode) as client:
        headers = {"x-remote-user-id": "first"}
        first = client.get("/api/automatic", headers=headers).json()["configuration"]
        assert first["managed_owner_id"]
        second = client.get("/api/automatic", headers={"x-remote-user-id": "another"}).json()["configuration"]
        assert second["managed_owner_id"] == first["managed_owner_id"]


def test_owner_setup_survives_interrupted_automatic_write(tmp_path, monkeypatch):
    with _create_client(tmp_path, monkeypatch) as client:
        controller = client.app.state.automatic

        async def interrupted(owner):
            raise ConfigWriteError()

        with monkeypatch.context() as patch:
            patch.setattr(controller.store, "bind_initial_automatic_owner", interrupted)
            owner = _setup_owner(client)["user"]["id"]
            assert controller.state.awaiting_initial_owner
        state = client.get("/api/automatic").json()["configuration"]
        assert state["managed_owner_id"] == owner
        assert state["enabled"] and not controller.state.awaiting_initial_owner


def test_non_owner_cannot_enroll_or_see_positions(tmp_path, monkeypatch):
    monkeypatch.setenv("TOPOSYNC_AUTH_INGRESS_ROLE", "member")
    with _create_ingress_client(tmp_path, monkeypatch) as client:
        headers = {"x-remote-user-id": "member"}
        assert client.get("/api/automatic/positions?composition_id=ground", headers=headers).status_code == 403
        assert client.put("/api/automatic", headers=headers, json={
            "expected_revision": 0, "configuration": {"enabled": True, "managed_owner_id": "member"},
        }).status_code == 403
        assert client.app.state.automatic.state.awaiting_initial_owner


def test_camera_projects_and_protects_with_one_detector():
    config = configuration()
    config.compositions[0].elements.append(wall())
    operators = registry()
    register_passage_exposure(operators)
    register_unusual_passage(operators)
    plans = []
    rules = managed_live_rules(configuration=config) + managed_line_rules(configuration=config)
    for rule in rules:
        if rule["summary"]["camera_id"] == "a":
            intent = AutomaticIntent.model_validate(rule["intent"])
            graph = plan_observation(intent=intent, configuration=config)["graph"]
            plans.append(Pipeline(name=rule["id"], graph=graph))
    assert len(plans) == 3
    merged = build_merged_pipeline_plan(PipelineGraphCompiler(operators).compile_many(plans)).merged_pipeline
    identifiers = [node.operator_id for node in merged.nodes]
    assert identifiers.count("camera.source") == identifiers.count("vision.detect") == 1
    assert "camera.line_crossing" in identifiers
    assert not {"core.notify", "core.store_images", "core.record_occurrence"}.intersection(identifiers)


@pytest.mark.parametrize("mode", ["enforced", "ingress"])
def test_live_camera_lifecycle(tmp_path, monkeypatch, mode):
    starts = []
    frames = []

    class Source(SourceOperatorRuntime):
        async def run(self, context):
            starts.append(1)
            while not context.cancel_event.is_set():
                await context.emit(Packet.create(stream_id="video", payload={"camera_id": "a"}))
                await context.sleep(0.08)

    class Detector(TransformOperatorRuntime):
        async def process_packet(self, packet, context):
            return [replace(packet, payload={"camera_id": "a", "source": {"role": "main", "source_id": "a"}, "vision": {"detections": list(frames)}})]

    create = _create_client if mode == "enforced" else _create_ingress_client
    with create(tmp_path, monkeypatch) as client:
        if mode == "enforced":
            _setup_owner(client)
        else:
            client.headers.update({"x-remote-user-id": "owner"})
            assert client.get("/api/automatic").status_code == 200
        controller = client.app.state.automatic
        register_observation_operators(controller.operators)
        register_automatic_planner(controller.services)
        controller.services.register("vision.detector.config_blocker", lambda **_: None)
        for operator, runtime in (("camera.source", Source), ("vision.detect", Detector)):
            items = controller.operators._items
            items[operator] = replace(items[operator], diagnostics_factory=None,
                                      runtime_factory=lambda *_, runtime=runtime: runtime())
        store = controller.store
        config = configuration()
        config.settings.core = client.portal.call(store.get_config).settings.core
        elements = config.compositions[0].elements
        mapping = elements.pop(1)
        devices = config.settings.extensions["com.toposync.cameras"]["devices"]
        second = devices.pop()

        def save():
            client.portal.call(store.save_config, config.model_copy(deep=True))
            for _ in range(2):
                client.portal.call(client.app.state.pipelines_orchestrator._reconcile)
            config.settings.core = client.portal.call(store.get_config).settings.core

        def status():
            return client.get("/api/automatic").json()["managed"]

        def wait_for(predicate):
            deadline = time.monotonic() + 5
            while not predicate():
                assert time.monotonic() < deadline, status()
                client.portal.call(asyncio.sleep, 0.05)

        def observed(count):
            return any(item.get("live", {}).get("count") == count for item in status())

        save()
        wait_for(lambda: observed(0))
        assert len(controller.leases) == 1, status()
        assert len(starts) == 1
        frames.append({"label": "person", "bbox01": [0.2, 0.1, 0.4, 0.6], "score": 0.98})
        wait_for(lambda: observed(1))
        assert next(item for item in status() if item.get("live"))["live"]["last_detection_at"]
        positions = "/api/automatic/positions?composition_id=ground"
        assert client.get(positions).json()["positions"] == []
        elements.append(mapping)
        save()
        wait_for(lambda: client.get(positions).json()["positions"])
        assert len(controller.leases) == 2, status()
        points = client.get(positions).json()["positions"]
        assert len(points) == 1, status()
        assert points[0]["x"] == pytest.approx(0.3)
        assert points[0]["z"] == pytest.approx(0.6)
        assert client.get(positions + "-other").json()["positions"] == []
        frames.clear()
        wait_for(lambda: not client.get(positions).json()["positions"] and observed(0))
        devices.append(second)
        save()
        assert len(controller.leases) == 4
        second["enabled"] = False
        save()
        assert len(controller.leases) == 2
        second["enabled"] = True
        save()
        assert len(controller.leases) == 4
        devices[1]["metadata"] = {"exclude_automatic": True}
        save()
        assert len(controller.leases) == 2
        assert any(rule["camera_id"] == "b" and rule["reason"] == "camera_excluded" for rule in status())
        def set_live(enabled):
            state = client.get("/api/automatic").json()["configuration"]
            state["defaults"][LIVE_OBSERVATION]["enabled"] = enabled
            result = client.put("/api/automatic", json={"configuration": state, "expected_revision": state["revision"]})
            assert result.status_code == 200
            assert result.json()["configuration"]["enabled"]
            config.settings.core = client.portal.call(store.get_config).settings.core

        set_live(False)
        assert not controller.leases
        set_live(True)
        save()
        assert len(controller.leases) == 2
        devices[0]["enabled"] = False
        save()
        assert not controller.leases and client.get(positions).json()["positions"] == []
        devices[0]["enabled"] = True
        save()
        assert len(controller.leases) == 2
        mapping.props["control_point_sets"][0]["control_points"][0]["world"]["x"] = 0.1
        save()
        assert len(controller.leases) == 1
        assert any(rule["reason"] == "source_preparation_changed" for rule in status())
        assert not client.get(positions).json()["positions"]
        devices[0]["sources"][0]["view_id"] = "replacement"
        save()
        assert not controller.leases
        assert any(rule["reason"] == "source_preparation_changed" for rule in status())
        devices[0]["metadata"] = {"exclude_automatic": True}
        save()
        assert not controller.leases and client.get(positions).json()["positions"] == []
