"""Campaign deadlines use simulated clocks and control, never camera hardware."""
import asyncio

import pytest

from toposync_ext_ptz_attention.controller import PtzAttentionController
from toposync_ext_ptz_attention.store import AttentionStore
from test_controller import Clock, LiveCamera, intent, live_services, profile


@pytest.mark.asyncio
@pytest.mark.parametrize("outcome", ["returned", "deadline", "already_returning", "cancelled"])
async def test_campaign_reserves_return_time_without_extending_end(outcome):
    clock, camera = Clock(), LiveCamera()
    store = AttentionStore(None)
    store.create_profile(profile(mode="live_preset", campaign_ends_at=1010, stale_timeout_seconds=30))
    controller = PtzAttentionController(store=store, services=live_services(camera), clock=clock)
    await controller.submit_intent(intent("one", "low", "open", clock))
    await controller.tick_once()
    if outcome == "already_returning":
        clock.advance(7)
        assert await controller.return_home("front_attention")
        clock.advance(1)
    else:
        clock.advance(8)
    await controller.tick_once()
    assert store.get_profile("front_attention").mode == "paused"
    assert controller.status()[0].campaign_finishing
    assert sum(item["command"].get("preset_token") == "preset-home" for item in camera.commands) == 1
    with pytest.raises(RuntimeError, match="campaign_finishing"):
        await controller.resume("front_attention")
    count = len(camera.commands)
    await controller.submit_intent(intent("two", "high", "open", clock))
    assert len(camera.commands) == count
    assert controller.status()[0].state == "RETURNING"
    if outcome == "deadline":
        clock.advance(2)
    elif outcome == "cancelled":
        await controller.pause("front_attention")
    await controller.tick_once()
    assert not controller.status()[0].lease_id
    assert store.is_recovery_required("front") is (outcome in {"deadline", "cancelled"})
    assert store.get_profile("front_attention").campaign_ends_at == 1010
    await controller.shutdown()
    store.close()


@pytest.mark.asyncio
@pytest.mark.parametrize("stage", ["before_intent", "during_acquire"])
async def test_campaign_does_not_start_focus_in_reserved_return_window(stage):
    clock, camera = Clock(), LiveCamera()
    store = AttentionStore(None)
    store.create_profile(profile(mode="live_preset", campaign_ends_at=1010))
    if stage == "during_acquire":
        original = camera.acquire
        async def delayed(**kwargs):
            result = await original(**kwargs)
            clock.advance(8)
            return result
        camera.acquire = delayed
    else:
        clock.advance(8)
    controller = PtzAttentionController(store=store, services=live_services(camera), clock=clock)
    await controller.submit_intent(intent("one", "low", "open", clock))
    assert store.get_profile("front_attention").mode == "paused"
    assert all(item["command"]["kind"] == "stop" for item in camera.commands)
    assert not controller.status()[0].lease_id
    assert not store.is_recovery_required("front")
    await controller.shutdown()
    store.close()


@pytest.mark.parametrize("end", [True, 0, -1, float("inf"), float("nan"), "invalid", 253402300800])
def test_campaign_end_rejects_invalid_or_unrepresentable_dates(end):
    with pytest.raises(ValueError):
        profile(campaign_ends_at=end)


@pytest.mark.asyncio
@pytest.mark.parametrize("mode", ["shadow", "live_preset"])
async def test_campaign_expiry_pauses_and_rejects_new_work_after_restart(tmp_path, mode):
    clock, camera = Clock(), LiveCamera()
    path = tmp_path / "attention.sqlite"
    store = AttentionStore(path)
    store.create_profile(profile(mode=mode, campaign_ends_at=1010))
    controller = PtzAttentionController(store=store, services=live_services(camera), clock=clock)
    await controller.submit_intent(intent("one", "low", "open", clock))
    if mode == "live_preset":
        assert camera.acquire_calls[0]["maximum_duration_s"] == 10
    clock.advance(10)
    await controller.tick_once()
    assert store.get_profile("front_attention").mode == "paused"
    assert not controller.status()[0].lease_id
    assert not controller._devices["front"].events
    if mode == "live_preset":
        assert camera.commands[-1]["command"]["kind"] == "stop"
        assert store.is_recovery_required("front")
    decisions, _ = store.list_decisions()
    assert any(item.action == "campaign_expired" for item in decisions)
    await controller.shutdown()
    store.close()
    count = camera.acquires
    store = AttentionStore(path)
    controller = PtzAttentionController(store=store, services=live_services(camera), clock=clock)
    await controller.submit_intent(intent("two", "high", "open", clock))
    with pytest.raises(RuntimeError, match="campaign_expired"):
        await controller.resume("front_attention")
    assert camera.acquires == count
    assert store.get_profile("front_attention").campaign_ends_at == 1010
    await controller.shutdown()
    store.close()


