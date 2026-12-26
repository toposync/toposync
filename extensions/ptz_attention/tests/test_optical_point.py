"""Optical visits share the controller and lease with the existing fixed routes."""

import asyncio
import sys
from dataclasses import replace
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient
from pydantic import ValidationError

from test_controller import profile
import test_event_routes as event_routes
from test_event_routes import request, settle
from test_framing import observed_packet
from test_pipeline_api_plugin import MutableConfigStore, attention_pipeline
from toposync.runtime.services import ServiceRegistry
from toposync_ext_ptz_attention import optical_point
from toposync_ext_ptz_attention.api import _validate_profile, create_router
from toposync_ext_ptz_attention.models import AttentionIntent, AttentionTarget
from toposync_ext_ptz_attention.pipelines import PtzAttentionRequestRuntime
from toposync_ext_ptz_attention.plugin import PtzAttentionExtension
from toposync_ext_ptz_attention.store import AttentionStore


route_rig = event_routes.rig
BINDING = {"binding_id": "calibrated", "revision": 2, "zoom_source_id": "tele"}


def configured(**changes):
    defaults = dict(mode="live_panorama", composition_id="", home_view_id="", eligible_view_ids=[],
                    same_head_observer_acknowledged=True, optical_point=BINDING,
                    event_policies=[{"event_type": kind, "priority": priority}
                                    for kind, priority in (("low", 1), ("tie", 1), ("high", 8))])
    return profile(**(defaults | changes))


def observation(clock, key="one", kind="low", *, car=False, subject_id="selected", **changes):
    data = request(clock, key=key, kind=kind, car=car, **changes).model_dump()
    data["framing_observation"].pop("panorama")
    point = dict(observation_id=f"capture-{data['capture_evidence']['sequence']}",
                 area_id="street", subject_id=subject_id, occupancy_id="occupied",
                 subject_category=data["subject_category"], published_at=clock())
    return AttentionIntent.model_validate(data | {"target": {"optical_observation": point},
                                                  "occupancy_id": point["occupancy_id"]})


@pytest.fixture
def optical(route_rig):
    clock, camera, controller, store, state = route_rig
    store.replace_profile(configured())
    state.update(plans=[], arrivals=[], decision="move", pulses=(2, 3))

    async def check(**context):
        return dict(status="ready", attention_qualified=True, commands_per_leg=4, **context) | state.get("check", {})

    async def resolve(*, target, **context):
        assert "ray" not in target and "panorama" not in target["framing"]
        state["plans"].append(target)
        return dict(await check(**context), observation_id=target["observation_id"], plan_id="plan",
                    expires_at=clock()+1.1, decision=state["decision"], guard_coverage=.4,
                    target_coverage=.95, panorama_point={"x": .1, "y": .6},
                    outbound_seconds=2. if state["decision"] == "move" else 0.) | state["response"]

    async def run(*, destination, lease_id, fence, command_id, target_provider, original_valid,
                  original, command_reservation, return_command_reservation, photo_deadline_monotonic):
        state["photo_deadline"] = photo_deadline_monotonic
        assert lease_id and fence and original["reference"]["evidence_id"] == "first"
        state["calls"].append(destination)
        if "gate" in state:
            await state["gate"].wait()
        target = target_provider()
        decision = destination["decision"]
        accepted = bool(target and await original_valid())
        reservations = []
        outbound = returning = 0
        if accepted and decision == "move":
            for _ in range(state["pulses"][0]):
                reservation = command_reservation()
                if reservation:
                    assert not reservation["returning"]
                    reservations.append(reservation["command"])
                    outbound += 1
            if outbound:
                state["arrivals"].append(target["event_type"])
                for _ in range(state["pulses"][1]):
                    reservation = return_command_reservation()
                    if reservation:
                        assert reservation["returning"]
                        reservations.append(reservation["command"])
                        returning += 1
            else:
                accepted = False
        elif accepted:
            assert command_reservation() is None and return_command_reservation() is None
        return dict(kind="optical_point", decision=decision, command_id=command_id, physical_state="stopped",
                    recovery_required=False, status="completed" if accepted else "failed", reason="refused",
                    commands=outbound+returning, outbound_commands=outbound, return_commands=returning,
                    acknowledged_commands=len(reservations),
                    reservations=reservations, movement_observed=bool(outbound), photo_verified=accepted,
                    arrival_verified=bool(outbound), return_verified=bool(returning)) | state.get("receipt", {})

    controller.services.register(optical_point.CHECK, check)
    controller.services.register(optical_point.RESOLVE, resolve)
    controller.services.register(optical_point.RUN, run)
    return route_rig


