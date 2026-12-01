"""Arbitration during static pointing uses simulated control, never hardware."""
import asyncio

import pytest

from test_panorama_attention import environment, event, panorama_profile, complete_retarget


@pytest.mark.asyncio
@pytest.mark.parametrize("reason, cause, observer, retained", [
    ("source_reset", "unknown", "front", True),
    ("evidence_gap", "unknown", "front", True),
    ("evidence_timeout", "interior", "front", True),
    ("unconfirmed", "unknown", "front", True),
    ("moving", "unknown", "front", False),
    ("source_closed", "unknown", "front", False),
    ("source_reset", "border", "front", False),
    ("source_reset", "unknown", "other", False),
])
async def test_fixed_interest_tolerates_only_explicit_own_camera_observation_loss(reason, cause, observer, retained):
    clock, _, _, _, calls, _, store, controller = environment(mode="live_panorama", qualified=True, blocked=True)
    current = panorama_profile(mode="live_panorama", same_head_observer_acknowledged=True,
        close_grace_seconds=2, interior_grace_seconds=2, border_grace_seconds=2,
        settle_timeout_seconds=30)
    store.replace_profile(current)
    await controller.submit_intent(event(clock))
    await asyncio.sleep(0)
    provider = calls[0]["target_provider"]
    target = provider()
    clock.advance(1)
    closed = event(clock, lifecycle="close").model_copy(update={"close_cause": cause,
        "event_evidence": {"observer_camera_id": observer, "stationary_event": {"reason": reason}}})
    await controller.submit_intent(closed)
    clock.advance(3)
    if retained:
        assert provider() == target
        runtime = controller._devices["front"]
        tracked = runtime.events[runtime.active_key]
        assert not tracked.open, "Regional interest must not certify that the object is still present"
        deadline = controller._fixed_interest_deadline(current, tracked)
        assert deadline == runtime.settle_deadline
        # Duplicate CLOSE does not restart the allowance.
        await controller.submit_intent(closed.model_copy(update={"event_at": clock()}))
        assert controller._fixed_interest_deadline(current, tracked) == deadline
        await controller._complete_move(current, runtime, clock())
        assert controller._fixed_interest_deadline(current, tracked) == clock() + 2
        clock.advance(2.1)
    with pytest.raises(RuntimeError, match="attention_interest_expired"):
        provider()
    await controller.shutdown()
    store.close()


@pytest.mark.asyncio
@pytest.mark.parametrize("interrupt", ["priority", "pause", "timeout"])
async def test_own_motion_observation_hold_never_blocks_preemption_or_timeout(interrupt):
    clock, _, _, _, calls, cancelled, store, controller = environment(mode="live_panorama", qualified=True, blocked=True)
    store.replace_profile(panorama_profile(mode="live_panorama", same_head_observer_acknowledged=True,
        close_grace_seconds=2, settle_timeout_seconds=30))
    await controller.submit_intent(event(clock))
    await asyncio.sleep(0)
    await controller.submit_intent(event(clock, lifecycle="close").model_copy(update={
        "event_evidence": {"observer_camera_id": "front", "stationary_event": {"reason": "source_reset"}}}))
    if interrupt == "priority":
        await controller.submit_intent(event(clock, "higher", "high", x=-.5))
        await complete_retarget(controller)
        assert len(calls) == 2 and not calls[-1].get("returning")
    elif interrupt == "pause":
        await controller.pause("front_attention")
    else:
        clock.advance(31)
        with pytest.raises(RuntimeError, match="attention_interest_expired"):
            calls[0]["target_provider"]()
        await controller.tick_once()
    assert cancelled.is_set()
    await controller.shutdown()
    store.close()


@pytest.mark.asyncio
@pytest.mark.parametrize("invalid", [None, "large", "nonfinite", "type"])
async def test_decision_evidence_is_bounded_persisted_and_never_changes_admission(invalid):
    from toposync_ext_ptz_attention.models import AttentionIntent
    clock, _, _, _, _, _, store, controller = environment(mode="shadow", qualified=True)
    value = {"dwell_seconds": .5, "member_decisions": {"person": {"stationary_seconds": 2}}, "unrelated": "omit"}
    if invalid == "large":
        value["member_decisions"] = {"person": "x" * 9000}
    elif invalid == "nonfinite":
        value["dwell_seconds"] = float("nan")
    elif invalid == "type":
        value = []
    intent = AttentionIntent.model_validate({**event(clock).model_dump(), "event_evidence": value})
    await controller.submit_intent(intent)
    decisions, _ = store.list_decisions()
    opened = next(d for d in decisions if d.action == "candidate_opened")
    assert bool(opened.details.get("event_evidence")) is (invalid is None)
    if invalid is None:
        assert "unrelated" not in opened.details["event_evidence"]
        value["member_decisions"].clear()
        assert opened.details["event_evidence"]["member_decisions"]
    await controller.shutdown()
    store.close()