@pytest.mark.asyncio
@pytest.mark.parametrize("outcome", ["returned", "timeout", "cancelled"])
async def test_expired_campaign_allows_only_explicit_bounded_recovery(outcome):
    clock, camera = Clock(), LiveCamera()
    store = AttentionStore(None)
    store.create_profile(profile(mode="live_preset", campaign_ends_at=1010))
    controller = PtzAttentionController(store=store, services=live_services(camera), clock=clock)
    await controller.submit_intent(intent("one", "low", "open", clock))
    clock.advance(10)
    await controller.tick_once()
    assert await controller.return_home("front_attention", allow_expired_recovery=True) is True
    deadline = controller._devices["front"].manual_return_deadline_monotonic
    assert camera.acquire_calls[-1]["maximum_duration_s"] == 2
    assert camera.commands[-1]["command"]["preset_token"] == "preset-home"
    clock.advance(.5)
    assert await controller.return_home("front_attention", allow_expired_recovery=True) is True
    assert controller._devices["front"].manual_return_deadline_monotonic == deadline
    await controller.submit_intent(intent("two", "high", "open", clock))
    if outcome == "timeout":
        clock.advance(2)
    elif outcome == "cancelled":
        assert (await controller.pause("front_attention")).mode == "paused"
    await controller.tick_once()
    assert not controller.status()[0].lease_id
    assert store.is_recovery_required("front") is (outcome != "returned")
    assert store.get_profile("front_attention").mode == "paused"
    with pytest.raises(RuntimeError, match="campaign_expired"):
        await controller.resume("front_attention")
    await controller.shutdown()
    store.close()


@pytest.mark.asyncio
async def test_automatic_return_cannot_reopen_an_expired_campaign():
    clock, camera = Clock(), LiveCamera()
    store = AttentionStore(None)
    store.create_profile(profile(mode="live_preset", campaign_ends_at=1010))
    controller = PtzAttentionController(store=store, services=live_services(camera), clock=clock)
    await controller.submit_intent(intent("one", "low", "open", clock))
    clock.advance(10)
    assert await controller.return_home("front_attention", reason="observer_binding_safety_interlock") is False
    assert camera.acquires == 1
    assert camera.commands[-1]["command"]["kind"] == "stop"
    assert store.get_profile("front_attention").mode == "paused"
    assert controller._devices["front"].manual_return_deadline_monotonic is None
    await controller.shutdown()
    store.close()


@pytest.mark.asyncio
async def test_campaign_clock_jump_and_pause_do_not_restart_remaining_budget():
    wall, monotonic, camera = Clock(), Clock(), LiveCamera()
    store = AttentionStore(None)
    store.create_profile(profile(campaign_ends_at=1010))
    controller = PtzAttentionController(store=store, services=live_services(camera),
        clock=wall, monotonic_clock=monotonic)
    await controller.submit_intent(intent("one", "low", "open", wall))
    await controller.pause("front_attention")
    wall.advance(-100)
    monotonic.advance(10)
    with pytest.raises(RuntimeError, match="campaign_expired"):
        await controller.resume("front_attention")
    await controller.tick_once()
    assert store.get_profile("front_attention").mode == "paused"
    assert not camera.acquires
    await controller.shutdown()
    store.close()