@pytest.mark.parametrize("change", [
    dict(follow_view_updates=True), dict(operator_managed=True), dict(mode="live_preset"),
    dict(same_head_observer_acknowledged=False), dict(equal_priority_policy="newest_confirmed"),
    dict(eligible_view_ids=["other"]), dict(panorama_element_id="map"), dict(source_id="tele"),
    dict(event_policies=[dict(event_type="low", route=dict(job_id="map", route_id="one", route_revision=1))]),
    dict(campaign_ends_at=1234, campaign_command_budget=dict(maximum_commands=5, return_commands_reserved=3)),
])
def test_optical_mode_is_exclusive(change):
    with pytest.raises(ValidationError):
        configured(**change)


def test_api_rechecks_observer_and_binding_before_live_resume(optical):
    _, camera, controller, store, state = optical
    policy = configured()
    store.delete_profile(policy.id)
    config = MutableConfigStore([attention_pipeline("other")])
    app = FastAPI()
    app.include_router(create_router(controller, store, config_store=config))
    payload = policy.model_dump(mode="json")
    command = dict(profile_id=policy.id)
    with TestClient(app) as client:
        base = "/api/ptz-attention"
        rejected = client.post(base + "/profiles", json=payload)
        assert rejected.status_code == 409
        assert rejected.json()["detail"]["code"] == "optical_observer_mismatch"
        assert store.get_profile(policy.id) is None
        config.pipelines = [attention_pipeline("front")]
        assert client.post(base + "/profiles", json=payload).status_code == 201
        assert client.post(base + "/pause", json=command).status_code == 200
        for check in (dict(revision=99), dict(commands_per_leg=3), dict(attention_qualified=False)):
            state["check"] = check
            assert client.post(base + "/resume", json=command).status_code == 409
            assert store.get_profile(policy.id).mode == "paused"
        state["check"] = {}
        assert client.post(base + "/resume", json=command).status_code == 200
        assert store.get_profile(policy.id).optical_point == policy.optical_point
    assert not camera.acquires and not state["calls"]


@pytest.mark.asyncio
async def test_validation_exposes_only_verified_counts_for_the_selected_binding(optical):
    _, _, controller, _, state = optical
    progress = dict(required_marks=3, repetitions=3, completed_marks=1, passes=[3, 2])
    state["check"] = dict(attention_qualified=False, qualification_progress=dict(progress, coordinates=[.1, .2]))
    shadow = await _validate_profile(controller, configured(mode="shadow"))
    assert shadow["ok"] and shadow["qualification_progress"] == progress
    live = await _validate_profile(controller, configured())
    assert not live["ok"] and live["qualification_progress"] == progress
    state["check"]["revision"] = 3
    assert "qualification_progress" not in await _validate_profile(controller, configured(mode="shadow"))
    state["check"] = dict(qualification_progress=dict(progress, passes=[True]))
    assert "qualification_progress" not in await _validate_profile(controller, configured())


@pytest.mark.asyncio
async def test_validate_requires_the_bound_revision_and_qualification_for_live_only(optical):
    _, _, controller, _, state = optical
    assert (await _validate_profile(controller, configured()))["ok"]
    for check in (dict(revision=3), dict(attention_qualified=False), dict(zoom_source_id="other"), dict(commands_per_leg=1)):
        state["check"] = check
        assert not (await _validate_profile(controller, configured()))["ok"]
        shadow = await _validate_profile(controller, configured(mode="shadow"))
        assert shadow["ok"] and shadow["issues"]