@pytest.mark.asyncio
@pytest.mark.parametrize("case", ["priority", "recency", "rate_limit", "same_target", "unconfirmed", "stale"])
async def test_static_acquisition_arbitrates_before_arrival(case):
    clock, camera, _, _, calls, cancelled, store, controller = environment(
        mode="live_panorama", qualified=True, blocked=True)
    store.replace_profile(panorama_profile(mode="live_panorama", follow_view_updates=False,
        candidate_confirm_seconds=.25, min_focus_seconds=30, settle_timeout_seconds=60,
        max_movements_per_minute=1 if case == "rate_limit" else 3,
        equal_priority_policy="newest_confirmed" if case == "recency" else "keep_current"))
    await controller.submit_intent(event(clock, name="old", x=.1))
    clock.advance(.3)
    await controller.tick_once()
    await asyncio.sleep(0)
    original = controller._devices["front"].navigation_task
    clock.advance(.1)
    await controller.submit_intent(event(clock, name="new", kind="low" if case == "recency" else "high",
        x=.1 if case == "same_target" else -.5))
    clock.advance(6 if case == "stale" else .1 if case == "unconfirmed" else .3)
    await controller.tick_once()
    await asyncio.sleep(0)
    changed = case in {"priority", "recency", "same_target"}
    if changed:
        await complete_retarget(controller)
    assert cancelled.is_set() is (changed or case == "stale")
    assert controller.status()[0].active_event_key.endswith(":new") is changed
    assert controller.status()[0].state == ("RETURNING" if case == "stale" else "ACQUIRING")
    assert len(calls) == (2 if changed or case == "stale" else 1)
    assert camera.acquires == 1, "Retain control ownership across destinations"
    if not changed and case != "stale":
        assert controller._devices["front"].navigation_task is original and not original.done()
    await controller.shutdown()
    store.close()


@pytest.mark.asyncio
@pytest.mark.parametrize("guard", [None, "manual", "recovery", "preparation", "rate_limit"])
async def test_new_event_redirects_only_an_ordinary_return(guard):
    clock, _, _, _, calls, cancelled, store, controller = environment(
        mode="live_panorama", qualified=True, blocked=True)
    current = panorama_profile(mode="live_panorama", follow_view_updates=False,
        candidate_confirm_seconds=.25, settle_timeout_seconds=60,
        max_movements_per_minute=1 if guard == "rate_limit" else 3)
    store.replace_profile(current)
    await controller.submit_intent(event(clock, name="old"))
    clock.advance(.3)
    await controller.tick_once()
    await asyncio.sleep(0)
    await controller.submit_intent(event(clock, name="old", lifecycle="close"))
    runtime = controller._devices["front"]
    assert await controller._begin_return(current, runtime, clock(), reason="event_closed")
    await asyncio.sleep(0)
    original = runtime.navigation_task
    cancelled.clear()
    if guard == "manual":
        runtime.manual_return_deadline_monotonic = clock() + 60
    elif guard == "recovery":
        runtime.recovery_required = True
        store.replace_profile(current.model_copy(update={"mode": "paused", "resume_mode": "live_panorama"}))
    elif guard == "preparation":
        runtime.command_event_key = "__prepare_response__"
    await controller.submit_intent(event(clock, name="new", kind="high", x=-.5))
    clock.advance(.3)
    await controller.tick_once()
    await asyncio.sleep(0)
    if guard is None:
        await complete_retarget(controller)
        assert cancelled.is_set() and runtime.state == "ACQUIRING"
        assert runtime.active_key.endswith(":new") and len(calls) == 3
        assert not calls[-1].get("returning")
    else:
        assert not cancelled.is_set() and runtime.state == "RETURNING"
        assert runtime.navigation_task is original and len(calls) == 2
    await controller.shutdown()
    store.close()


