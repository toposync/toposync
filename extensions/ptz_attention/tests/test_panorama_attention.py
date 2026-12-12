"""Panorama attention contracts; synthetic results never qualify a device."""
import asyncio
import json
import math

import pytest
from pydantic import ValidationError
from toposync_ext_ptz_attention.api import _validate_profile
from toposync_ext_ptz_attention.controller import PtzAttentionController
from toposync_ext_ptz_attention.models import AttentionTarget, target_in_region
from toposync_ext_ptz_attention.store import AttentionStore
from test_controller import Clock, LiveCamera, intent, live_services, profile


def panorama_profile(**changes):
    return profile(panorama_element_id="camera-element", home_target={"x": 0, "z": 0},
        attention_region=[{"x": -2, "z": -2}, {"x": 2, "z": -2}, {"x": 2, "z": 2}, {"x": -2, "z": 2}],
        home_view_id="", eligible_view_ids=[], event_policies=[{"event_type": "low", "priority": 10}, {"event_type": "high", "priority": 50}], **changes)


async def complete_retarget(controller):
    for _ in range(3):
        await asyncio.sleep(0)
        await controller.tick_once()


def event(clock, name="one", kind="low", lifecycle="open", x=.5):
    return intent(name, kind, lifecycle, clock).model_copy(update={"target": AttentionTarget(world_anchor={"x": x, "z": 0})})


@pytest.mark.asyncio
async def test_navigation_fault_persists_original_code_without_recovering_automatically():
    from fastapi import HTTPException
    clock, camera, services, _, _, _, store, controller = environment(mode="live_panorama", qualified=True)
    async def failed(**request):
        raise HTTPException(409, detail={"code": "stop_unconfirmed"})
    services.register("cameras.panorama.navigate_attention", failed)
    await controller.submit_intent(event(clock))
    await asyncio.sleep(0)
    await controller.tick_once()
    decision = next(item for item in store.list_decisions()[0] if item.action == "fault")
    assert decision.reason == "panorama_arrival_unconfirmed"
    assert decision.details["cause_code"] == "stop_unconfirmed"
    assert decision.details["failure_stage"] == "verify_arrival"
    assert decision.details["cause_type"] == "HTTPException"
    assert store.is_recovery_required("front")
    acquires = camera.acquires
    clock.advance(120)
    await controller.submit_intent(event(clock, "new", "high"))
    await controller.tick_once()
    assert controller.status()[0].state == "FAULT" and camera.acquires == acquires
    await controller.shutdown()
    store.close()


@pytest.mark.asyncio
@pytest.mark.parametrize("mode", ["live_panorama", "shadow", "paused"])
@pytest.mark.parametrize("finish", ["shutdown", "pause"])
async def test_passive_preparation_is_idle_bounded_and_cancelled(mode, finish):
    clock, camera, services, _, _, _, store, controller = environment(
        mode="live_panorama" if mode == "paused" else mode, qualified=True)
    if mode == "paused":
        store.replace_profile(panorama_profile(mode="paused", resume_mode="live_panorama"))
    calls, finished = [], asyncio.Event()
    release = asyncio.Event()
    async def prepare(**kwargs):
        calls.append(kwargs)
        try:
            await release.wait()
        finally:
            finished.set()
    services.register("cameras.panorama.prepare_attention", prepare)
    await controller.tick_once()
    await asyncio.sleep(0)
    if mode != "live_panorama":
        assert not calls
    else:
        assert len(calls) == 1 and camera.acquires == 0
        clock.advance(20)
        await controller.tick_once()
        assert len(calls) == 1, "Never duplicate an active discovery"
        release.set()
        await asyncio.sleep(0)
        await controller.tick_once()
        await asyncio.sleep(0)
        assert len(calls) == 2
        await controller.tick_once()
        assert len(calls) == 2, "Completed discovery is refreshed at most every 15 seconds"
        release.clear()
        clock.advance(16)
        await controller.tick_once()
        await asyncio.sleep(0)
        finished.clear()
        if finish == "pause":
            await controller.pause(store.list_profiles()[0].id)
            await controller.tick_once()
            assert finished.is_set()
            assert not controller._preparations
    await controller.shutdown()
    if mode == "live_panorama":
        assert finished.is_set()
    assert not controller._preparations
    store.close()


@pytest.mark.asyncio
@pytest.mark.parametrize("operation", ["intent", "pause", "resume", "return"])
async def test_recovery_keeps_original_failure_until_return_is_verified(operation):
    clock, _, _, _, _, _, store, controller = environment(mode="live_panorama", qualified=True)
    current = store.list_profiles()[0]
    runtime = controller._runtime_for(current)
    runtime.state = "ACQUIRING"
    await controller._fault(current, runtime, "visual_arrival_unconfirmed")
    assert runtime.recovery_required
    if operation == "intent":
        await controller.submit_intent(event(clock))
    elif operation == "pause":
        paused = await controller.pause(current.id)
        assert paused.mode == "paused" and paused.resume_mode == "live_panorama"
        assert store.get_profile(current.id).mode == "paused"
    else:
        store.replace_profile(current.model_copy(update={"mode": "paused", "resume_mode": "live_panorama"}))
        if operation == "resume":
            with pytest.raises(RuntimeError, match="return_home_required"):
                await controller.resume(current.id)
        else:
            store.replace_profile(current.model_copy(update={"mode": "shadow"}))
            assert await controller.return_home(current.id) is False
    assert controller.status()[0].fault == "visual_arrival_unconfirmed"
    assert runtime.recovery_required
    await controller.shutdown()
    store.close()


@pytest.mark.asyncio
@pytest.mark.parametrize("finish", ["arrival", "expired", "closed", "preempt", "preempt_equal"])
@pytest.mark.parametrize("during_progress", [False, True])
async def test_live_follow_uses_latest_target_and_stops_on_loss(finish, during_progress):
    clock, camera, services, _, calls, cancelled, store, controller = environment(
        mode="live_panorama", qualified=True, blocked=True)
    store.replace_profile(panorama_profile(mode="live_panorama", follow_view_updates=True,
        candidate_confirm_seconds=.25, min_focus_seconds=0, close_grace_seconds=1,
        equal_priority_policy="newest_confirmed" if finish == "preempt_equal" else "keep_current",
        settle_timeout_seconds=10))
    release = asyncio.Event()
    async def navigate(**kwargs):
        calls.append(kwargs)
        try:
            await release.wait()
        except asyncio.CancelledError:
            cancelled.set()
            raise
        destination = kwargs["target_provider"]()
        camera.motion_epoch += 1
        return {**kwargs, "destination": destination, "returning": False,
            "stop_confirmed": True, "motion_epoch": camera.motion_epoch,
            "evidence": {"verified": True, "kind": "visual_aim_verified",
                "measurement": {"center_error_pixels": 1},
                "capture_evidence": {"capture_instance": "decoder", "generation": 1,
                    "sequence": 20, "published_at": clock()}}}
    services.register("cameras.panorama.navigate_attention", navigate)
    async def observe(sequence, x, lifecycle="update", name="one", kind="low"):
        await controller.submit_intent(event(clock, name=name, kind=kind, lifecycle=lifecycle, x=x)
            .model_copy(update={"capture_evidence": {"capture_instance": "decoder", "generation": 1,
                "sequence": sequence, "published_at": clock()}}))
    await observe(1, .1, "open")
    clock.advance(.3)
    await controller.tick_once()
    await asyncio.sleep(0)
    assert controller.status()[0].state == "ACQUIRING"
    clock.advance(.1)
    await observe(2, .7)
    assert calls[0]["target_provider"]()["ray"][0] == pytest.approx(.7 / math.sqrt(1.49))
    assert camera.acquires == 1, "The controller must retain its own lease while following"
    if during_progress:
        capture = {"capture_instance": "progress", "generation": 1, "sequence": 1, "published_at": clock()}
        calls[0]["progress_observer"]({**{key: calls[0][key] for key in ("command_id", "lease_id", "fence")},
            "destination": calls[0]["target_provider"](), "evidence": {"kind": "visual_following_progress",
                "arrival_verified": False, "stop_confirmed": False, "subject_visibility_verified": False,
                "measurement": {"center_error_pixels": 2.}, "capture_evidence": capture,
                "frame_geometry": {"capture_evidence": dict(capture)}}})
        await controller.tick_once()
        assert controller.status()[0].state == "FOLLOWING"
    if finish == "arrival":
        release.set()
        await asyncio.sleep(0)
        await controller.tick_once()
        assert controller.status()[0].state == "FOCUSED"
        assert controller.status()[0].active_target["ray"][0] == pytest.approx(.7 / math.sqrt(1.49))
    elif finish in {"preempt", "preempt_equal"}:
        clock.advance(.1)
        await observe(1, -.5, "open", "priority", "low" if finish == "preempt_equal" else "high")
        clock.advance(.3)
        await controller.tick_once()
        await asyncio.sleep(0)
        assert cancelled.is_set()
        await complete_retarget(controller)
        assert controller.status()[0].active_event_key.endswith(":priority")
    else:
        if finish == "closed":
            clock.advance(.1)
            await observe(3, .7, "close")
        else:
            clock.advance(2.1)
            with pytest.raises(RuntimeError, match="expired"):
                calls[0]["target_provider"]()
            await controller.tick_once()
        assert cancelled.is_set() and controller.status()[0].state == "GRACE"
        assert not any(item.action == "focus_acquired" for item in store.list_decisions()[0])
    await controller.shutdown()
    store.close()


