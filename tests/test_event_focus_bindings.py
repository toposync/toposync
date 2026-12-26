"""A saved lifecycle branch is the origin of a focus, including in shared runtimes."""

import asyncio
from dataclasses import replace
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

from toposync.runtime.notifications.runtime import NotificationsRuntime
from toposync.runtime.pipelines import OperatorRegistry, PipelineGraphCompiler, register_builtin_operators
from toposync.runtime.pipelines.editing import pipeline_revision
from toposync.runtime.pipelines.inspection import pipeline_inspection_revision
from toposync.runtime.pipelines.occurrence_sink import RecordOccurrenceRuntime
from toposync.runtime.pipelines.runtime import Lifecycle, Packet
from toposync.runtime.pipelines.shared_runtime import PipelineBundleRuntime
from toposync.runtime.services import ServiceRegistry
from toposync_ext_cameras.panorama_optical_bindings import pipeline_binding, same_pipeline_binding
from toposync_ext_cameras.pipelines import register_camera_pipeline_operators
from toposync_ext_ptz_attention import optical_point
from toposync_ext_ptz_attention.api import create_router
from toposync_ext_ptz_attention.bindings import (
    check_observer_binding, event_focus_binding, event_focus_binding_issue,
)
from toposync_ext_ptz_attention.controller import PtzAttentionController
from toposync_ext_ptz_attention.models import AttentionProfile
from toposync_ext_ptz_attention.store import AttentionStore
from toposync_ext_ptz_attention.pipelines import PtzAttentionRequestRuntime, _event_evidence, register_pipeline_operators
from toposync_ext_vision.activity_evidence import ActivityEvidenceRuntime
from toposync_ext_vision.processing.tasks.crop_objects import VisionCropObjectsRuntime

from test_activity_media import media_store
from test_activity_pipeline import dependencies
from test_camera_optical_decision import REFERENCE, _pipeline
from test_camera_parking_activity import vehicle
from test_camera_parking_optical import Scene


def profile():
    return AttentionProfile(id="profile", name="Parking", mode="live_panorama", camera_id="one",
        ptz_device_id="one", source_id="wide", same_head_observer_acknowledged=True,
        equal_priority_policy="keep_current", event_focus={"min_redirect_seconds": 10},
        optical_point={"binding_id": "parking", "revision": 1, "zoom_source_id": "zoom"},
        event_policies=[{"event_type": "car_arrival.front"}])


def config_store(*pipelines):
    return SimpleNamespace(get_config=AsyncMock(return_value=SimpleNamespace(pipelines=pipelines)))


def policy(pipeline):
    return pipeline_binding(pipeline, "one", "wide", REFERENCE)


@pytest.mark.parametrize("problem", [
    "disabled", "disabled_node", "disabled_edge", "disconnect", "diagnostic", "merge", "wrong_source",
    "no_lifecycle", "no_original", "dropped_close", "wrong_node", "no_occurrence", "wrong_revision",
])
def test_another_enabled_branch_of_the_same_profile_cannot_authorize_focus(problem):
    pipeline = _pipeline()
    other = _pipeline()
    other.name = "other"
    expected = policy(pipeline)
    assert expected["event_focus"]["pipeline_revision"] == pipeline_revision(pipeline)
    nodes = {node["id"]: node for node in pipeline.graph["nodes"]}
    edges = pipeline.graph["edges"]
    node_id = "attention"
    revisions = {"street": pipeline_inspection_revision(pipeline)}
    if problem == "disabled":
        pipeline.enabled = False
    elif problem == "disabled_node":
        nodes["attention"]["enabled"] = False
    elif problem == "disabled_edge":
        edges[-1]["enabled"] = False
    elif problem == "disconnect":
        edges.pop()
    elif problem == "diagnostic":
        next(edge for edge in edges if edge["from"]["node"] == "parking")["from"]["port"] = "observations"
    elif problem == "merge":
        edges.append(dict(edges[-1], uid="second"))
    elif problem == "wrong_source":
        nodes["source"]["config"]["source_id"] = "other"
    elif problem == "no_lifecycle":
        nodes["occurrence"]["config"]["forward_lifecycle"] = False
    elif problem == "no_original":
        nodes["occurrence"]["config"]["captures_enabled"] = False
    elif problem == "dropped_close":
        edges[-1]["queue"]["drop_policy"] = "drop_oldest"
    elif problem == "wrong_node":
        node_id = "other"
    elif problem == "no_occurrence":
        nodes["occurrence"]["operator"] = "core.throttle"
    else:
        pipeline.display_name = "Changed after runtime start"
    issue, revision = asyncio.run(check_observer_binding(
        config_store(pipeline, other), profile(), pipeline_name="street", node_id=node_id,
        inspection_revisions=revisions))
    assert issue and not revision
    if problem != "wrong_node":
        assert not same_pipeline_binding(expected, policy(pipeline))