@pytest.mark.asyncio
@pytest.mark.parametrize("decision", ["move", "guard", "observe"])
async def test_single_photo_preserves_evidence_and_reports_actual_movement(optical, decision):
    clock, camera, controller, store, state = optical
    state["decision"] = decision
    if decision == "observe":
        state["response"] = dict(attention_qualified=False, reason="qualification_pending")
        store.replace_profile(configured(mode="shadow"))
    await controller.submit_intent(observation(clock))
    await settle(controller)
    assert state["dispatched"] == []
    decisions = store.list_decisions()[0]
    if decision == "observe":
        assert not camera.acquires and not state["calls"]
        outcome = next(d for d in decisions if d.action == "shadow_focus")
        assert outcome.reason == "qualification_pending"
    else:
        outcome = next(d for d in decisions if d.action == "route_completed")
        assert outcome.details["photo_verified"] is True
        assert outcome.details["commands"] == (5 if decision == "move" else 0)
        assert outcome.details["acknowledged_commands"] == outcome.details["commands"]
        assert outcome.details["reservations"] == list(range(1, outcome.details["commands"] + 1))
        assert "job_id" not in state["calls"][0]
    assert outcome.details["decision"] == decision
    assert outcome.details["kind"] == "optical_point"
    assert outcome.details["guard_coverage"] == .4
    assert not store.is_recovery_required("front")


@pytest.mark.asyncio
async def test_shadow_close_recognizes_only_the_completed_optical_event(optical):
    clock, camera, controller, store, state = optical
    store.replace_profile(configured(mode="shadow"))
    state["decision"] = "observe"
    state["response"] = dict(attention_qualified=False, reason="attention_physical_qualification_required")
    opened = observation(clock, car=True)
    await controller.submit_intent(opened)
    await settle(controller)
    clock.advance(0.467)
    # These events share the same parking occupancy but only one was opened.
    other = observation(clock, key="other", car=True, lifecycle="close", sequence=2)
    await controller.submit_intent(observation(clock, car=True, lifecycle="close", sequence=2))
    await controller.submit_intent(other)
    decisions = store.list_decisions()[0]
    assert [d.event_key for d in decisions if d.action == "shadow_focus"] == [opened.key]
    assert sorted((d.event_key, d.reason) for d in decisions if d.action == "intent_ignored") == sorted([
        (opened.key, "route_shadow_completed"),
        (other.key, "unknown_close"),
    ])
    assert not camera.acquires and not state["calls"] and not state["dispatched"]


@pytest.mark.asyncio
async def test_each_leg_is_bounded_and_departure_cannot_spend_return_budget(optical):
    clock, _, controller, store, state = optical
    policy = configured(campaign_ends_at=clock()+120,
                        campaign_command_budget={"maximum_commands": 6, "return_commands_reserved": 4})
    store.replace_profile(policy)
    state["pulses"] = (5, 5)
    await controller.submit_intent(observation(clock))
    await settle(controller)
    outcome = next(d for d in store.list_decisions()[0] if d.action == "route_completed")
    assert (outcome.details["outbound_commands"], outcome.details["return_commands"]) == (2, 4)
    assert store.campaign_command_budget(policy)["consumed"] == 6


@pytest.mark.asyncio
@pytest.mark.parametrize("mixed", [dict(kind="route"), dict(commands=2), dict(reservations=[1, 2]),
                                   dict(acknowledged_commands=100), dict(acknowledged_commands=True),
                                   dict(return_verified=False), dict(photo_verified=False),
                                   dict(movement_observed=False), dict(command_id="stale")])
async def test_ambiguous_receipt_requires_recovery(optical, mixed):
    clock, _, controller, store, state = optical
    state["receipt"] = mixed
    await controller.submit_intent(observation(clock))
    await settle(controller)
    assert store.is_recovery_required("front")
    failure = next(d for d in store.list_decisions()[0] if d.action == "fault")
    assert failure.details["recovery_required"]
    assert failure.details["commands"] == 5
    if "command_id" in mixed or "kind" in mixed or "acknowledged_commands" in mixed:
        assert "acknowledged_commands" not in failure.details