@pytest.mark.asyncio
@pytest.mark.parametrize("stopped", [True, False])
@pytest.mark.parametrize("service_error", [False, True])
@pytest.mark.parametrize("following", [False, True])
async def test_navigator_observation_expiry_between_ticks_requires_stop(stopped, service_error, following):
    from fastapi import HTTPException
    clock, camera, services, _, calls, _, store, controller = environment(
        mode="live_panorama", qualified=True)
    store.replace_profile(panorama_profile(mode="live_panorama", follow_view_updates=following,
        candidate_confirm_seconds=.25, close_grace_seconds=5))

    code = "following_observation_expired" if following else "attention_interest_expired"
    async def expired(**kwargs):
        if service_error:
            from toposync_ext_cameras.panorama_capture import PanoramaCaptureError
            raise PanoramaCaptureError(code)
        raise HTTPException(409, detail={"code": code})

    services.register("cameras.panorama.navigate_attention", expired)
    await controller.submit_intent(event(clock).model_copy(update={"capture_evidence": {
        "capture_instance": "decoder", "generation": 1, "sequence": 1, "published_at": clock()}}))
    clock.advance(.3)
    await controller.tick_once()
    await asyncio.sleep(0)
    if not stopped:
        original = services.call

        async def unknown_stop(name, **kwargs):
            result = await original(name, **kwargs)
            if name == "cameras.control.snapshot":
                result = {**result, "geometry_safe": False, "motion_state": "unknown"}
            return result

        services.call = unknown_stop
    await controller.tick_once()
    assert controller.status()[0].state == (("GRACE" if following else "RETURNING") if stopped else "FAULT")
    assert not any(item.action == "focus_acquired" for item in store.list_decisions()[0])
    await controller.shutdown()
    store.close()


@pytest.mark.asyncio
@pytest.mark.parametrize("outcome", ["fresh", "expired", "invalid", "rate_limited"])
async def test_delayed_navigation_expiry_preserves_new_observation_for_reacquisition(outcome):
    from fastapi import HTTPException
    clock, camera, services, _, calls, _, store, controller = environment(
        mode="live_panorama", qualified=True)
    current = panorama_profile(mode="live_panorama", follow_view_updates=True,
        candidate_confirm_seconds=.25, close_grace_seconds=5, settle_timeout_seconds=10,
        max_movements_per_minute=1 if outcome == "rate_limited" else 6)
    store.replace_profile(current)
    cleanup_finished = asyncio.Event()

    async def navigate(**request):
        calls.append(request)
        if len(calls) == 1:
            await cleanup_finished.wait()
            raise HTTPException(409, detail={"code": "following_observation_expired"})
        await asyncio.Event().wait()

    services.register("cameras.panorama.navigate_attention", navigate)

    async def observe(sequence, x, lifecycle):
        await controller.submit_intent(event(clock, x=x, lifecycle=lifecycle).model_copy(update={
            "capture_evidence": {"capture_instance": "decoder", "generation": 1,
                                 "sequence": sequence, "published_at": clock()}}))

    await observe(1, .1, "open")
    clock.advance(.3)
    await controller.tick_once()
    await asyncio.sleep(0)
    clock.advance(2.1)
    with pytest.raises(RuntimeError, match="following_observation_expired"):
        calls[0]["target_provider"]()
    # A new packet arrives while the failed navigator finishes its Stop/cleanup.
    await observe(2, .7, "update")
    runtime = controller._runtime_for(current)
    tracked = runtime.events[event(clock).key]
    admission_started = tracked.interest_started_monotonic
    if outcome == "expired":
        clock.advance(current.follow_observation_timeout_seconds)
    elif outcome == "invalid":
        tracked.invalidate_following("following_target_unqualified")
    cleanup_finished.set()
    await asyncio.sleep(0)
    await controller.tick_once()
    if outcome in {"expired", "invalid"}:
        assert controller.status()[0].state == "GRACE"
        assert not tracked.open and len(calls) == 1
        assert not any(d.action == "focus_acquired" for d in store.list_decisions()[0])
        await controller.shutdown()
        store.close()
        return
    assert controller.status()[0].state == "CANDIDATE"
    assert tracked.open and tracked.interest_started_monotonic == admission_started
    assert not any(d.action in {"event_stale", "focus_acquired"} for d in store.list_decisions()[0])
    assert len(calls) == 1, "A fresh observation still requires candidate confirmation"
    clock.advance(.3)
    await controller.tick_once()
    await asyncio.sleep(0)
    assert len(calls) == (1 if outcome == "rate_limited" else 2)
    if outcome == "fresh":
        assert calls[-1]["destination"]["ray"][0] == pytest.approx(.7 / math.sqrt(1.49))
    assert camera.acquires == 1
    await controller.shutdown()
    store.close()


@pytest.mark.asyncio
async def test_lost_active_target_outside_region_keeps_last_qualified_grace_position():
    clock, _, _, _, _, _, store, controller = environment(
        mode="live_panorama", qualified=True, blocked=True)
    current = panorama_profile(mode="live_panorama", follow_view_updates=True,
        candidate_confirm_seconds=.25, min_focus_seconds=0, close_grace_seconds=5)
    store.replace_profile(current)

    async def observe(sequence, x, lifecycle):
        await controller.submit_intent(event(clock, x=x, lifecycle=lifecycle).model_copy(update={
            "capture_evidence": {"capture_instance": "decoder", "generation": 1,
                "sequence": sequence, "published_at": clock()}}))

    await observe(1, .5, "open")
    clock.advance(.3)
    await controller.tick_once()
    await asyncio.sleep(0)
    clock.advance(2.1)
    await controller.tick_once()
    assert controller.status()[0].state == "GRACE"
    runtime = controller._runtime_for(current)
    previous = runtime.events[runtime.active_key]
    clock.advance(.1)
    await observe(2, 3, "update")
    await controller.tick_once()
    assert controller.status()[0].state == "GRACE"
    assert runtime.events[runtime.active_key] is previous
    assert previous.resolved is not None and previous.observation_expired
    clock.advance(.1)
    await observe(3, .7, "update")
    assert controller.status()[0].state == "CANDIDATE"
    await controller.shutdown()
    store.close()


@pytest.mark.asyncio
@pytest.mark.parametrize("explicit_close", [False, True])
async def test_live_follow_reacquires_fresh_observation_but_not_a_closed_event(explicit_close):
    clock, camera, services, _, calls, cancelled, store, controller = environment(
        mode="live_panorama", qualified=True, blocked=True)
    store.replace_profile(panorama_profile(mode="live_panorama", follow_view_updates=True,
        candidate_confirm_seconds=.25, min_focus_seconds=0, close_grace_seconds=5,
        settle_timeout_seconds=10))

    async def observe(sequence, lifecycle):
        await controller.submit_intent(event(clock, lifecycle=lifecycle).model_copy(update={
            "capture_evidence": {"capture_instance": "decoder", "generation": 1,
                "sequence": sequence, "published_at": clock()}}))

    await observe(1, "open")
    clock.advance(.3)
    await controller.tick_once()
    await asyncio.sleep(0)
    assert controller.status()[0].state == "ACQUIRING"
    clock.advance(2.1)
    await controller.tick_once()
    assert controller.status()[0].state == "GRACE"
    if explicit_close:
        await observe(2, "close")
    clock.advance(.1)
    await observe(3, "update")
    if explicit_close:
        assert controller.status()[0].state == "GRACE"
        assert len(calls) == 1
    else:
        assert controller.status()[0].state == "CANDIDATE"
        clock.advance(.3)
        await controller.tick_once()
        await asyncio.sleep(0)
        assert controller.status()[0].state == "ACQUIRING"
        assert len(calls) == 2
    await controller.shutdown()
    store.close()


@pytest.mark.asyncio
async def test_live_follow_waits_for_a_fresh_update_after_inference_warmup():
    clock, camera, services, _, calls, cancelled, store, controller = environment(
        mode="live_panorama", qualified=True, blocked=True)
    store.replace_profile(panorama_profile(mode="live_panorama", follow_view_updates=True,
        candidate_confirm_seconds=.25, stale_timeout_seconds=5))
    await controller.submit_intent(event(clock).model_copy(update={"capture_evidence": {
        "capture_instance": "decoder", "generation": 1, "sequence": 1, "published_at": clock() - 3}}))
    assert controller.status()[0].state == "IDLE" and camera.acquires == 0
    clock.advance(.1)
    await controller.submit_intent(event(clock, lifecycle="update").model_copy(update={"capture_evidence": {
        "capture_instance": "decoder", "generation": 1, "sequence": 2, "published_at": clock()}}))
    assert controller.status()[0].state == "CANDIDATE"
    clock.advance(.3)
    await controller.tick_once()
    await asyncio.sleep(0)
    assert controller.status()[0].state == "ACQUIRING" and len(calls) == 1
    await controller.shutdown()
    store.close()