def test_live_profile_and_resume_require_their_own_event_binding_but_shadow_is_available():
    selected = profile()
    store = AttentionStore(None)
    services = ServiceRegistry()
    controller = PtzAttentionController(store=store, services=services)
    app = FastAPI()
    app.include_router(create_router(controller, store, config_store=config_store(_pipeline())))
    capability = {}

    async def check(**binding):
        return dict(binding, status="ready", commands_per_leg=4, attention_qualified=True, **capability)

    services.register(optical_point.CHECK, check)
    services.register("cameras.control.snapshot", AsyncMock(return_value=dict(automation_ready=True)))
    for service, ready in controller.service_status(selected).items():
        if not ready:
            services.register(service, AsyncMock(side_effect=AssertionError("validation attempted camera control")))
    try:
        with TestClient(app, base_url="http://testserver/api/ptz-attention/") as client:
            payload = selected.model_dump(mode="json")
            shadow = dict(payload, mode="shadow")
            validation = client.post("profiles/validate", json=shadow).json()
            assert validation["ok"] and validation["issues"][0]["severity"] == "warning"
            assert client.post("profiles", json=shadow).status_code == 201
            denied = client.put("profiles/profile", json=payload)
            assert denied.status_code == 409
            assert denied.json()["detail"]["issues"][0]["code"] == "event_focus_binding_required"
            assert store.get_profile(selected.id).mode == "shadow"
            capability["event_focus_profile_id"] = selected.id
            assert client.put("profiles/profile", json=payload).status_code == 200
            command = {"profile_id": selected.id}
            assert client.post("pause", json=command).status_code == 200
            for other in (None, "different"):
                capability["event_focus_profile_id"] = other
                assert client.post("resume", json=command).status_code == 409
                assert store.get_profile(selected.id).mode == "paused"
            capability["event_focus_profile_id"] = selected.id
            assert client.post("resume", json=command).status_code == 200
    finally:
        store.close()


def test_legacy_binding_retains_photo_support_without_gaining_event_authority():
    pipeline = _pipeline()
    current = policy(pipeline)
    legacy = {key: value for key, value in current.items() if key != "event_focus"}
    assert same_pipeline_binding(legacy, current)
    assert "event_focus" not in legacy
    assert not same_pipeline_binding(current, legacy)
    assert not same_pipeline_binding(legacy, dict(current, model_id="different"))
    assert not asyncio.run(event_focus_binding_issue(None, profile().model_copy(update={"event_focus": None}), None))


def test_missing_camera_capability_disables_only_event_focus(monkeypatch):
    import toposync_ext_cameras.panorama_optical_bindings as camera

    monkeypatch.delattr(camera, "event_focus_path")
    config = config_store(_pipeline())
    selected = profile()
    for candidate, expected in ((selected, "event_focus_path_unavailable"),
                                (selected.model_copy(update={"event_focus": None}), None)):
        assert asyncio.run(check_observer_binding(
            config, candidate, pipeline_name="street", node_id="attention")) == (expected, "")


def test_parking_clocks_cannot_be_supplied_by_relation_or_replay():
    packet = Packet.create(stream_id="event", lifecycle=Lifecycle.OPEN, payload={
        "media": {"ts": 100}, "parking_activity": {"kind": "car_arrival", "stopped_at": 90,
            "expires_at": 690, "observed_seconds": 0},
        "spatial_relation_event": {"expires_at": 9000, "pipeline_revision": "a" * 64},
    })
    assert not _event_evidence(packet, "")
    pipeline = {"pipeline_revision": "1" * 64}
    activity = packet.payload["parking_activity"]
    for invalid in (True, float("nan"), -1, 101):
        activity["stopped_at"] = invalid
        assert _event_evidence(packet, "1" * 64) == pipeline
    activity["stopped_at"] = 90
    for invalid in (True, float("inf"), 90, 691):
        activity["expires_at"] = invalid
        assert "expires_at" not in _event_evidence(packet, "1" * 64)
    activity.update(kind="person_near_car", expires_at=690, observed_seconds=3.5)
    assert _event_evidence(packet, "1" * 64) == dict(pipeline, stopped_at=90, observed_seconds=3.5)
    packet.metadata["replay"] = True
    assert _event_evidence(packet, "1" * 64) == pipeline