@pytest.mark.asyncio
@pytest.mark.parametrize("stage", ["resolve", "snapshot", "acquire", "lock"])
async def test_campaign_expiring_during_preparation_never_starts_movement(stage):
    clock, camera = Clock(), LiveCamera()
    store = AttentionStore(None)
    store.create_profile(profile(mode="live_preset", campaign_ends_at=1010))
    if stage != "lock":
        original = getattr(camera, stage)
        async def delayed(**kwargs):
            result = await original(**kwargs)
            clock.advance(11)
            return result
        setattr(camera, stage, delayed)
    controller = PtzAttentionController(store=store, services=live_services(camera), clock=clock)
    if stage == "lock":
        async with controller._lock_for("front"):
            pending = asyncio.create_task(controller.submit_intent(intent("one", "low", "open", clock)))
            await asyncio.sleep(0)
            clock.advance(11)
        await pending
    else:
        await controller.submit_intent(intent("one", "low", "open", clock))
    assert camera.acquires == (1 if stage == "acquire" else 0)
    assert all(item["command"]["kind"] == "stop" for item in camera.commands)
    assert not controller.status()[0].lease_id
    assert store.get_profile("front_attention").mode == "paused"
    await controller.shutdown()
    store.close()


@pytest.mark.asyncio
async def test_queued_intent_reads_campaign_changed_while_waiting():
    clock, camera = Clock(), LiveCamera()
    store = AttentionStore(None)
    store.create_profile(profile(mode="live_preset"))
    controller = PtzAttentionController(store=store, services=live_services(camera), clock=clock)
    async with controller._lock_for("front"):
        pending = asyncio.create_task(controller.submit_intent(intent("one", "low", "open", clock)))
        await asyncio.sleep(0)
        store.replace_profile(profile(mode="live_preset", campaign_ends_at=clock() - 1))
    await pending
    assert not camera.acquires and not camera.commands
    assert store.get_profile("front_attention").mode == "paused"
    await controller.shutdown()
    store.close()


@pytest.mark.asyncio
async def test_campaign_expiring_after_verified_return_needs_no_extra_recovery():
    clock, camera = Clock(), LiveCamera()
    store = AttentionStore(None)
    store.create_profile(profile(mode="live_preset", campaign_ends_at=1010))
    controller = PtzAttentionController(store=store, services=live_services(camera), clock=clock)
    await controller.submit_intent(intent("one", "low", "open", clock))
    await controller.tick_once()
    await controller.submit_intent(intent("one", "low", "close", clock, target=False))
    await controller.tick_once()
    assert controller.status()[0].state == "IDLE"
    count = len(camera.commands)
    clock.advance(10)
    await controller.tick_once()
    assert store.get_profile("front_attention").mode == "paused"
    assert not store.is_recovery_required("front")
    assert controller.status()[0].campaign_expired
    assert len(camera.commands) == count
    await controller.shutdown()
    store.close()


@pytest.mark.parametrize("budget", [
    {"maximum_commands": True, "return_commands_reserved": 1},
    {"maximum_commands": 2, "return_commands_reserved": 0},
    {"maximum_commands": 2, "return_commands_reserved": 2},
    {"maximum_commands": 2.5, "return_commands_reserved": 1},
])
def test_campaign_command_budget_rejects_invalid_limits(budget):
    from test_panorama_attention import panorama_profile
    with pytest.raises(ValueError):
        panorama_profile(campaign_ends_at=1100, campaign_command_budget=budget)


def test_campaign_command_budget_requires_bounded_panorama():
    from test_panorama_attention import panorama_profile
    budget = {"maximum_commands": 3, "return_commands_reserved": 1}
    with pytest.raises(ValueError, match="deadline and panoramic"):
        panorama_profile(campaign_command_budget=budget)
    with pytest.raises(ValueError, match="deadline and panoramic"):
        profile(campaign_ends_at=1100, campaign_command_budget=budget)