def environment(mode="shadow", qualified=False, failure=None, blocked=False):
    clock, camera = Clock(), LiveCamera()
    services = live_services(camera)
    state = {"revision": 1, "qualified": qualified}
    calls, cancelled = [], asyncio.Event()

    async def resolve(**kwargs):
        target = kwargs["target"]
        anchor = target.get("world_anchor") or target["world_envelope"]["center"]
        ray = [anchor["x"], anchor["z"], 1.]
        length = math.sqrt(sum(item * item for item in ray))
        return {"status": "ready", "camera_id": "front", "source_id": "wide", "composition_id": "yard",
                "element_id": "camera-element", "job_id": "panorama", "revision": state["revision"],
                "target": {"ray": [item / length for item in ray], "framing": target.get("framing"),
                           "group_framing": target.get("group_framing")},
                "attention_qualified": state["qualified"]}

    async def navigate(**kwargs):
        calls.append(kwargs)
        try:
            if blocked:
                await asyncio.Event().wait()
            camera.motion_epoch += 1
            result = {**kwargs, "returning": kwargs.get("returning", False), "stop_confirmed": True,
                "motion_epoch": camera.motion_epoch, "evidence": {"verified": True, "kind": "visual_aim_verified",
                "capture_evidence": {"capture_instance": "synthetic", "generation": 1, "sequence": camera.motion_epoch, "published_at": clock()},
                "measurement": {"center_error_pixels": 1.}, **state.get("arrival_evidence", {})}}
            if failure == "arrival":
                result["evidence"]["measurement"]["center_error_pixels"] = 13
            if failure == "return" and kwargs.get("returning"):
                result["evidence"]["measurement"]["center_error_pixels"] = 13
            if failure == "stop":
                result["stop_confirmed"] = False
            if failure == "epoch":
                result["motion_epoch"] += 1
            if failure == "binding":
                result["destination"] = {**result["destination"], "revision": 9}
            if failure == "lease":
                result["fence"] = 8
            if failure == "capture":
                result["evidence"]["capture_evidence"] = {"unverified": True}
            if failure == "stale_capture":
                result["evidence"]["capture_evidence"]["published_at"] -= 2
            return result
        except asyncio.CancelledError:
            cancelled.set()
            raise

    services.register("cameras.panorama.resolve_target", resolve)
    services.register("cameras.panorama.navigate_attention", navigate)
    async def resolve_capture(**request):
        return {"camera_id": "front", "source_id": "wide", "fps": 12.0}
    services.register("cameras.capture.resolve", resolve_capture)
    store = AttentionStore(None)
    store.create_profile(panorama_profile(mode=mode))
    controller = PtzAttentionController(store=store, services=services, clock=clock)
    return clock, camera, services, state, calls, cancelled, store, controller


@pytest.mark.asyncio
@pytest.mark.parametrize("stage", ["home", "acquiring", "focused"])
@pytest.mark.parametrize("mode", ["live_panorama", "shadow"])
async def test_pause_requires_return_after_new_excursion_even_after_previous_return(stage, mode):
    clock, camera, services, _, calls, cancelled, store, controller = environment(
        mode=mode, qualified=True)
    current = store.list_profiles()[0]
    await controller.submit_intent(event(clock))
    await asyncio.sleep(0)
    await controller.tick_once()
    assert await controller.return_home(current.id)
    await asyncio.sleep(0)
    await controller.tick_once()
    assert not store.is_recovery_required(current.ptz_device_id)

    if stage != "home":
        clock.advance(current.cooldown_seconds + 1)
        if stage == "acquiring":
            async def waiting_navigation(**request):
                calls.append(request)
                try:
                    await asyncio.Event().wait()
                except asyncio.CancelledError:
                    cancelled.set()
                    raise
            services.register("cameras.panorama.navigate_attention", waiting_navigation)
        await controller.submit_intent(event(clock, "second"))
        await asyncio.sleep(0)
        await controller.tick_once()

    movement_count = len(calls)
    await controller.pause(current.id)
    required = mode == "live_panorama" and stage != "home"
    assert store.is_recovery_required(current.ptz_device_id) is required
    assert not controller.status()[0].lease_id
    assert len(calls) == movement_count, "Pause stops; it must not start an unsolicited return"
    if mode == "live_panorama" and stage == "acquiring":
        assert cancelled.is_set()
    await controller.shutdown()
    restarted = PtzAttentionController(store=store, services=services, clock=clock)
    if required:
        with pytest.raises(RuntimeError, match="return_home_required"):
            await restarted.resume(current.id)
    else:
        assert (await restarted.resume(current.id)).mode == mode
    await restarted.shutdown()
    store.close()


@pytest.mark.asyncio
@pytest.mark.parametrize("finish", ["pause", "shutdown", "fault", "takeover", "expiry", "return"])
async def test_session_capture_survives_navigation_and_is_released_at_session_end(finish):
    clock, camera, services, _, calls, _, store, controller = environment(mode="live_panorama", qualified=True)
    opened, released = [], []

    async def open_capture(**request):
        opened.append(request)
        return {"lease_id": "capture"}

    async def release_capture(**request):
        released.append(request)
        if finish != "takeover":
            assert camera.lease is None, "Release capture after stopping/releasing control"
        return {"ok": True}

    services.register("cameras.capture.open", open_capture)
    services.register("cameras.capture.release_owner", release_capture)
    current = store.list_profiles()[0]
    runtime = controller._runtime_for(current)
    await controller.submit_intent(event(clock))
    await asyncio.sleep(0)
    await controller.tick_once()
    assert runtime.state == "FOCUSED"
    await controller.submit_intent(event(clock, "higher", "high", x=-.5))
    await asyncio.sleep(0)
    await controller.tick_once()
    assert len(calls) == 2 and len(opened) == 1 and not released
    assert opened[0] == {"owner_id": runtime.capture_owner_id, "camera_id": "front", "source_id": "wide", "fps": 12.0}
    owner = runtime.capture_owner_id
    if finish == "pause":
        await controller.pause(current.id)
    elif finish == "fault":
        await controller._fault(current, runtime, "test failure")
    elif finish == "takeover":
        camera.lease = {"ptz_device_id": "front", "lease_id": "manual", "fence": 8}
        runtime.next_renew_at = clock()
        await controller.tick_once()
        assert runtime.state == "MANUAL_OVERRIDE"
        assert not camera.commands, "Do not Stop the new owner's camera"
    elif finish == "expiry":
        store.replace_profile(current.model_copy(update={"campaign_ends_at": clock() + 1}))
        clock.advance(2)
        await controller.tick_once()
    elif finish == "return":
        assert await controller.return_home(current.id)
        await asyncio.sleep(0)
        await controller.tick_once()
    else:
        await controller.shutdown()
    assert released == [{"owner_id": owner}]
    assert not runtime.capture_owner_id and runtime.capture_open_task is None
    await controller.shutdown()
    assert len(released) == 1
    store.close()


@pytest.mark.asyncio
@pytest.mark.parametrize("opening", ["failure", "blocked", "resolution_failure", "resolution_blocked", "wrong_source"])
async def test_session_capture_open_failure_or_cancellation_does_not_delay_stop(opening):
    clock, camera, services, _, _, _, store, controller = environment(mode="live_panorama", qualified=True)
    released = []
    stop_before_cancellation = []

    async def open_capture(**request):
        if opening == "failure":
            raise RuntimeError("video unavailable")
        try:
            await asyncio.Event().wait()
        finally:
            stop_before_cancellation.append(bool(camera.commands and camera.commands[-1]["command"]["kind"] == "stop"))

    async def release_capture(**request):
        released.append(request)
        return {"ok": True}

    if opening.startswith("resolution_") or opening == "wrong_source":
        async def resolve_capture(**request):
            if opening == "wrong_source":
                return {"camera_id": "other", "source_id": "wide", "fps": 25}
            if opening == "resolution_failure":
                raise RuntimeError("source unavailable")
            try:
                await asyncio.Event().wait()
            finally:
                stop_before_cancellation.append(bool(camera.commands and camera.commands[-1]["command"]["kind"] == "stop"))
        services.register("cameras.capture.resolve", resolve_capture)

    services.register("cameras.capture.open", open_capture)
    services.register("cameras.capture.release_owner", release_capture)
    await controller.submit_intent(event(clock))
    await asyncio.sleep(0)
    await controller.pause(store.list_profiles()[0].id)
    assert len(released) == 1
    assert stop_before_cancellation == ([True] if opening in {"blocked", "resolution_blocked"} else [])
    await controller.shutdown()
    store.close()


@pytest.mark.asyncio
async def test_shadow_does_not_open_session_capture():
    clock, _, services, _, _, _, store, controller = environment()

    async def unexpected(**request):
        pytest.fail("shadow must not open or release capture")

    services.register("cameras.capture.open", unexpected)
    services.register("cameras.capture.release_owner", unexpected)
    await controller.submit_intent(event(clock))
    await asyncio.sleep(0)
    await controller.shutdown()
    store.close()


@pytest.mark.asyncio
async def test_session_capture_cleanup_failure_retains_owner_for_retry_on_profile_change():
    clock, camera, services, _, _, _, store, controller = environment(mode="live_panorama", qualified=True)
    releases = []

    async def open_capture(**request):
        return {"lease_id": "capture"}

    async def release_capture(**request):
        releases.append(request)
        return {"ok": len(releases) > 1}

    services.register("cameras.capture.open", open_capture)
    services.register("cameras.capture.release_owner", release_capture)
    current = store.list_profiles()[0]
    runtime = controller._runtime_for(current)
    await controller.submit_intent(event(clock))
    await asyncio.sleep(0)
    with pytest.raises(RuntimeError, match="pause_cleanup_failed"):
        await controller.pause(current.id)
    assert runtime.capture_owner_id and not runtime.lease_id and camera.lease is None
    await controller.synchronize_profile(current, None)
    assert len(releases) == 2 and releases[0] == releases[1]
    assert not runtime.capture_owner_id
    await controller.shutdown()
    store.close()


@pytest.mark.asyncio
async def test_shadow_arbitrates_and_returns_world_target_without_presets_or_camera_io():
    clock, camera, _, state, calls, _, store, controller = environment()
    await controller.submit_intent(event(clock))
    assert controller.status()[0].active_target["revision"] == 1
    await controller.submit_intent(event(clock, "high", "high", x=-.5))
    assert controller.status()[0].active_event_key.endswith(":high")
    assert controller.status()[0].movements_last_minute == 2
    clock.advance(5)
    await controller.tick_once()
    assert controller.status()[0].state == "IDLE"
    assert not calls and not camera.commands and not camera.snapshot_calls and not camera.resolve_calls
    assert not camera.acquires
    returned = next(item for item in store.list_decisions()[0] if item.action == "shadow_return_home")
    assert returned.details["target"]["ray"] == [0, 0, 1] and "view_id" not in returned.details
    await controller.shutdown()
    store.close()