@pytest.mark.asyncio
@pytest.mark.parametrize("already_returning", [False, True])
async def test_reserved_budget_finishes_campaign_without_cancelling_owned_return(already_returning):
    clock, _, _, _, calls, cancelled, store, controller = environment(
        mode="live_panorama", qualified=True, blocked=True)
    current = panorama_profile(mode="live_panorama", campaign_ends_at=clock()+600,
        campaign_command_budget={"maximum_commands": 4, "return_commands_reserved": 2})
    store.replace_profile(current)
    await controller.submit_intent(event(clock))
    await asyncio.sleep(0)
    runtime = controller._devices["front"]
    if already_returning:
        assert await controller._begin_return(current, runtime, clock(), reason="event_closed")
        await asyncio.sleep(0)
    previous_return = runtime.navigation_task
    cancelled.clear()
    assert store.reserve_campaign_command(current, returning=False)
    assert store.reserve_campaign_command(current, returning=already_returning)
    await controller.tick_once()
    await asyncio.sleep(0)
    assert store.get_profile(current.id).mode == "paused"
    assert runtime.campaign_finishing and runtime.state == "RETURNING"
    assert len(calls) == 2
    if already_returning:
        assert runtime.navigation_task is previous_return and not cancelled.is_set()
    assert store.reserve_campaign_command(current, returning=False) is None
    assert store.reserve_campaign_command(current, returning=True)
    assert any(d.reason == "campaign_return_budget" for d in store.list_decisions()[0])
    await controller.shutdown()
    store.close()


@pytest.mark.asyncio
@pytest.mark.parametrize("finish", ["closed", "stale", "replaced"])
async def test_fixed_provider_keeps_region_and_expires_without_following(finish):
    clock, _, _, _, calls, cancelled, store, controller = environment(
        mode="live_panorama", qualified=True, blocked=True)
    store.replace_profile(panorama_profile(mode="live_panorama", follow_view_updates=False,
        candidate_confirm_seconds=0, min_focus_seconds=0, close_grace_seconds=2,
        stale_timeout_seconds=5, settle_timeout_seconds=60))
    await controller.submit_intent(event(clock, name="fixed", x=.1))
    await asyncio.sleep(0)
    first = calls[0]
    assert first.get("follow_target_updates", False) is False
    initial = first["target_provider"]()
    clock.advance(1)
    await controller.submit_intent(event(clock, name="fixed", lifecycle="update", x=.8))
    assert first["target_provider"]() == initial
    if finish == "replaced":
        await controller.submit_intent(event(clock, name="new", kind="high", x=-.5))
    else:
        if finish == "closed":
            await controller.submit_intent(event(clock, name="fixed", lifecycle="close"))
            clock.advance(1)
        else:
            clock.advance(4)
        assert first["target_provider"]() == initial, "The close hold still protects the fixed region"
        clock.advance(1.1)
        await controller.tick_once()
    await asyncio.sleep(0)
    with pytest.raises(RuntimeError, match="attention_interest_expired"):
        first["target_provider"]()
    if finish == "replaced":
        await complete_retarget(controller)
    assert cancelled.is_set()
    assert controller.status()[0].state == ("ACQUIRING" if finish == "replaced" else "RETURNING")
    assert len(calls) == 2
    await controller.shutdown()
    store.close()


@pytest.mark.asyncio
@pytest.mark.parametrize("cause,hold", [("border", 3.), ("interior", 12.), ("unknown", 8.)])
@pytest.mark.parametrize("acquiring", [False, True])
async def test_fixed_loss_hold_deducts_detector_wait_and_duplicate_close_cannot_extend(cause, hold, acquiring):
    clock, _, _, _, calls, _, store, controller = environment(
        mode="live_panorama" if acquiring else "shadow", qualified=True, blocked=acquiring)
    store.replace_profile(panorama_profile(mode="live_panorama" if acquiring else "shadow",
        candidate_confirm_seconds=0, min_focus_seconds=0, close_grace_seconds=8,
        border_grace_seconds=3, interior_grace_seconds=12, settle_timeout_seconds=60))
    await controller.submit_intent(event(clock, name="fixed"))
    await asyncio.sleep(0)
    clock.advance(2)
    closed = event(clock, name="fixed", lifecycle="close").model_copy(update={
        "close_cause": cause, "unobserved_seconds": 2.})
    await controller.submit_intent(closed)
    runtime = controller._devices["front"]
    deadline = controller._fixed_interest_deadline(store.list_profiles()[0], runtime.events[runtime.active_key])
    assert deadline == pytest.approx(clock() + hold - 2.)
    clock.advance(.4)
    await controller.submit_intent(closed.model_copy(update={"event_at": clock(), "received_at": clock()}))
    assert controller._fixed_interest_deadline(store.list_profiles()[0], runtime.events[runtime.active_key]) == deadline
    clock.advance(hold - 2.5)
    await controller.tick_once()
    assert controller.status()[0].state == ("ACQUIRING" if acquiring else "GRACE")
    clock.advance(.2)
    await controller.tick_once()
    assert controller.status()[0].state == ("RETURNING" if acquiring else "IDLE")
    await asyncio.sleep(0)
    assert len(calls) == (2 if acquiring else 0)
    await controller.shutdown()
    store.close()