@pytest.mark.asyncio
async def test_failed_return_distinguishes_reservations_acknowledgement_and_observed_movement(optical):
    clock, _, controller, store, state = optical
    state["receipt"] = dict(status="failed", reason="photo_unavailable", return_reason="guard_changed",
                            recovery_required=True, return_verified=False, physical_state="unknown",
                            acknowledged_commands=3, photo_verified=False)
    await controller.submit_intent(observation(clock))
    await settle(controller)
    failure = next(d for d in store.list_decisions()[0] if d.action == "fault")
    assert failure.details["reason"] == "photo_unavailable"
    assert failure.details["return_reason"] == "guard_changed"
    assert failure.details["physical_state"] == "unknown"
    assert failure.details["movement_observed"] and not failure.details["return_verified"]
    assert failure.details["commands"] == 5 and failure.details["acknowledged_commands"] == 3


@pytest.mark.asyncio
@pytest.mark.parametrize("change", ["high", "tie", "changed", "revoked", "expired"])
async def test_revalidation_uses_same_subject_and_yields_to_higher_priority_only(optical, change):
    clock, _, controller, _, state = optical
    gate = state["gate"] = asyncio.Event()
    await controller.submit_intent(observation(clock, key="second"))
    await asyncio.sleep(0)
    if change in ("high", "tie"):
        await controller.submit_intent(observation(clock, key="first", kind=change))
    elif change == "changed":
        clock.advance(.1)
        await controller.submit_intent(observation(clock, key="second", lifecycle="update",
                                                   sequence=2, subject_id="other"))
    elif change == "revoked":
        state["stored"] = False
    else:
        clock.advance(1.2)
    gate.set()
    await settle(controller)
    await settle(controller)
    assert state["arrivals"] == {"high": ["high"], "tie": ["low"]}.get(change, [])


@pytest.mark.asyncio
@pytest.mark.parametrize("elapsed, expected", [(8.25, ["low"]), (10., [])])
async def test_preparation_is_not_counted_twice_and_fresh_frame_cannot_renew_window(optical, elapsed, expected):
    clock, _, controller, _, state = optical
    state["response"] = dict(expires_at=clock()+12.)
    state["gate"] = asyncio.Event()
    eligibility = clock()
    await controller.submit_intent(observation(clock))
    await settle(controller)
    assert state["photo_deadline"] == pytest.approx(eligibility + 10.)
    clock.advance(elapsed)
    await controller.submit_intent(observation(clock, lifecycle="update", sequence=2))
    state["gate"].set()
    await settle(controller)
    assert state["arrivals"] == expected


@pytest.mark.asyncio
async def test_one_car_and_a_separate_person_on_the_same_occupancy(optical):
    clock, _, controller, _, state = optical
    for key, car in (("arriving", True), ("passing", False), ("reappeared", True)):
        await controller.submit_intent(observation(clock, key=key, car=car))
        await settle(controller)
        clock.advance(20)
    assert len(state["arrivals"]) == 2


@pytest.mark.asyncio
async def test_rate_limit_counts_trips_but_campaign_reservations_count_pulses(optical):
    clock, _, controller, store, state = optical
    store.replace_profile(configured(max_movements_per_minute=2))
    for episode in ("one", "two", "throttled"):
        await controller.submit_intent(observation(clock, key=episode))
        await settle(controller)
        clock.advance(15.)
    assert state["arrivals"] == ["low", "low"]
    assert any(d.reason == "movement_rate_limit" for d in store.list_decisions()[0])