@pytest.mark.asyncio
async def test_invalid_region_bbox_and_reference_revision_fail_closed():
    clock, camera, _, state, calls, _, store, controller = environment()
    await controller.submit_intent(event(clock, x=3))
    assert controller.status()[0].state == "IDLE"
    await controller.submit_intent(intent("bbox", "low", "open", clock))
    assert controller.status()[0].state == "IDLE"
    await controller.submit_intent(event(clock))
    state["revision"] = 2
    await controller.tick_once()
    assert controller.status()[0].fault == "panorama_reference_changed"
    assert not calls and not camera.commands and not camera.acquires
    await controller.shutdown()
    store.close()


@pytest.mark.asyncio
async def test_unqualified_physical_attention_does_not_acquire_control_and_shadow_validation_is_read_only():
    clock, camera, services, _, calls, _, store, controller = environment(mode="live_panorama")
    await controller.submit_intent(event(clock))
    assert not camera.acquires and not camera.commands and not calls
    response = await _validate_profile(controller, panorama_profile())
    assert response["ok"] and response["resolved_targets"]["home"]["revision"] == 1
    assert response["resolved_views"] == {}
    assert all(call.get("refresh_physical") is False for call in camera.snapshot_calls)
    assert any(issue["code"] == "attention_physical_qualification_required" for issue in response["issues"])
    physical = await _validate_profile(controller, panorama_profile(mode="live_panorama"))
    assert not physical["ok"]
    assert not camera.resolve_calls and not camera.commands
    await controller.shutdown()
    store.close()


@pytest.mark.asyncio
async def test_relational_envelope_can_enter_region_after_rejected_open():
    clock, camera, _, _, calls, _, store, controller = environment()
    outside = event(clock).model_copy(update={"target": AttentionTarget(world_envelope={
        "center": {"x": 1.8, "z": 0}, "radius_meters": .5, "member_count": 2,
    })})
    await controller.submit_intent(outside)
    rejected = store.list_decisions()[0][0]
    assert rejected.reason == "target_outside_attention_region"
    assert rejected.details["requested_target"]["world_envelope"]["radius_meters"] == .5
    assert controller.status()[0].active_target is None
    clock.advance(1)
    await controller.submit_intent(outside.model_copy(update={"lifecycle": "update",
        "event_at": clock(), "received_at": clock()}))
    assert len(store.list_decisions()[0]) == 1  # Repeated rejection does not flood the log.
    clock.advance(1)
    inside = outside.model_copy(update={"lifecycle": "update", "event_at": clock(), "received_at": clock(),
        "target": AttentionTarget(world_envelope={
            "center": {"x": .5, "z": 0}, "radius_meters": .5, "member_count": 2,
        })})
    await controller.submit_intent(inside)
    assert controller.status()[0].state == "FOCUSED"
    focus = store.list_decisions()[0][0]
    assert focus.action == "shadow_focus"
    assert focus.details["requested_target"]["world_envelope"]["member_count"] == 2
    assert "command_to_arrival_ms" not in focus.details
    await controller.submit_intent(inside.model_copy(update={"lifecycle": "close"}))
    assert not any(item.reason == "unknown_close" for item in store.list_decisions()[0])
    assert not calls and not camera.commands and not camera.acquires
    await controller.shutdown()
    store.close()


@pytest.mark.asyncio
@pytest.mark.parametrize("state", ["IDLE", "ACQUIRING", "RETURNING"])
async def test_unrelated_target_outside_region_does_not_fault_or_interrupt_navigation(state):
    clock, camera, services, _, calls, cancelled, store, controller = environment(
        mode="live_panorama", qualified=True, blocked=True)
    if state == "ACQUIRING":
        await controller.submit_intent(event(clock))
    elif state == "RETURNING":
        assert await controller.return_home("front_attention")
    await asyncio.sleep(0)
    await controller.submit_intent(event(clock, name="outside", kind="high", x=3))
    assert controller.status()[0].state == state
    assert not controller.status()[0].fault and not cancelled.is_set()
    rejected = next(item for item in store.list_decisions()[0] if item.reason == "target_outside_attention_region")
    assert rejected.action == "intent_rejected"
    if state == "IDLE":
        await controller.submit_intent(event(clock, name="outside", kind="high", lifecycle="update", x=.2))
        assert controller.status()[0].state == "ACQUIRING"
    await controller.shutdown()
    store.close()


@pytest.mark.asyncio
@pytest.mark.parametrize("reason,expected", [
    ("outside_validated_region", "outside_validated_region"),
    ("rtsp://user:secret@camera", "panorama_target_unavailable"),
])
async def test_resolver_rejection_preserves_safe_code_and_requested_target(reason, expected):
    clock, camera, services, _, calls, _, store, controller = environment()

    async def unavailable(**kwargs):
        return {"status": "unavailable", "reason": reason}

    services.register("cameras.panorama.resolve_target", unavailable)
    await controller.submit_intent(event(clock))
    rejected = store.list_decisions()[0][0]
    assert rejected.reason == expected
    assert rejected.details["requested_target"] == {"world_anchor": {"x": .5, "z": 0.0}}
    assert "secret" not in str(rejected.public_payload())
    assert not calls and not camera.commands
    await controller.shutdown()
    store.close()


@pytest.mark.asyncio
@pytest.mark.parametrize('projection_key', ['framing_projection', 'group_framing_projection'])
@pytest.mark.parametrize('fit_status', ['inside_frame', 'offset_within_current_extent', 'extent_exceeds_frame', None])
async def test_arrival_latency_is_only_recorded_after_verified_physical_arrival(projection_key, fit_status):
    clock, _, _, state, _, _, store, controller = environment(mode="live_panorama", qualified=True)
    state["arrival_evidence"] = {"image_url": "/api/cameras/example-arrival.jpg",
        projection_key: {"status": "projected" if fit_status == 'inside_frame' else (
            'member_outside_or_unqualified' if projection_key == 'group_framing_projection' else 'projected_outside'),
            "sampled_corners_inside": fit_status == 'inside_frame',
            "subject_visibility_verified": False, "fit": {"status": fit_status}}}
    await controller.submit_intent(event(clock))
    assert controller.status()[0].state == "ACQUIRING"
    assert all("command_to_arrival_ms" not in item.details for item in store.list_decisions()[0])
    clock.advance(.4)
    await asyncio.sleep(0)
    await controller.tick_once()
    acquired = next(item for item in store.list_decisions()[0] if item.action == "focus_acquired")
    assert acquired.details["command_to_arrival_ms"] == pytest.approx(400)
    assert acquired.details["event_to_decision_ms"] == pytest.approx(400)
    assert acquired.details["arrival_source_id"] == "wide"
    assert acquired.details["arrival_evidence"] == "visual"
    assert acquired.public_payload()['details'][projection_key] == state["arrival_evidence"][projection_key]
    assert controller.status()[0].state == 'FOCUSED', 'Point arrival is independent from subject framing'
    assert acquired.details["arrival_image_url"] == "/api/cameras/example-arrival.jpg"
    await controller.shutdown()
    store.close()


@pytest.mark.asyncio
@pytest.mark.parametrize("following", [False, True])
async def test_candidate_latency_survives_updates_and_separates_confirmation_from_command(following):
    clock, _, _, _, _, _, store, controller = environment(mode="live_panorama", qualified=True)
    store.replace_profile(panorama_profile(mode="live_panorama", candidate_confirm_seconds=1,
                                          follow_view_updates=following))

    async def observe(sequence):
        await controller.submit_intent(event(clock, lifecycle="open" if sequence == 1 else "update")
            .model_copy(update={"capture_evidence": {
                "capture_instance": "decoder", "generation": 1,
                "sequence": sequence, "published_at": clock(),
            }}))

    await observe(1)
    clock.advance(.6)
    await observe(2)
    clock.advance(.4)
    await controller.tick_once()
    submitted = next(item for item in store.list_decisions()[0] if item.action == "move_submitted")
    clock.advance(.4)
    await observe(3)
    clock.advance(.2)
    await asyncio.sleep(0)
    await controller.tick_once()
    acquired = next(item for item in store.list_decisions()[0] if item.action == "focus_acquired")
    assert acquired.details["candidate_to_arrival_ms"] == pytest.approx(1600)
    assert acquired.details["command_to_arrival_ms"] == pytest.approx(600)
    assert acquired.details["event_to_decision_ms"] == pytest.approx(200)
    assert submitted.details["candidate_elapsed_ms"] == pytest.approx(1000)
    assert acquired.details["candidate_confirm_seconds"] == 1
    assert acquired.details["command_id"] == submitted.details["command_id"]
    assert acquired.details["timing_clock"] == "controller_monotonic"
    await controller.shutdown()
    store.close()


@pytest.mark.asyncio
@pytest.mark.parametrize("wall_clock_change", [-3600, 3600])
async def test_candidate_elapsed_uses_monotonic_clock_and_shadow_does_not_claim_arrival(wall_clock_change):
    clock, _, _, _, _, _, store, controller = environment()
    store.replace_profile(panorama_profile(candidate_confirm_seconds=1))
    await controller.submit_intent(event(clock))
    controller._clock = lambda: clock() + wall_clock_change
    clock.advance(1)
    await controller.tick_once()
    focused = next(item for item in store.list_decisions()[0] if item.action == "shadow_focus")
    assert focused.details["candidate_elapsed_ms"] == pytest.approx(1000)
    assert "candidate_to_arrival_ms" not in focused.details
    assert "command_to_arrival_ms" not in focused.details
    await controller.shutdown()
    store.close()