def test_campaign_command_reservations_survive_restart_and_preserve_return(tmp_path):
    from test_panorama_attention import panorama_profile
    from toposync_ext_ptz_attention.models import CampaignCommandBudget
    path = tmp_path / "budget.sqlite"
    current = panorama_profile(campaign_ends_at=1100, campaign_command_budget={
        "maximum_commands": 4, "return_commands_reserved": 2})
    store = AttentionStore(path)
    for ordinal in (1, 2):
        receipt = store.reserve_campaign_command(current, returning=False)
        assert receipt["command"] == ordinal and not receipt["returning"]
    assert store.reserve_campaign_command(current, returning=False) is None
    store.close()
    store = AttentionStore(path)
    assert store.reserve_campaign_command(current, returning=False) is None
    changed = current.model_copy(update={"campaign_command_budget": CampaignCommandBudget(
        maximum_commands=6, return_commands_reserved=2)})
    with pytest.raises(ValueError, match="cannot change"):
        store.reserve_campaign_command(changed, returning=False)
    removed = current.model_copy(update={"campaign_command_budget": None})
    assert store.reserve_campaign_command(removed, returning=False) is None
    for ordinal in (3, 4):
        assert store.reserve_campaign_command(removed, returning=True)["command"] == ordinal
    assert store.reserve_campaign_command(current, returning=True) is None
    assert store.campaign_command_budget(current)["consumed"] == 4
    store.close()


def test_campaign_command_budget_is_atomic_across_store_connections(tmp_path):
    from concurrent.futures import ThreadPoolExecutor
    from test_panorama_attention import panorama_profile
    current = panorama_profile(campaign_ends_at=1100, campaign_command_budget={
        "maximum_commands": 4, "return_commands_reserved": 1})
    stores = [AttentionStore(tmp_path / "budget.sqlite") for _ in range(2)]
    with ThreadPoolExecutor(max_workers=2) as executor:
        receipts = list(executor.map(lambda i: stores[i % 2].reserve_campaign_command(current, returning=False), range(12)))
    assert sorted(receipt["command"] for receipt in receipts if receipt) == [1, 2, 3]
    assert stores[0].reserve_campaign_command(current, returning=True)["command"] == 4
    assert stores[1].reserve_campaign_command(current, returning=True) is None
    for store in stores:
        store.close()


@pytest.mark.asyncio
@pytest.mark.parametrize("preparation", [False, True])
async def test_panorama_return_reserve_cannot_fund_response_preparation(preparation):
    from test_panorama_attention import environment
    from toposync_ext_ptz_attention.models import CampaignCommandBudget
    clock, camera, services, state, calls, cancelled, store, controller = environment(mode="live_panorama", qualified=True)
    current = store.list_profiles()[0].model_copy(update={"campaign_ends_at": 1100.,
        "campaign_command_budget": CampaignCommandBudget(maximum_commands=2, return_commands_reserved=1)})
    store.replace_profile(current)
    assert store.reserve_campaign_command(current, returning=False)["command"] == 1
    observed = []
    async def navigate(**arguments):
        observed.append(arguments["command_reservation"]())
        await asyncio.Event().wait()
    services.register("cameras.panorama.navigate_attention", navigate)
    runtime = controller._runtime_for(current)
    await controller._begin_return(current, runtime, clock(), reason="test", prepare_response=preparation)
    await asyncio.sleep(0)
    assert observed == ([None] if preparation else [{"profile_id": current.id, "campaign_ends_at": 1100.,
        "command": 2, "maximum_commands": 2, "return_commands_reserved": 1, "returning": True}])
    await controller.shutdown()
    assert camera.commands[-1]["command"]["kind"] == "stop"
    store.close()


@pytest.mark.asyncio
async def test_focus_receives_persistent_budget_and_status_exposes_consumption():
    from test_panorama_attention import environment, event
    from toposync_ext_ptz_attention.models import CampaignCommandBudget
    clock, camera, services, state, calls, cancelled, store, controller = environment(mode="live_panorama", qualified=True)
    current = store.list_profiles()[0].model_copy(update={"campaign_ends_at": 1100.,
        "campaign_command_budget": CampaignCommandBudget(maximum_commands=2, return_commands_reserved=1)})
    store.replace_profile(current)
    reserved = []
    async def navigate(**arguments):
        assert not arguments.get("returning")
        reserved.append(arguments["command_reservation"]())
        await asyncio.Event().wait()
    services.register("cameras.panorama.navigate_attention", navigate)
    await controller.submit_intent(event(clock))
    await asyncio.sleep(0)
    assert reserved[0]["command"] == 1 and reserved[0]["returning"] is False
    assert controller.status()[0].campaign_command_budget["consumed"] == 1
    await controller.shutdown()
    assert camera.commands[-1]["command"]["kind"] == "stop"
    store.close()