@pytest.mark.asyncio
@pytest.mark.parametrize("interrupt", ["pause", "suspend", "shutdown"])
async def test_interruption_before_first_reservation_requires_no_physical_recovery(optical, interrupt):
    clock, _, controller, store, state = optical
    state["gate"] = asyncio.Event()
    await controller.submit_intent(observation(clock))
    await settle(controller)
    assert state["calls"] and not state["arrivals"]
    if interrupt == "pause":
        await controller.pause(configured().id)
    elif interrupt == "suspend":
        state["suspension"] = {"mode": "manual"}
        await settle(controller)
    else:
        await controller.shutdown()
    assert not store.is_recovery_required("front")
    assert not state["arrivals"]


@pytest.mark.asyncio
@pytest.mark.parametrize("reserved", [False, True])
async def test_optical_restart_debt_is_armed_only_with_first_persisted_pulse(optical, tmp_path, reserved):
    clock, _, controller, _, state = optical
    state["gate"] = asyncio.Event()
    disk = tmp_path / "attention.sqlite3"
    store = AttentionStore(disk)
    store.create_profile(configured())
    controller.store = store
    await controller.submit_intent(observation(clock))
    await settle(controller)
    runtime = controller._devices["front"]
    if reserved:
        assert runtime.optical_visit.reserve(store, runtime.session_id, configured(), returning=False)
        store.update_session(runtime.session_id, details={"recovery_on_restart": False})
    runtime.navigation_task.cancel()
    await asyncio.gather(runtime.navigation_task, return_exceptions=True)
    store.close()
    reopened = AttentionStore(disk)
    try:
        assert reopened.is_recovery_required("front") is reserved
    finally:
        reopened.close()


@pytest.mark.asyncio
async def test_recovery_requires_a_matching_closed_operation_and_does_not_resume_the_profile(optical):
    clock, _, controller, store, state = optical
    state["receipt"] = dict(status="failed", recovery_required=True, return_verified=False)
    await controller.submit_intent(observation(clock))
    await settle(controller)
    failure = next(d for d in store.list_decisions()[0] if d.action == "fault")
    proof = dict(**optical_point.context(configured()), command_id=failure.details["command_id"],
                 return_verified=True, physical_state="stopped")
    await controller.pause(configured().id)
    confirm = controller.optical_recovery_confirmed
    for change in (dict(camera_id="other"), dict(binding_id="other"), dict(command_id="other"),
                   dict(revision=True), dict(source_id="other"), dict(physical_state="moving"),
                   dict(return_verified=1), dict(zoom_source_id="other")):
        assert not await confirm(**(proof | change))
        assert store.is_recovery_required("front")
    device = controller._devices["front"]
    device.lease_id = "in-progress"
    assert not await confirm(**proof)
    device.lease_id = ""
    assert await confirm(**proof) and await confirm(**proof)
    assert not store.is_recovery_required("front")
    assert store.get_profile(configured().id).mode == "paused"
    assert device.state == "MANUAL_OVERRIDE"
    assert len([d for d in store.list_decisions()[0] if d.reason == "optical_recovery_confirmed"]) == 1
    assert len(state["calls"]) == 1


@pytest.mark.asyncio
async def test_only_latest_live_visit_can_be_reconciled_after_restart(tmp_path):
    policy = configured()
    app = FastAPI()
    app.state.config_store = SimpleNamespace(paths=SimpleNamespace(data_dir=tmp_path))
    plugin = PtzAttentionExtension()
    services = ServiceRegistry()
    await plugin.setup(app, bus=None, services=services)
    try:
        store = app.state.ptz_attention_store
        store.create_profile(policy)
        for command in ("older", "latest"):
            session = store.start_session(ptz_device_id=policy.camera_id, profile_id=policy.id, event_key=command,
                preset_token="", priority=3, details=dict(**optical_point.context(policy), kind="optical_point",
                    mode="live_panorama", initial_command_id=command, commands=1))
            if command == "older":
                store.end_session(session, outcome="fault")
    finally:
        await plugin.shutdown()
    services = ServiceRegistry()
    await plugin.setup(app, bus=None, services=services)
    try:
        store = app.state.ptz_attention_store
        assert store.is_recovery_required("front")
        proof = dict(**optical_point.context(policy), return_verified=True, physical_state="stopped")
        confirmation = "ptz_attention.optical_recovery_confirmed"
        assert not await services.call(confirmation, **proof, command_id="older")
        assert store.is_recovery_required("front")
        assert await services.call(confirmation, **proof, command_id="latest")
        assert not store.is_recovery_required("front")
    finally:
        await plugin.shutdown()