@pytest.mark.asyncio
async def test_failed_acquisition_keeps_candidate_and_command_timing_without_claiming_arrival():
    clock, _, _, _, _, _, store, controller = environment(mode="live_panorama", qualified=True, blocked=True)
    await controller.submit_intent(event(clock))
    submitted = next(item for item in store.list_decisions()[0] if item.action == "move_submitted")
    clock.advance(.4)
    await controller.submit_intent(event(clock, lifecycle="update"))
    clock.advance(1.7)
    await controller.tick_once()
    fault = next(item for item in store.list_decisions()[0] if item.action == "fault")
    assert fault.event_key == submitted.event_key
    assert fault.details["command_id"] == submitted.details["command_id"]
    assert fault.details["candidate_elapsed_ms"] == pytest.approx(2100)
    assert fault.details["command_elapsed_ms"] == pytest.approx(2100)
    assert "candidate_to_arrival_ms" not in fault.details
    assert "command_to_arrival_ms" not in fault.details
    await controller.shutdown()
    store.close()


@pytest.mark.asyncio
@pytest.mark.parametrize("finish", ["arrival_then_pause", "arrival_then_return", "fault", "shutdown", "preempt", "shadow"])
async def test_session_summary_keeps_acquisition_evidence_and_interrupted_attempts(finish):
    mode = "shadow" if finish == "shadow" else "live_panorama"
    arrival_expected = finish in {"arrival_then_pause", "arrival_then_return"}
    clock, _, _, _, _, _, store, controller = environment(mode=mode, qualified=True, blocked=not arrival_expected)
    store.replace_profile(panorama_profile(mode=mode, follow_view_updates=finish == "preempt",
                                          candidate_confirm_seconds=.1 if finish == "preempt" else 0))

    def observed(**kwargs):
        return event(clock, **kwargs).model_copy(update={"capture_evidence": {
            "capture_instance": "decoder", "generation": 1, "sequence": 1, "published_at": clock(),
        }})

    await controller.submit_intent(observed())
    if finish == "preempt":
        clock.advance(.11)
        await controller.tick_once()
    row = store._conn.execute("SELECT * FROM attention_session").fetchone()
    session_id = row["id"]
    initial = json.loads(row["details_json"])
    assert initial["source_id"] == "wide"
    assert initial["mode"] == mode
    assert initial["arrival_verified"] is False
    assert initial["panorama"]["revision"] == 1
    if arrival_expected:
        clock.advance(.4)
        await asyncio.sleep(0)
        await controller.tick_once()
        clock.advance(.2)
        if finish == "arrival_then_return":
            assert await controller.return_home("front_attention")
            clock.advance(.3)
            await asyncio.sleep(0)
            await controller.tick_once()
            outcome, elapsed = "returned_home", 900
        else:
            await controller.pause("front_attention")
            outcome, elapsed = "paused", 600
    elif finish == "fault":
        clock.advance(2.1)
        await controller.tick_once()
        outcome, elapsed = "fault", 2100
    elif finish == "preempt":
        clock.advance(.2)
        await controller.submit_intent(observed(name="two", kind="high", x=-.5))
        clock.advance(.11)
        await controller.tick_once()
        await complete_retarget(controller)
        outcome, elapsed = "preempted", 310
    else:
        clock.advance(.3)
        await controller.shutdown()
        outcome, elapsed = "shutdown", 300
    row = store._conn.execute("SELECT * FROM attention_session WHERE id = ?", (session_id,)).fetchone()
    details = json.loads(row["details_json"])
    assert row["outcome"] == outcome
    assert details["source_id"] == "wide" and details["clock_scope"] == initial["clock_scope"]
    assert details["session_elapsed_ms"] == pytest.approx(elapsed)
    assert details["arrival_verified"] is arrival_expected
    assert details["return_verified"] is (finish == "arrival_then_return")
    if arrival_expected:
        assert details["command_to_arrival_ms"] == pytest.approx(400)
        assert details["candidate_to_arrival_ms"] == pytest.approx(400)
        arrival = next(item for item in store.list_decisions()[0] if item.action == "focus_acquired")
        assert details["arrival_decision_id"] == arrival.id
        assert arrival.details["session_id"] == session_id
        assert arrival.details["clock_scope"] == details["clock_scope"]
    else:
        assert "command_to_arrival_ms" not in details
    assert details["recovery_on_restart"] is (finish != "shadow")
    await controller.shutdown()
    store.close()


@pytest.mark.asyncio
async def test_fault_telemetry_failure_cannot_skip_runtime_cleanup(monkeypatch):
    clock, _, _, _, _, _, store, controller = environment(mode="live_panorama", qualified=True, blocked=True)
    await controller.submit_intent(event(clock))
    current = store.list_profiles()[0]
    runtime = controller._runtime_for(current)

    def fail(**kwargs):
        raise OSError("decision storage unavailable")

    with monkeypatch.context() as patch:
        patch.setattr(store, "record_decision", fail)
        with pytest.raises(OSError, match="decision storage unavailable"):
            await controller._fault(current, runtime, "test_fault")
    assert runtime.state == "FAULT"
    assert runtime.recovery_required
    assert not runtime.events and not runtime.active_key and not runtime.candidate_key
    assert not runtime.lease_id and not runtime.command_id
    assert runtime.navigation_task is None
    await controller.shutdown()
    store.close()


@pytest.mark.asyncio
async def test_return_fault_times_its_own_command_not_the_previous_acquisition():
    clock, _, _, _, _, _, store, controller = environment(mode="live_panorama", qualified=True, failure="return")
    await controller.submit_intent(event(clock))
    await asyncio.sleep(0)
    await controller.tick_once()
    clock.advance(.5)
    assert await controller.return_home("front_attention")
    submitted = next(item for item in store.list_decisions()[0] if item.action == "return_home_submitted")
    clock.advance(.4)
    await asyncio.sleep(0)
    await controller.tick_once()
    fault = next(item for item in store.list_decisions()[0] if item.action == "fault")
    assert fault.details["command_id"] == submitted.details["command_id"]
    assert fault.details["command_event_key"] == "__return_home__"
    assert fault.details["command_elapsed_ms"] == pytest.approx(400)
    assert "candidate_elapsed_ms" not in fault.details
    await controller.shutdown()
    store.close()


@pytest.mark.asyncio
async def test_same_target_coalescence_does_not_attribute_previous_command_to_new_event():
    clock, _, _, _, _, _, store, controller = environment(mode="live_panorama", qualified=True)
    await controller.submit_intent(event(clock))
    await asyncio.sleep(0)
    await controller.tick_once()
    clock.advance(.2)
    await controller.submit_intent(event(clock, name="two", kind="high"))
    coalesced = next(item for item in store.list_decisions()[0] if item.action == "focus_coalesced")
    assert coalesced.event_key.endswith(":two")
    assert "command_id" not in coalesced.details
    assert "command_elapsed_ms" not in coalesced.details
    assert "candidate_to_arrival_ms" not in coalesced.details
    await controller.shutdown()
    store.close()


@pytest.mark.asyncio
async def test_continuously_changing_world_ray_does_not_restart_shadow_confirmation():
    clock, camera, _, _, calls, _, store, controller = environment()
    store.replace_profile(panorama_profile(follow_view_updates=True, candidate_confirm_seconds=1))

    async def observe(sequence, x):
        await controller.submit_intent(event(clock, lifecycle="open" if sequence == 1 else "update", x=x)
            .model_copy(update={"capture_evidence": {
                "capture_instance": "decoder", "generation": 1,
                "sequence": sequence, "published_at": clock(),
            }}))

    await observe(1, .1)
    for sequence in range(2, 7):
        clock.advance(.5)
        await observe(sequence, sequence / 10)
    status = controller.status()[0]
    assert status.state == "FOCUSED"
    assert status.active_target["ray"][0] == pytest.approx(.6 / math.sqrt(1 + .6**2))
    assert sum(item.action == "shadow_focus" for item in store.list_decisions()[0]) == 2
    assert not calls and not camera.commands and not camera.acquires
    await controller.shutdown()
    store.close()


@pytest.mark.asyncio
@pytest.mark.parametrize("return_error", [1., 8.389169247990404, 12.])
async def test_qualified_synthetic_dispatch_arrival_and_shared_precision_return(return_error):
    clock, camera, _, state, calls, _, store, controller = environment(mode="live_panorama", qualified=True)
    await controller.submit_intent(event(clock))
    assert controller.status()[0].state == "ACQUIRING"
    await asyncio.sleep(0)
    await controller.tick_once()
    assert controller.status()[0].state == "FOCUSED"
    state["arrival_evidence"] = {"measurement": {"center_error_pixels": return_error}}
    await controller.submit_intent(event(clock, lifecycle="close"))
    await asyncio.sleep(0)
    await controller.tick_once()
    assert controller.status()[0].state == "IDLE"
    assert len(calls) == 2 and calls[1]["returning"] is True
    assert calls[0]["lease_id"] == calls[1]["lease_id"]
    assert camera.acquires == 1 and camera.releases == 1
    assert all(call["command"]["kind"] != "goto_preset" for call in camera.commands)
    await controller.shutdown()
    store.close()


