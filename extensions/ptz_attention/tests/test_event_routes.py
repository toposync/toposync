"""Route profiles own exactly one round trip. No fallback to free navigation."""

import asyncio

import pytest
from pydantic import ValidationError

from toposync_ext_ptz_attention.models import AttentionIntent, AttentionProfile
from test_panorama_attention import environment, event, panorama_profile


def configured(mode="live_panorama", **overrides):
    data = panorama_profile(mode=mode).model_dump()
    for policy in data["event_policies"]:
        policy["route"] = {"job_id": "panorama", "route_id": policy["event_type"], "route_revision": 3}
    data["same_head_observer_acknowledged"] = True
    return AttentionProfile.model_validate({**data, **overrides})


def request(clock, key="one", kind="low", lifecycle="open", sequence=1, generation=1, car=False):
    data = event(clock, key, kind, lifecycle).model_dump()
    capture = dict(capture_instance="reader", generation=generation, sequence=sequence, published_at=clock())
    data.update(capture_evidence=capture, subject_category="car" if car else "person",
        occupancy_id="parking-1" if car else "",
        original_capture=dict(reference=dict(occurrence_id=key, evidence_id="first", participant_id="subject",
                                             observed_at=1., privacy_revision=1),
            episode_id=key, member_id="member", category="car" if car else "person", camera_id="front",
            source_id="wide", capture_instance="reader", capture_generation=1, frame_sequence=1),
        framing_observation=dict(**capture, camera_id="front", source_id="wide", source_width=1000, source_height=500,
            bbox01=(.2, .2, .3, .4), boundary_contact=False,
            panorama=dict(job_id="panorama", revision=1, composition_id="yard", source_artifact_id="frame",
                          geometry_digest="geometry", center_ray=[0,0,1], corner_rays=[[0,0,1]]*4)))
    return AttentionIntent.model_validate(data)


@pytest.fixture
def rig():
    clock, camera, services, state, free, _, store, controller = environment(mode="live_panorama", qualified=True)
    store.replace_profile(configured())
    state.update(stored=True, suspension={"mode":"active"}, dispatched=[], calls=[], response={})
    async def resolve(*, target, **kwargs):
        return dict(status="ready", attention_qualified=True, ray=[0,0,1], outbound_seconds=4., **kwargs) | state["response"]
    async def run(**kwargs):
        state["calls"].append(kwargs)
        if state.get("gate"):
            await state["gate"].wait()
        if not await kwargs["original_valid"]() or not kwargs["target_provider"]():
            return dict(status="failed", commands=0, physical_state="stopped", command_id=kwargs["command_id"],
                        reason="target_invalid")
        state["dispatched"].append(kwargs["destination"]["route_id"])
        for name in ("command_reservation", "return_command_reservation"):
            if name in kwargs:
                assert kwargs[name]()
        return dict(status="completed", command_id=kwargs["command_id"], physical_state="stopped",
                    arrival_verified=True, return_verified=True, commands=2) | state.get("receipt", {})
    async def suspension(**kwargs):
        return state["suspension"]
    async def original(**kwargs):
        return state["stored"]
    services.register("cameras.panorama.resolve_attention_route", resolve)
    async def check(**kwargs):
        return await resolve(target=None, **kwargs)
    services.register("cameras.panorama.check_attention_route", check)
    services.register("cameras.panorama.run_attention_route", run)
    services.register("cameras.control.automation_suspension", suspension)
    services.register("occurrences.capture_confirmed", original)
    yield clock, camera, controller, store, state
    assert not free
    store.close()


async def settle(controller):
    for _ in range(3):
        await asyncio.sleep(0)
        await controller.tick_once()


@pytest.mark.parametrize("changes", [
    {"follow_view_updates": True}, {"operator_managed": True}, {"equal_priority_policy": "newest_confirmed"},
    {"same_head_observer_acknowledged": False}, {"mode": "live_preset"},
    {"event_policies": [{"event_type": "a", "route": {"job_id": "j", "route_id": "r", "route_revision": 1}},
                        {"event_type": "b"}]},
])
def test_route_contract(changes):
    with pytest.raises(ValidationError):
        configured(**changes)


@pytest.mark.asyncio
async def test_round_trip_consumes_event_and_reserves_return(rig):
    clock, camera, controller, store, state = rig
    policy = configured(campaign_ends_at=clock()+120,
                        campaign_command_budget={"maximum_commands": 2, "return_commands_reserved": 1})
    store.replace_profile(policy)
    await controller.submit_intent(request(clock))
    await settle(controller)
    assert state["dispatched"] == ["low"]
    assert camera.acquires == 1
    assert store.campaign_command_budget(policy)["consumed"] == 2
    actions = [d.action for d in store.list_decisions()[0]]
    assert actions.count("route_completed") == 1 and "return_home_submitted" not in actions
    assert not store.is_recovery_required("front")