def test_older_cameras_keeps_presets_and_refuses_unverifiable_region(monkeypatch):
    monkeypatch.setitem(sys.modules, "toposync_ext_cameras.processing.regions", None)
    assert profile(mode="live_preset").home_view_id == "home"
    with pytest.raises(ValidationError, match="camera_region_validation_unavailable"):
        event_routes.configured()


def test_optical_observation_cannot_carry_caller_coordinates():
    with pytest.raises(ValidationError):
        AttentionTarget(optical_observation=dict(observation_id="id", subject_category="person",
            area_id="area", occupancy_id="car", subject_id="track", published_at=1., ray=[0, 0, 1]))


@pytest.mark.asyncio
@pytest.mark.parametrize("case", ["bound", "replay", "wrong_subject", "no_area", "mapped"])
async def test_request_operator_preserves_single_frame_and_original_or_rejects(case):
    selected = configured(mode="shadow") if case != "mapped" else event_routes.configured("shadow")
    controller = SimpleNamespace(store=SimpleNamespace(get_profile=lambda _: selected),
                                 submit_intent=AsyncMock(), record_operator_rejection=lambda **_: None)
    operator = PtzAttentionRequestRuntime({"profile_id": selected.id}, None, controller)
    packet = observed_packet()
    payload = packet.payload
    payload.pop("world_anchor")
    payload["subject"].update(id="person", category="person", type="event")
    handle = dict(observation_id="fresh", occupancy_id="occupied", area_id="street",
                  subject_id="selected", subject_category="person", published_at=1000.)
    activity = dict(optical_observation=handle, area_id="street", kind="person_near_car",
                    occupancy_id="occupied", reason="confirmed")
    reference = dict(occurrence_id="episode", participant_id="picked", evidence_id="first",
                     observed_at=1000., privacy_revision=1)
    payload.update(camera_id="front", event_type="high", tracklet_id="selected", parking_activity=activity,
                   occurrence_reference=reference, media={"ts": 1000.}, activity_observation={
                       **reference, "camera_id": "front", "source_id": "wide", "lifecycle": "OPEN",
                       "episode_id": "person", "category": "person", "member_id": "member",
                       "capture_instance": "decoder", "capture_generation": 1, "frame_sequence": 4})
    if case == "wrong_subject":
        handle["subject_id"] = "different"
    elif case == "no_area":
        activity["reason"] = "base_outside"
    elif case == "replay":
        packet = replace(packet, metadata={"replay": True})
    await operator.process_packet(packet, SimpleNamespace(node_id="attention", pipeline_name="street"))
    if case != "bound":
        controller.submit_intent.assert_not_awaited()
        return
    submitted = controller.submit_intent.await_args.args[0]
    assert submitted.original_capture.reference.evidence_id == "first"
    assert submitted.target.service_payload() == {"optical_observation": handle}
    target = optical_point.target(selected, submitted.model_copy(update={"event_at": 1000.}), 1000.)
    assert target["framing"]["source_width"] == 201
    assert target["sequence"] == target["framing"]["sequence"] == 4
    assert "panorama" not in target["framing"]


@pytest.mark.asyncio
@pytest.mark.parametrize("mode", ["shadow", "live_panorama"])
async def test_idle_optical_preparation_only_warms_live_binding(optical, mode):
    _, camera, controller, store, _ = optical
    selected = configured(mode=mode)
    store.replace_profile(selected)
    warm = AsyncMock(return_value={"prepared": True})
    controller.services.register("cameras.panorama.prepare_optical_point", warm)
    await controller.tick_once()
    await asyncio.sleep(0)
    if mode == "live_panorama":
        warm.assert_awaited_once_with(**optical_point.context(selected))
    else:
        warm.assert_not_awaited()
    assert not camera.acquires