@pytest.mark.asyncio
@pytest.mark.parametrize("stale", [False, True])
async def test_navigation_completion_wakes_controller_without_waiting_for_periodic_tick(stale):
    clock, _, _, _, _, _, store, controller = environment(
        mode="live_panorama", qualified=True, failure="stale_capture" if stale else None)
    controller._tick_interval_seconds = 60
    runner = asyncio.create_task(controller._run())

    async def wait_for_decision(action):
        async def observe():
            while not any(item.action == action for item in store.list_decisions()[0]):
                await asyncio.sleep(0)
        await asyncio.wait_for(observe(), 1)

    try:
        await asyncio.sleep(0)
        await controller.submit_intent(event(clock))
        await wait_for_decision("arrival_rejected" if stale else "focus_acquired")
        if stale:
            assert controller.status()[0].state == "FAULT"
        else:
            await controller.submit_intent(event(clock, lifecycle="close"))
            await wait_for_decision("returned_home")
    finally:
        runner.cancel()
        await asyncio.gather(runner, return_exceptions=True)
        await controller.shutdown()
        store.close()


@pytest.mark.asyncio
@pytest.mark.parametrize("failure", ["arrival", "stop", "epoch", "binding", "lease", "return", "capture", "stale_capture"])
async def test_physical_prediction_or_receipt_never_confirms_arrival(failure):
    clock, camera, _, _, calls, _, store, controller = environment(mode="live_panorama", qualified=True, failure=failure)
    await controller.submit_intent(event(clock))
    await asyncio.sleep(0)
    await controller.tick_once()
    if failure == "return":
        assert controller.status()[0].state == "FOCUSED"
        await controller.submit_intent(event(clock, lifecycle="close"))
        await asyncio.sleep(0)
        await controller.tick_once()
    assert controller.status()[0].state == "FAULT"
    assert controller.status()[0].fault == "panorama_arrival_unconfirmed"
    assert not any(item.action == "returned_home" for item in store.list_decisions()[0])
    await controller.shutdown()
    store.close()


@pytest.mark.asyncio
async def test_pause_cancels_pending_navigation_before_fenced_release():
    clock, camera, _, _, calls, cancelled, store, controller = environment(mode="live_panorama", qualified=True, blocked=True)
    await controller.submit_intent(event(clock))
    await asyncio.sleep(0)
    await controller.pause("front_attention")
    assert cancelled.is_set() and camera.releases == 1
    assert controller.status()[0].state == "FAULT"
    assert store.is_recovery_required("front")
    assert not any(call.get("returning") for call in calls)
    await controller.shutdown()
    store.close()


def test_panorama_configuration_requires_explicit_region_and_never_infers_old_view_destinations():
    with pytest.raises(ValidationError):
        panorama_profile(mode="live_preset")
    with pytest.raises(ValidationError):
        panorama_profile().model_validate({**panorama_profile().model_dump(), "home_view_id": "old"})
    region = panorama_profile().attention_region
    assert target_in_region(AttentionTarget(world_anchor={"x": 0, "z": 0}).world_anchor, region, 1)
    assert not target_in_region(AttentionTarget(world_anchor={"x": 1.5, "z": 0}).world_anchor, region, 1)


@pytest.mark.parametrize("points", [
    [(0, 0), (2, 2), (0, 2), (2, 0)],
    [(0, 0), (2, 0), (2, 2), (0, 0)],
    [(0, 0), (1, 0), (2, 0)],
    [(0, 0), (3, 0), (3, 3), (1, 0), (0, 3)],
])
def test_attention_region_rejects_crossings_duplicates_and_degenerate_edges(points):
    value = panorama_profile().model_dump()
    value["attention_region"] = [{"x": x, "z": z} for x, z in points]
    with pytest.raises(ValidationError, match="simple nondegenerate polygon"):
        panorama_profile().model_validate(value)


@pytest.mark.asyncio
async def test_validation_rejects_revision_change_between_home_and_region():
    clock, camera, services, state, calls, _, store, controller = environment()
    original = services._services["cameras.panorama.resolve_target"]
    async def changed(**kwargs):
        result = await original(**kwargs)
        state["revision"] += 1
        return result
    services.register("cameras.panorama.resolve_target", changed)
    result = await _validate_profile(controller, panorama_profile())
    assert not result["ok"] and any(issue["code"] == "panorama_target_unresolved" for issue in result["issues"])
    assert not calls and not camera.commands
    await controller.shutdown()
    store.close()


@pytest.mark.asyncio
async def test_explicit_return_drains_pending_approach_before_starting_home():
    clock, camera, _, _, calls, cancelled, store, controller = environment(mode="live_panorama", qualified=True, blocked=True)
    await controller.submit_intent(event(clock))
    await asyncio.sleep(0)
    assert await controller.return_home("front_attention")
    await asyncio.sleep(0)
    assert cancelled.is_set() and calls[-1]["returning"] is True
    assert camera.acquires == 1
    await controller.shutdown()
    store.close()


@pytest.mark.asyncio
async def test_panorama_pipeline_follow_uses_current_capture_and_manual_takeover_cancels_preview(monkeypatch):
    from types import SimpleNamespace
    from toposync.runtime.pipelines.execution import PipelineRuntimeDependencies
    from toposync.runtime.pipelines.runtime import Lifecycle, Packet
    from toposync_ext_ptz_attention.pipelines import PtzAttentionRequestRuntime
    from test_follow_views import sample
    clock, camera, _, _, calls, _, store, controller = environment()
    store.replace_profile(panorama_profile(follow_view_updates=True, candidate_confirm_seconds=1, min_focus_seconds=2))
    monkeypatch.setattr("toposync_ext_ptz_attention.pipelines.time.time", clock)
    runtime = PtzAttentionRequestRuntime({"profile_id": "front_attention", "event_type": "low"}, PipelineRuntimeDependencies(), controller)
    context = SimpleNamespace(pipeline_name="pipeline", node_id="attention")
    for sequence, lifecycle, x, delay in ((1, "open", -.5, 0), (2, "update", -.5, 1), (3, "update", .5, 1), (4, "update", .5, 1)):
        clock.advance(delay)
        observation = sample(clock, lifecycle, sequence=sequence, x=x)
        packet = Packet.create(stream_id="tracked", lifecycle=Lifecycle(lifecycle), payload={"event_id": "tracked", "world_anchor": {"x": x, "z": 0}, "capture_evidence": observation.capture_evidence})
        await runtime.process_packet(packet, context)
    assert controller.status()[0].active_target["ray"][0] > 0
    assert not controller.status()[0].active_view_id
    camera.lease = {"lease_id": "manual", "fence": 9}
    clock.advance(1)
    await controller.tick_once()
    assert controller.status()[0].state == "MANUAL_OVERRIDE"
    assert not calls and not camera.commands and not camera.acquires
    await controller.shutdown()
    store.close()


@pytest.mark.asyncio
async def test_manual_takeover_drains_pending_physical_navigation_without_return_or_foreign_release():
    clock, camera, _, _, calls, cancelled, store, controller = environment(mode="live_panorama", qualified=True, blocked=True)
    await controller.submit_intent(event(clock))
    await asyncio.sleep(0)
    camera.lease = {"lease_id": "manual", "fence": 9}
    await controller.tick_once()
    assert cancelled.is_set() and controller.status()[0].state == "MANUAL_OVERRIDE"
    assert camera.releases == 0 and not camera.commands
    assert not any(call.get("returning") for call in calls)
    await controller.shutdown()
    store.close()


@pytest.mark.asyncio
async def test_same_panorama_destination_coalesces_without_extra_movement():
    clock, camera, _, _, calls, _, store, controller = environment()
    await controller.submit_intent(event(clock))
    await controller.submit_intent(event(clock, "second", "high"))
    assert controller.status()[0].movements_last_minute == 1
    assert controller.status()[0].active_event_key.endswith(":second")
    assert any(item.reason == "same_target" for item in store.list_decisions()[0])
    assert not calls and not camera.commands
    await controller.shutdown()
    store.close()


@pytest.mark.asyncio
@pytest.mark.parametrize("case", ["valid", "expired", "wrong_command", "wrong_lease", "wrong_reference", "missing_geometry", "arrival_claim", "visibility_claim", "outside", "malformed"])
async def test_in_motion_progress_is_separate_from_stopped_arrival(case):
    from copy import deepcopy
    clock, camera, services, _, calls, cancelled, store, controller = environment(
        mode="live_panorama", qualified=True, blocked=True)
    current = panorama_profile(mode="live_panorama", follow_view_updates=True, candidate_confirm_seconds=.25)
    store.replace_profile(current)
    await controller.submit_intent(event(clock).model_copy(update={"capture_evidence": {
        "capture_instance": "decoder", "generation": 1, "sequence": 1, "published_at": clock()}}))
    clock.advance(.3)
    await controller.tick_once()
    await asyncio.sleep(0)
    runtime = controller._runtime_for(current)
    deadline = runtime.settle_deadline
    capture = {"capture_instance": "decoder", "generation": 1, "sequence": 10, "published_at": clock()}
    value = {key: deepcopy(calls[0][key]) for key in ("destination", "command_id", "lease_id", "fence")}
    value["evidence"] = {"kind": "visual_following_progress", "arrival_verified": False,
        "stop_confirmed": False, "subject_visibility_verified": False,
        "capture_evidence": capture, "frame_geometry": {"capture_evidence": deepcopy(capture)},
        "measurement": {"center_error_pixels": 2.}}
    if case == "expired": capture["published_at"] -= 2
    if case == "wrong_command": value["command_id"] = "previous"
    if case == "wrong_lease": value["fence"] = 999
    if case == "wrong_reference": value["destination"]["revision"] = 999
    if case == "missing_geometry": value["evidence"].pop("frame_geometry")
    if case == "arrival_claim": value["evidence"]["arrival_verified"] = True
    if case == "visibility_claim": value["evidence"]["subject_visibility_verified"] = True
    if case == "outside": value["evidence"]["measurement"]["center_error_pixels"] = 20.
    if case == "malformed": value["evidence"] = None
    calls[0]["progress_observer"](value)
    await controller.tick_once()
    status = controller.status()[0]
    assert status.state == ("FOLLOWING" if case == "valid" else "ACQUIRING")
    assert runtime.settle_deadline == deadline and not runtime.navigation_task.done()
    assert runtime.events[runtime.active_key].arrival_geometry is None
    assert not any(decision.action == "focus_acquired" for decision in store.list_decisions()[0])
    if case in {"valid", "outside"}:
        assert status.following_framing["arrival_verified"] is False
        assert status.following_framing["subject_visibility_verified"] is False
    else:
        assert status.following_framing is None
    if case == "valid":
        older = deepcopy(value)
        older["evidence"]["capture_evidence"]["sequence"] -= 1
        older["evidence"]["frame_geometry"]["capture_evidence"] = deepcopy(older["evidence"]["capture_evidence"])
        calls[0]["progress_observer"](older)
        assert runtime.navigation_progress["evidence"]["capture_evidence"]["sequence"] == 10
        clock.advance(1.1)
        await controller.tick_once()
        assert controller.status()[0].following_framing is None
        assert controller.status()[0].state == "ACQUIRING"
    await controller.shutdown()
    store.close()


