"""Real event-focus arbitration and navigation on a simulated two-lens camera."""

import asyncio
import json
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest
from fastapi import FastAPI

import test_camera_optical_focus as optical_bench
from test_camera_parking_optical import graph
from test_camera_panorama_optical_navigation import ray
from toposync.runtime.config_store import Pipeline
from toposync.runtime.services import ServiceRegistry
from toposync_ext_cameras.panorama_optical_bindings import pipeline_binding
from toposync_ext_cameras.panorama_optical_points import register_optical_points
from toposync_ext_ptz_attention import optical_point
from toposync_ext_ptz_attention.controller import PtzAttentionController
from toposync_ext_ptz_attention.models import AttentionIntent, AttentionProfile, OpticalObservation
from toposync_ext_ptz_attention.store import AttentionStore


visit_setup = optical_bench.visit_setup
qualified = optical_bench.qualified


def _services(bench, head):
    # Head already supplies the simulated transport and detector. Export the actual
    # Cameras services, leaving their names and contracts under test.
    services = ServiceRegistry()
    head.register = services.register
    app = FastAPI()
    register_optical_points(app, head, head.visual)
    points = app.state.camera_optical_points
    points.current = bench.current
    for name, result in {
        "snapshot": dict(ptz_device_id="front", automation_ready=True, state="holding"),
        "automation_suspension": dict(mode="active"),
        "acquire": dict(ptz_device_id="front", **head.lease),
        "release": dict(ptz_device_id="front", **head.lease, ok=True),
        "renew": {}, "submit": {}, "emergency_stop": {},
    }.items():
        services.register("cameras.control." + name, AsyncMock(return_value=result))
    services.register("occurrences.capture_confirmed", AsyncMock(return_value=True))
    return services, points


def _intent(head, path):
    observation = head.observation
    target = observation.target
    evidence = {key: target[key] for key in ("capture_instance", "sequence", "generation", "published_at")}
    target["framing"] = dict(camera_id="front", source_id="wide", source_width=960, source_height=540,
                             bbox01=list(observation.image_box), boundary_contact=False, member_event_ids=[], **evidence)
    return AttentionIntent(
        key=f"front:{path['pipeline_id']}:{path['node_id']}:episode", event_id="episode", profile_id=path["profile_id"],
        ptz_device_id="front", pipeline_name=path["pipeline_id"], node_id=path["node_id"],
        event_type=target["event_type"], lifecycle="open", event_at=target["published_at"],
        received_at=target["published_at"], subject_category=target["subject_category"],
        occupancy_id=target["occupancy_id"], capture_evidence=evidence, framing_observation=target["framing"],
        event_evidence=dict(pipeline_revision=path["pipeline_revision"], observed_seconds=4.5),
        target=dict(optical_observation={key: target[key] for key in OpticalObservation.model_fields}),
        original_capture=dict(camera_id="front", source_id="wide", category="person", episode_id="episode",
                              member_id="member", capture_instance=head.job, capture_generation=head.generation,
                              frame_sequence=1, reference=dict(occurrence_id="episode", evidence_id="first",
                              participant_id="member", observed_at=target["published_at"], privacy_revision=1)),
    )


async def _wait_for(controller, store, state):
    async with asyncio.timeout(5):
        while True:
            await controller.tick_once()
            status, = controller.status()
            assert status.state != "FAULT", [(d.action, d.reason) for d in store.list_decisions()[0]]
            if status.state == state:
                return status
            await asyncio.sleep(.01)


@pytest.mark.anyio
async def test_event_focus_holds_real_optical_visit_until_close_and_verifies_return(qualified):
    bench, head, scope, _, _ = await qualified("observed-person")
    pipeline = Pipeline(name="park", enabled=True, graph=graph("profile"))
    nodes = {node["operator"]: node["config"] for node in pipeline.graph["nodes"]}
    nodes["camera.source"]["camera_id"] = "front"
    area, = nodes["camera.parking_activity"]["areas"]
    area["id"] = "street"
    area["region"].update(camera_id="front", reference=head.record["reference"])
    head.record["policy"] = pipeline_binding(pipeline, "front", "wide", head.record["reference"])
    path = head.record["policy"]["event_focus"]
    config = SimpleNamespace(get_config=AsyncMock(return_value=SimpleNamespace(pipelines=[pipeline])))
    services, points = _services(bench, head)
    head.target(.13).target["observation_id"] = "initial"
    intent = _intent(head, path)
    profile = AttentionProfile(
        id="profile", name="Event focus", camera_id="front", source_id="wide", ptz_device_id="front",
        optical_point={key: scope[key] for key in ("binding_id", "zoom_source_id", "revision")},
        mode="live_panorama", event_focus={}, equal_priority_policy="keep_current",
        same_head_observer_acknowledged=True, event_policies=[dict(event_type=intent.event_type, priority=8)],
        candidate_confirm_seconds=0, min_focus_seconds=0, close_grace_seconds=0,
    )
    store = AttentionStore(None)
    store.create_profile(profile)
    controller = PtzAttentionController(store=store, services=services, config_store=config)
    try:
        await controller.submit_intent(intent)
        status = await _wait_for(controller, store, "FOCUSED")
        assert status.event_focus.source_artifact_id == "street"
        assert status.event_focus.source_artifact_revision == 3
        assert status.lease_id == head.lease["lease_id"]
        assert points.holding and not points.running
        assert len(head.linked) == 1 and head.commands and head.angle > 0
        pending = head._read(points._recovery("front"))
        session = store._conn.execute("SELECT id, details_json FROM attention_session WHERE ended_at IS NULL").fetchone()
        assert pending["event_focus_id"] == session["id"]
        details = json.loads(session["details_json"])
        assert details["recovery_on_restart"] and details["return_pending"] and details["photo_verified"]
        outbound = len(head.commands)

        observed = head.target(0.)
        observed.center = ray(head.angle)
        observed.target.update(observation_id="reacquired", sequence=2)
        observed.capture_evidence.update(sequence=2)
        update = _intent(head, path).model_copy(update={"lifecycle": "update",
                                                      "original_capture": intent.original_capture})
        await controller.submit_intent(update)
        status = await _wait_for(controller, store, "FOCUSED")
        assert status.event_focus.reason == optical_point.HELD
        assert len(head.commands) == outbound and len(head.linked) == 1
        await controller.submit_intent(update.model_copy(update={"lifecycle": "close"}))
        status = await _wait_for(controller, store, "IDLE")
        assert not status.event_focus and not status.lease_id
        assert len(head.commands) > outbound and abs(head.angle) < .01
        assert not points.holding and not points.running
        assert not points._recovery("front").exists() and not store.is_recovery_required("front")
        closed, = store._conn.execute("SELECT id, details_json FROM attention_session WHERE ended_at IS NOT NULL")
        assert closed["id"] == session["id"]
        returned = json.loads(closed["details_json"])
        assert returned["return_verified"] and not returned["return_pending"]
        assert returned["commands"] == len(head.commands)
        services._services["cameras.control.release"].assert_awaited_once()
        services._services["cameras.control.submit"].assert_not_called()
    finally:
        await controller.shutdown()
        store.close()