def test_occurrence_forwards_the_selected_close_and_dispatch_rechecks_the_runtime(tmp_path):
    async def scenario():
        scene = Scene(tmp_path)
        pipeline = _pipeline()
        nodes = {node["id"]: node["config"] for node in pipeline.graph["nodes"]}
        nodes["attention"].pop("hold_after_close_seconds")
        history = NotificationsRuntime(data_dir=tmp_path)
        history.activity_media = media_store(tmp_path)
        services = dependencies(history)
        other = _pipeline()
        other.name = "other"
        services.config_store = config_store(pipeline, other)
        selected = profile()
        controller = SimpleNamespace(store=SimpleNamespace(get_profile=lambda _: selected),
            submit_intent=AsyncMock(), record_operator_rejection=Mock())
        sink = RecordOccurrenceRuntime(nodes["occurrence"], services)
        crop = VisionCropObjectsRuntime(nodes["activity_capture"])
        activity = ActivityEvidenceRuntime(nodes["activity_evidence"])
        runtime = PtzAttentionRequestRuntime(nodes["attention"], services, controller)
        registry = OperatorRegistry()
        register_builtin_operators(registry)
        register_camera_pipeline_operators(registry)
        register_pipeline_operators(registry, controller)
        report = PipelineGraphCompiler(registry).compile_many([pipeline, other])
        bundle = PipelineBundleRuntime(report, registry, services)
        physical = bundle.plan.occurrence_to_merged_node_id[("street", "attention")]
        context = SimpleNamespace(pipeline_name=bundle.bundle_name, node_id=physical,
            stats_node_occurrences=services.pipeline_stats_node_occurrences[physical],
            inspection_revisions={"street": pipeline_inspection_revision(pipeline)})

        async def forward(packet):
            cropped, = await crop.process_packet(packet, None)
            observation, = await activity.process_packet(cropped, None)
            recorded, = await sink.process_packet(observation, None)
            await runtime.process_packet(recorded, context)
            return controller.submit_intent.await_args.args[0]

        await sink.prepare(None)
        try:
            events = []
            for tick, x in enumerate([.14, .17] + [.2]*9):
                events.extend(await scene.feed(100 + tick / 2, vehicle(x)))
            opened, = events
            intent = await forward(opened)
            assert intent.key == f"one:street:attention:{opened.payload['event_id']}"
            assert intent.original_capture.episode_id == intent.event_id
            assert event_focus_binding(intent) == policy(pipeline)["event_focus"]
            for key in ("stopped_at", "expires_at", "observed_seconds"):
                assert intent.event_evidence[key] == opened.payload["parking_activity"][key]
            assert not await event_focus_binding_issue(services.config_store, selected, intent)
            closed, = scene.runtime._close("unconfirmed", ("interior", 11.5))
            await runtime.process_packet(replace(closed, metadata={"replay": True}), context)
            controller.submit_intent.assert_awaited_once()
            assert controller.record_operator_rejection.call_args.kwargs["reason"] == "event_focus_replay"
            controller.record_operator_rejection.reset_mock()
            closing = await forward(closed)
            assert closing.key == intent.key and closing.lifecycle == "close"
            assert closing.close_cause == "interior" and closing.unobserved_seconds == 11.5
            assert closing.hold_after_close_seconds is None
            pipeline.display_name = "Reconfigured after preparation"
            assert await event_focus_binding_issue(
                services.config_store, selected, intent) == "event_focus_pipeline_changed"
            assert await event_focus_binding_issue(
                services.config_store, selected, intent.model_copy(update={"node_id": "other"}))
            context.stats_node_occurrences += (("other", "attention"),)
            await runtime.process_packet(opened, context)
            controller.record_operator_rejection.assert_called_once()
            assert controller.submit_intent.await_count == 2
        finally:
            await sink.shutdown()
            history.activity_media.storage.close()
            history.store._conn.close()

    asyncio.run(scenario())