@pytest.mark.asyncio
@pytest.mark.parametrize("rejection", ["region", "sequence", "epoch", "expired"])
async def test_following_rejection_never_restores_the_initial_target(rejection):
    clock, camera, _, _, calls, _, store, controller = environment(
        mode="live_panorama", qualified=True, blocked=True)
    store.replace_profile(panorama_profile(mode="live_panorama", follow_view_updates=True,
        candidate_confirm_seconds=.25, settle_timeout_seconds=10))

    async def observe(sequence, x, lifecycle="update", **capture_changes):
        capture = {"capture_instance": "decoder", "generation": 1,
            "sequence": sequence, "published_at": clock(), **capture_changes}
        await controller.submit_intent(event(clock, lifecycle=lifecycle, x=x)
            .model_copy(update={"capture_evidence": capture}))

    try:
        await observe(1, .1, "open")
        clock.advance(.3)
        await controller.tick_once()
        await asyncio.sleep(0)
        clock.advance(.1)
        await observe(2, .7)
        provider = calls[0]["target_provider"]
        assert provider()["ray"][0] == pytest.approx(.7 / math.sqrt(1.49))
        clock.advance(.1)
        if rejection == "region":
            await observe(3, 3.)
        elif rejection == "sequence":
            await observe(2, .8)
        elif rejection == "epoch":
            await observe(3, .8, capture_instance="other")
        else:
            await observe(3, .8, published_at=clock() - 3)
        # A rejected sample cannot resurrect the initial ray with an older frame.
        with pytest.raises(RuntimeError, match="following_target_unqualified"):
            provider()
        assert len(calls) == 1 and camera.acquires == 1
        clock.advance(.1)
        await observe(4, .9)
        assert provider()["ray"][0] == pytest.approx(.9 / math.sqrt(1.81))
        assert len(calls) == 1 and camera.acquires == 1
    finally:
        await controller.shutdown()
        store.close()


@pytest.mark.asyncio
@pytest.mark.parametrize("case", ["success", "missing_proof", "return_failure", "pause", "expiry", "budget", "shadow", "disabled", "status_failure"])
async def test_idle_local_preparation_owns_return_and_blocks_acquisition(case):
    clock, camera, services, state, calls, _, store, controller = environment(
        mode="shadow" if case == "shadow" else "live_panorama", qualified=True,
        failure="return" if case == "return_failure" else None, blocked=case == "pause")
    current = store.list_profiles()[0].model_copy(update={"follow_view_updates": True, "candidate_confirm_seconds": .2,
        **({"mode": "disabled"} if case == "disabled" else {}),
        **({"campaign_ends_at": clock() - 1} if case == "expiry" else {})})
    store.replace_profile(current)
    assert store.get_profile(current.id) is not None
    checks = []
    async def status(**kwargs):
        checks.append(kwargs)
        if case == "status_failure":
            raise RuntimeError("unavailable")
        return {"supported": True, "preparation_required": len(calls) == 0}
    services.register("cameras.panorama.attention_response_status", status)
    state["arrival_evidence"] = {"response_preparation": {
        "response_qualified": True, "following_pulse_limit_seconds": 1.2}}
    if case == "missing_proof":
        state["arrival_evidence"] = {}
    runtime = controller._runtime_for(current)
    if case == "budget":
        runtime.movement_times.extend([clock()] * current.max_movements_per_minute)
    await controller.tick_once()
    await asyncio.sleep(0)
    if case in {"shadow", "disabled", "expiry", "budget", "status_failure"}:
        assert not calls and camera.acquires == 0
        if case == "status_failure":
            assert runtime.state == "FAULT"
        if case in {"shadow", "disabled", "expiry"}:
            assert not checks
    else:
        assert len(calls) == 1 and calls[0]["prepare_response"] is True
        assert calls[0]["returning"] is True and camera.acquires == 1
        assert runtime.state == "RETURNING" and runtime.lease_id
        await controller.submit_intent(event(clock))
        assert len(calls) == 1, "A subject cannot preempt local preparation"
        if case == "pause":
            await controller.pause(current.id)
        else:
            await controller.tick_once()
            assert runtime.state == ("FAULT" if case in {"missing_proof", "return_failure"} else "IDLE")
            assert not runtime.lease_id
            if case == "success":
                await controller.tick_once()
                assert len(calls) == 1, "A current response does not repeat the probe"
    await controller.shutdown()
    store.close()


@pytest.mark.asyncio
async def test_pause_during_recovery_prevents_automatic_restart_after_verified_return():
    clock, camera, services, _, calls, _, store, controller = environment(mode="live_panorama", qualified=True)
    current = panorama_profile(mode="live_panorama", follow_view_updates=True, candidate_confirm_seconds=.2)
    store.replace_profile(current)
    runtime = controller._runtime_for(current)
    runtime.state = "RETURNING"
    await controller._fault(current, runtime, "visual_response_unavailable")
    assert store.is_recovery_required(current.ptz_device_id)
    async def requires_preparation(**kwargs):
        return {"preparation_required": True}
    services.register("cameras.panorama.attention_response_status", requires_preparation)
    await controller.pause(current.id)
    await controller.tick_once()
    assert controller.status()[0].state == "FAULT" and not calls
    with pytest.raises(RuntimeError, match="return_home_required"):
        await controller.resume(current.id)
    assert await controller.return_home(current.id)
    await asyncio.sleep(0)
    await controller.tick_once()
    await controller.tick_once()
    assert len(calls) == 1 and calls[0]["returning"] is True
    assert "prepare_response" not in calls[0]
    assert controller.status()[0].state == "MANUAL_OVERRIDE"
    assert store.get_profile(current.id).mode == "paused"
    assert not store.is_recovery_required(current.ptz_device_id)
    await controller.shutdown()
    store.close()


@pytest.mark.asyncio
@pytest.mark.parametrize("policy, kind", [("keep_current", "high"), ("newest_confirmed", "high"), ("newest_confirmed", "low")])
@pytest.mark.parametrize("stale_timeout, follow_timeout", [(5., 2.), (1., 2.), (5., .5)])
@pytest.mark.parametrize("age_offset", [-.1, 0., .1])
async def test_expired_competitor_cannot_interrupt_fresh_following(policy, kind, stale_timeout, follow_timeout, age_offset):
    competitor_age = min(stale_timeout, follow_timeout) + age_offset
    clock, camera, services, _, calls, cancelled, store, controller = environment(
        mode="live_panorama", qualified=True, blocked=True)
    store.replace_profile(panorama_profile(mode="live_panorama", follow_view_updates=True,
        candidate_confirm_seconds=.25, min_focus_seconds=0, close_grace_seconds=1,
        settle_timeout_seconds=10, follow_observation_timeout_seconds=follow_timeout,
        stale_timeout_seconds=stale_timeout, equal_priority_policy=policy))
    async def observe(name, lifecycle, sequence, x, event_kind="low"):
        await controller.submit_intent(event(clock, name=name, kind=event_kind, lifecycle=lifecycle, x=x)
            .model_copy(update={"capture_evidence": {"capture_instance": "decoder", "generation": 1,
                "sequence": sequence, "published_at": clock()}}))
    await observe("active", "open", 1, .1)
    clock.advance(.3)
    await controller.tick_once()
    await asyncio.sleep(0)
    assert controller.status()[0].state == "ACQUIRING"
    clock.advance(.1)
    await observe("competitor", "open", 1, -.5, kind)
    assert not cancelled.is_set(), "The new candidate is not confirmed yet"
    clock.advance(competitor_age)
    await observe("active", "update", 2, .2)
    await asyncio.sleep(0)
    if age_offset < 0:
        await complete_retarget(controller)
    expected = "competitor" if age_offset < 0 else "active"
    assert controller.status()[0].active_event_key.endswith(":" + expected)
    assert cancelled.is_set() is (age_offset < 0)
    assert len(calls) == (2 if age_offset < 0 else 1)
    assert controller.status()[0].fault == ""
    await controller.shutdown()
    store.close()