@pytest.mark.asyncio
@pytest.mark.parametrize("outcome", ["newest", "lower_priority", "closed", "outside_region",
    "late_success", "stop_uncertain", "other_owner", "all_closed", "stop_timeout"])
async def test_newest_queued_occurrence_replaces_intermediate_target_while_stop_waits(outcome):
    clock, _, services, _, calls, _, store, controller = environment(mode="live_panorama", qualified=True)
    store.replace_profile(panorama_profile(mode="live_panorama", candidate_confirm_seconds=0,
        min_focus_seconds=30, equal_priority_policy="newest_confirmed", stale_timeout_seconds=60,
        settle_timeout_seconds=60))
    stopping, stopped = asyncio.Event(), asyncio.Event()
    async def navigate(**request):
        calls.append(request)
        first = len(calls) == 1
        try:
            await asyncio.Event().wait()
        except asyncio.CancelledError:
            if first:
                stopping.set()
                await stopped.wait()
                if outcome == "late_success":
                    return {**request, "returning": False, "stop_confirmed": True,
                        "motion_epoch": 1, "evidence": {"verified": True, "kind": "visual_aim_verified",
                        "measurement": {"center_error_pixels": 1}, "capture_evidence": {
                            "capture_instance": "late", "generation": 1, "sequence": 1, "published_at": clock()}}}
            raise
    services.register("cameras.panorama.navigate_attention", navigate)
    try:
        await controller.submit_intent(event(clock, name="A", x=.1))
        await asyncio.sleep(0)
        clock.advance(1)
        middle = asyncio.create_task(controller.submit_intent(event(clock, name="B", kind="high", x=.4)))
        await asyncio.wait_for(stopping.wait(), 1)
        clock.advance(1)
        newest = asyncio.create_task(controller.submit_intent(event(clock, name="C",
            kind="low" if outcome == "lower_priority" else "high",
            x=-5 if outcome == "outside_region" else -.5)))
        await asyncio.sleep(0)
        assert middle.done(), "A pipeline must be free to deliver C while Stop is pending"
        await asyncio.gather(middle, newest)
        with pytest.raises(RuntimeError, match="attention_interest_expired"):
            calls[0]["target_provider"]()
        assert len(calls) == 1, "No destination can dispatch while the previous Stop is pending"
        if outcome in {"closed", "all_closed"}:
            await controller.submit_intent(event(clock, name="C", kind="high", lifecycle="close", x=-.5))
        if outcome == "all_closed":
            await controller.submit_intent(event(clock, name="B", kind="high", lifecycle="close", x=.4))
            await controller.submit_intent(event(clock, name="A", lifecycle="close", x=.1))
        original = services.call
        async def snapshot_result(name, **kwargs):
            result = await original(name, **kwargs)
            if name == "cameras.control.snapshot":
                if outcome == "stop_uncertain":
                    result = {**result, "geometry_safe": False, "motion_state": "unknown"}
                elif outcome == "other_owner":
                    result = {**result, "active_lease": {"lease_id": "manual", "fence": 99}}
            return result
        services.call = snapshot_result
        if outcome == "stop_timeout":
            clock.advance(61)
            await controller.tick_once()
            assert controller.status()[0].state == "FAULT"
            assert controller.status()[0].fault == "following_stop_unconfirmed"
            assert controller._devices["front"].navigation_task is not None
            assert store.is_recovery_required("front")
            assert len(calls) == 1
        stopped.set()
        await asyncio.sleep(0)
        await controller.tick_once()
        await controller.tick_once()
        await asyncio.sleep(0)
        status = controller.status()[0]
        assert not any(item.action == "focus_acquired" for item in store.list_decisions()[0])
        if outcome in {"stop_uncertain", "other_owner", "stop_timeout"}:
            assert len(calls) == 1
            assert status.state == ("MANUAL_OVERRIDE" if outcome == "other_owner" else "FAULT")
            if outcome != "other_owner":
                assert status.fault == "following_stop_unconfirmed"
        elif outcome == "all_closed":
            assert len(calls) == 2 and calls[-1]["returning"] is True
            assert status.state == "RETURNING"
        else:
            winner = "B" if outcome in {"lower_priority", "closed", "outside_region"} else "C"
            assert len(calls) == 2, "Only the eligible winner may dispatch after Stop"
            assert (calls[-1]["destination"]["ray"][0] < 0) is (winner == "C")
            assert status.active_event_key.endswith(":" + winner)
            assert status.state == "ACQUIRING"
    finally:
        stopped.set()
        await controller.shutdown()
        store.close()