@pytest.mark.asyncio
async def test_observation_only_and_missing_original_never_control_camera(rig):
    clock, camera, controller, store, state = rig
    state["stored"] = False
    await controller.submit_intent(request(clock))
    await settle(controller)
    assert camera.acquires == 0
    store.replace_profile(configured("shadow"))
    await controller.submit_intent(request(clock, "two", "high"))
    await settle(controller)
    assert not state["calls"] and not camera.acquires
    assert any(d.action == "shadow_focus" for d in store.list_decisions()[0])


@pytest.mark.asyncio
@pytest.mark.parametrize("change", ["expired", "different_epoch", "closed", "preempted", "refresh", "revoked"])
async def test_refresh_is_bound_to_the_original_before_dispatch(rig, change):
    clock, _, controller, store, state = rig
    state["gate"] = asyncio.Event()
    await controller.submit_intent(request(clock))
    await asyncio.sleep(0)
    assert len(state["calls"]) == 1
    clock.advance(1.3 if change in ("expired", "refresh") else .1)
    if change in ("different_epoch", "refresh", "closed"):
        await controller.submit_intent(request(clock, sequence=2, generation=2 if change == "different_epoch" else 1,
            lifecycle="close" if change == "closed" else "update"))
    if change == "preempted":
        await controller.submit_intent(request(clock, "two", "high"))
    if change == "revoked":
        state["stored"] = False
    state["gate"].set()
    await settle(controller)
    assert ("low" in state["dispatched"]) == (change == "refresh")
    if change == "preempted":
        assert state["dispatched"] == ["high"]


@pytest.mark.asyncio
async def test_manual_pause_ending_preserves_user_view_and_discards_the_queue(rig):
    clock, camera, controller, store, state = rig
    state["suspension"] = {"mode": "paused"}
    await controller.submit_intent(request(clock))
    clock.advance(121)
    state["suspension"] = {"mode": "active", "reason": "manual_pause_ended"}
    await settle(controller)
    assert not camera.acquires and not state["calls"]
    assert any(d.reason == "manual_view_preserved" for d in store.list_decisions()[0])


@pytest.mark.asyncio
@pytest.mark.parametrize("response", [{"route_revision": 4}, {"attention_qualified": False},
                                      {"status": "unavailable", "reason": "guard_sufficient"}])
async def test_invalid_destination_does_not_fall_back_to_click(rig, response):
    clock, camera, controller, store, state = rig
    state["response"] = response
    await controller.submit_intent(request(clock))
    await settle(controller)
    assert not state["calls"] and not camera.acquires
    assert controller.status()[0].state != "FAULT"


@pytest.mark.asyncio
async def test_unconfirmed_return_stops_subsequent_trips(rig):
    clock, camera, controller, store, state = rig
    state["receipt"] = {"return_verified": False}
    await controller.submit_intent(request(clock))
    await settle(controller)
    await controller.submit_intent(request(clock, "two", "high"))
    assert store.is_recovery_required("front")
    assert camera.acquires == 1 and controller.status()[0].state == "FAULT"


@pytest.mark.asyncio
async def test_shadow_counts_each_arrival_once_without_consuming_the_live_attempt(rig):
    clock, camera, controller, store, state = rig
    store.replace_profile(configured("shadow"))
    for key, kind, car in (("arrival", "low", True), ("visitor", "high", False), ("resumed", "low", True)):
        await controller.submit_intent(request(clock, key, kind, car=car))
        await settle(controller)
        clock.advance(20)
    assert not camera.acquires
    assert [d.event_key for d in store.list_decisions()[0] if d.action == "shadow_focus"] == [
        request(clock, "visitor", "high").key, request(clock, "arrival", car=True).key,
    ]
    store.replace_profile(configured())
    await controller.submit_intent(request(clock, "live", car=True))
    await settle(controller)
    assert state["dispatched"] == ["low"]


@pytest.mark.asyncio
async def test_car_reappearing_with_new_track_does_not_renew_arrival(rig):
    clock, _, controller, store, state = rig
    await controller.submit_intent(request(clock, car=True))
    await settle(controller)
    clock.advance(20)
    await controller.submit_intent(request(clock, "new", car=True))
    await settle(controller)
    assert state["dispatched"] == ["low"]
    assert any(d.reason == "route_already_attempted" for d in store.list_decisions()[0])