@pytest.mark.asyncio
@pytest.mark.parametrize("policy, kind", [("keep_current", "high"), ("newest_confirmed", "high"), ("newest_confirmed", "low")])
@pytest.mark.parametrize("failure", ["missing_capture", "epoch_changed", "outside_region"])
async def test_unqualified_competitor_cannot_interrupt_fresh_following(policy, kind, failure):
    clock, camera, services, _, calls, cancelled, store, controller = environment(
        mode="live_panorama", qualified=True, blocked=True)
    store.replace_profile(panorama_profile(mode="live_panorama", follow_view_updates=True,
        candidate_confirm_seconds=.25, min_focus_seconds=0, close_grace_seconds=1,
        settle_timeout_seconds=10, equal_priority_policy=policy))
    def observation(name, lifecycle, sequence, x, event_kind="low"):
        return event(clock, name=name, kind=event_kind, lifecycle=lifecycle, x=x).model_copy(update={
            "capture_evidence": {"capture_instance": "decoder", "generation": 1,
                "sequence": sequence, "published_at": clock()}})
    await controller.submit_intent(observation("active", "open", 1, .1))
    clock.advance(.3)
    await controller.tick_once()
    await asyncio.sleep(0)
    clock.advance(.1)
    await controller.submit_intent(observation("competitor", "open", 1, -.5, kind))
    clock.advance(.1)
    invalid = observation("competitor", "update", 2, 3. if failure == "outside_region" else -.5, kind)
    if failure == "missing_capture":
        invalid = invalid.model_copy(update={"capture_evidence": None})
    elif failure == "epoch_changed":
        invalid.capture_evidence["generation"] = 2
    await controller.submit_intent(invalid)
    runtime = controller._devices["front"]
    competitor = runtime.events["front:pipeline:attention:competitor"]
    assert competitor.following_invalid_reason
    clock.advance(.2)
    await controller.submit_intent(observation("active", "update", 2, .2))
    await asyncio.sleep(0)
    assert controller.status()[0].active_event_key.endswith(":active")
    assert not cancelled.is_set() and len(calls) == 1
    assert controller.status()[0].fault == ""
    clock.advance(.1)
    await controller.submit_intent(observation("competitor", "update", 3, -.5, kind))
    await asyncio.sleep(0)
    assert not competitor.following_invalid_reason
    await complete_retarget(controller)
    assert controller.status()[0].active_event_key.endswith(":competitor")
    assert cancelled.is_set() and len(calls) == 2
    await controller.shutdown()
    store.close()


@pytest.mark.asyncio
@pytest.mark.parametrize("condition", ["ready", "pipeline", "paused", "budget", "busy", "context_changes",
    "home_ready", "home_changed", "home_revision_changed", "home_unqualified",
    "unqualified", "unavailable", "source_changed", "missing_home", "static", "service_missing"])
async def test_direct_operator_uses_qualified_panorama_context(condition):
    from toposync_ext_ptz_attention.models import PtzAttentionRequestConfig

    clock, camera = Clock(), LiveCamera()
    services, store = live_services(camera), AttentionStore(None)
    context = {"applies": True, "job": {
        "id": "mapping", "revision": 2, "camera_id": "front", "source_id": "wide",
        "composition_id": "yard", "element_id": "camera-element",
        "source_panorama": {"id": "artifact", "revision": 3},
        "solution": {"type": "panorama_ray_plane_v1", "support_polygon": [[-2, -2], [2, -2], [2, 2], [-2, 2]]},
        "attention": {"qualified": True, "home_target": {"x": 0., "z": 0.}},
    }}
    if condition == "unavailable":
        context = {"applies": True, "reason": "panorama_revision_mismatch"}
    elif condition == "unqualified":
        context["job"]["attention"]["qualified"] = False
    elif condition == "source_changed":
        context["job"]["source_id"] = "zoom"
    elif condition == "missing_home":
        context["job"]["attention"]["home_target"] = None
    elif condition == "static":
        context["job"]["solution"]["type"] = "panorama_image_plane_v1"
    calls = []
    async def active(**kwargs):
        calls.append(kwargs)
        return context
    services.register("cameras.panorama.get_active", active)
    controller = PtzAttentionController(store=store, services=services, clock=clock)
    config = PtzAttentionRequestConfig(camera_id="front", source_id="wide", composition_id="yard",
        native_tracking_disabled_confirmed=True, priority=17)
    event_type = controller.register_operator_binding(config, pipeline_name="people", node_id="attention")
    try:
        if condition == "service_missing":
            original = controller.has_service
            controller.has_service = lambda name: name != "cameras.panorama.get_active" and original(name)
            with pytest.raises(ValueError, match="operator_live_services_unavailable"):
                await controller.ensure_operator_profile(config, operator_event_type=event_type)
            assert not store.list_profiles() and not camera.resolve_calls and camera.acquires == 0
            return
        if condition not in {"ready", "pipeline", "paused", "budget", "busy", "context_changes",
                             "home_ready", "home_changed", "home_revision_changed", "home_unqualified"}:
            with pytest.raises(ValueError, match="operator_mapping_or_camera_not_ready"):
                await controller.ensure_operator_profile(config, operator_event_type=event_type)
            assert store.list_profiles() == []
        else:
            if condition == "pipeline":
                from types import SimpleNamespace
                from unittest.mock import AsyncMock
                from toposync.runtime.pipelines.execution import PipelineRuntimeDependencies
                from toposync.runtime.pipelines.runtime import Lifecycle, Packet
                from toposync_ext_ptz_attention.pipelines import PtzAttentionRequestRuntime
                from test_pipeline_api_plugin import direct_attention_pipeline, MutableConfigStore

                pipeline = direct_attention_pipeline(name="people")
                pipeline.graph["nodes"][1]["config"].update(priority=17)
                runtime = PtzAttentionRequestRuntime(pipeline.graph["nodes"][1]["config"],
                    PipelineRuntimeDependencies(config_store=MutableConfigStore([pipeline])), controller)
                controller.submit_intent = AsyncMock()
                packet = Packet.create(stream_id="one", lifecycle=Lifecycle.OPEN,
                    payload={"event_id": "one", "world_anchor": {"x": .5, "z": 0}})
                assert await runtime.process_packet(packet, SimpleNamespace(pipeline_name="people", node_id="attention")) == []
                generated = store.list_profiles()[0]
                submitted = controller.submit_intent.await_args.args[0]
                assert submitted.profile_id == generated.id and submitted.event_type == event_type
            elif condition == "context_changes":
                started, release = asyncio.Event(), asyncio.Event()
                async def delayed_snapshot(**kwargs):
                    started.set()
                    await release.wait()
                    return await camera.snapshot(**kwargs)
                services.register("cameras.control.snapshot", delayed_snapshot)
                first = asyncio.create_task(controller.ensure_operator_profile(config, operator_event_type=event_type))
                await started.wait()
                context["job"]["attention"]["home_target"] = {"x": .75, "z": 0.}
                second = asyncio.create_task(controller.ensure_operator_profile(config, operator_event_type=event_type))
                await asyncio.sleep(0)
                assert not calls, "Read qualification after snapshot and inside the device lock"
                release.set()
                earlier, generated = await asyncio.gather(first, second)
                assert earlier.home_target == generated.home_target
                assert generated.home_target.x == .75
                assert store.get_profile(generated.id) == generated
            else:
                generated = await controller.ensure_operator_profile(config, operator_event_type=event_type)
            assert generated.mode == "live_panorama"
            assert generated.panorama_element_id == "camera-element"
            assert generated.home_target.model_dump(exclude_none=True) == {"x": .75 if condition == "context_changes" else 0., "z": 0.}
            assert [(p.x, p.z) for p in generated.attention_region] == [(-2, -2), (2, -2), (2, 2), (-2, 2)]
            assert generated.home_view_id == "" and generated.eligible_view_ids == []
            assert generated.follow_view_updates is False
            assert generated.event_policies[0].event_type == event_type
            assert generated.event_policies[0].priority == 17
        if condition in {"paused", "budget", "busy"}:
            if condition == "paused":
                generated = generated.model_copy(update={"mode": "paused", "resume_mode": "live_panorama"})
            elif condition == "budget":
                generated = type(generated).model_validate({**generated.model_dump(),
                    "campaign_ends_at": clock() + 60,
                    "campaign_command_budget": {"maximum_commands": 4, "return_commands_reserved": 1}})
            store.replace_profile(generated)
            if condition == "busy":
                controller._runtime_for(generated).state = "ACQUIRING"
                context["job"]["element_id"] = "replacement-element"
                with pytest.raises(ValueError, match="camera_operator_profile_busy"):
                    await controller.ensure_operator_profile(config, operator_event_type=event_type)
                assert store.get_profile(generated.id) == generated
            else:
                refreshed = await controller.ensure_operator_profile(config, operator_event_type=event_type)
                assert refreshed.mode == generated.mode
                assert refreshed.campaign_ends_at == generated.campaign_ends_at
                assert refreshed.campaign_command_budget == generated.campaign_command_budget
        assert calls == [{"camera_id": "front", "source_id": "wide", "composition_id": "yard"}] * (2 if condition in {"paused", "budget", "busy", "context_changes"} else 1)
        if condition.startswith("home_"):
            if condition == "home_changed":
                context["job"]["attention"]["home_target"] = {"x": 1., "z": 0.}
            elif condition == "home_unqualified":
                context["job"]["attention"]["qualified"] = False
            async def resolve(**kwargs):
                assert kwargs["target"] == {"world_anchor": {"x": 0., "z": 0.}}
                return {"status": "ready", "camera_id": "front", "source_id": "wide",
                    "composition_id": "yard", "element_id": "camera-element", "job_id": "mapping",
                    "revision": 3 if condition == "home_revision_changed" else 2,
                    "attention_qualified": True, "target": {"ray": [0, 0, 1]}}
            services.register("cameras.panorama.resolve_target", resolve)
            returned = await controller._resolve_home(generated)
            assert (returned is not None) is (condition == "home_ready")
        assert all(call.get("refresh_physical") is False for call in camera.snapshot_calls)
        assert camera.resolve_calls == [], "An active panorama must never fall back to old calibrated views"
        assert camera.acquires == 0
    finally:
        await controller.shutdown()
        store.close()