@pytest.mark.asyncio
async def test_api_rejects_an_older_route_even_when_the_panorama_is_qualified(rig):
    from toposync_ext_ptz_attention.api import _validate_profile

    clock, camera, controller, store, state = rig
    assert (await _validate_profile(controller, configured()))["ok"]
    state["response"] = {"route_revision": 99}
    stale = await _validate_profile(controller, configured())
    assert not stale["ok"]
    assert any(i["code"] == "route_not_ready" for i in stale["issues"])
    assert not camera.acquires


@pytest.mark.asyncio
async def test_manual_pause_expiry_after_restart_does_not_override_user_or_clear_recovery(rig):
    from toposync_ext_ptz_attention.controller import PtzAttentionController

    clock, camera, controller, store, state = rig
    store.mark_recovery_required("front", reason="process_restarted_position_unknown")
    restarted = PtzAttentionController(store=store, services=controller.services, clock=clock)
    state["suspension"] = {"mode": "active", "reason": "manual_pause_ended"}
    await settle(restarted)
    assert store.is_recovery_required("front")
    assert restarted.status()[0].state == "FAULT"
    assert not camera.acquires and not state["calls"]


@pytest.mark.asyncio
async def test_pipeline_retry_after_restarting_controller_cannot_duplicate_dispatch(rig):
    from toposync_ext_ptz_attention.controller import PtzAttentionController

    clock, camera, controller, store, state = rig
    await controller.submit_intent(request(clock))
    await settle(controller)
    restarted = PtzAttentionController(store=store, services=controller.services, clock=clock)
    clock.advance(12)
    await restarted.submit_intent(request(clock))
    await settle(restarted)
    assert state["dispatched"] == ["low"]
    assert camera.acquires == 1


@pytest.mark.asyncio
@pytest.mark.parametrize("lag, expected", [(1.3, ["low"]), (7, [])])
async def test_delayed_open_allows_fresh_update_without_resetting_photo_window(rig, lag, expected):
    clock, _, controller, store, state = rig
    opening = request(clock)
    clock.advance(lag)
    await controller.submit_intent(opening)
    assert not state["calls"]
    await controller.submit_intent(request(clock, lifecycle="update", sequence=2))
    await settle(controller)
    assert state["dispatched"] == expected


@pytest.mark.asyncio
async def test_duplicate_occurrence_cannot_control_again_from_another_node(rig):
    clock, camera, controller, store, state = rig
    await controller.submit_intent(request(clock))
    await settle(controller)
    clock.advance(20)
    await controller.submit_intent(request(clock).model_copy(update={"key":"other-node", "node_id":"changed"}))
    await settle(controller)
    assert camera.acquires == 1 and state["dispatched"] == ["low"]


@pytest.mark.asyncio
async def test_fresh_open_includes_transit_time_in_photo_window(rig):
    clock, camera, controller, store, state = rig
    state["response"] = {"outbound_seconds": 8.9}
    opening = request(clock)
    clock.advance(1.2)
    await controller.submit_intent(opening)
    await settle(controller)
    assert any(d.reason == "route_photo_window_elapsed" for d in store.list_decisions()[0])
    assert not state["calls"] and not camera.acquires


@pytest.mark.asyncio
async def test_lease_lost_during_route_cannot_stop_or_release_the_new_owner(rig):
    clock, camera, controller, store, state = rig
    state["gate"] = asyncio.Event()
    await controller.submit_intent(request(clock))
    await asyncio.sleep(0)
    assert len(state["calls"]) == 1
    camera.renew_error = True
    camera.lease = {"ptz_device_id": "front", "lease_id": "manual", "fence": 8}
    clock.advance(8)
    await controller.tick_once()
    state["gate"].set()
    await asyncio.sleep(0)
    assert store.is_recovery_required("front")
    assert not state["dispatched"] and not camera.commands
    assert not camera.releases and not camera.emergency_calls
    assert camera.lease["lease_id"] == "manual"


@pytest.mark.asyncio
async def test_manual_suspension_interrupted_trip_is_durable_and_no_legacy_return(rig):
    clock, camera, controller, store, state = rig
    state["gate"] = asyncio.Event()
    await controller.submit_intent(request(clock))
    await asyncio.sleep(0)
    assert not await controller.return_home("front_attention")
    assert controller.status()[0].state == "ACQUIRING"
    state["suspension"] = {"mode":"timed"}
    await controller.tick_once()
    assert store.is_recovery_required("front")
    state["suspension"] = {"mode":"active","reason":"manual_pause_ended"}
    clock.advance(121)
    await settle(controller)
    assert controller.status()[0].state == "FAULT"
    assert not await controller.return_home("front_attention", allow_expired_recovery=True)
    assert store.is_recovery_required("front") and not state["dispatched"]
    assert camera.acquires == 1
