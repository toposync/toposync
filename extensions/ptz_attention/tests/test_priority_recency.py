"""Recency belongs to an admitted occurrence, never to its latest video frame."""
import pytest
from pydantic import ValidationError

from toposync.runtime.services import ServiceRegistry
from toposync_ext_ptz_attention.controller import PtzAttentionController
from toposync_ext_ptz_attention.store import AttentionStore
from test_controller import Clock, intent, profile, register_resolver


@pytest.mark.asyncio
@pytest.mark.parametrize("policy", ["keep_current", "newest_confirmed"])
async def test_equal_priority_switch_requires_confirmation_but_not_minimum_focus(policy):
    clock, services, calls = Clock(), ServiceRegistry(), []
    register_resolver(services, calls)
    store = AttentionStore(None)
    store.create_profile(profile(equal_priority_policy=policy, candidate_confirm_seconds=2,
                                 min_focus_seconds=3, stale_timeout_seconds=60))
    controller = PtzAttentionController(store=store, services=services, clock=clock)
    await controller.submit_intent(intent("old", "low", "open", clock))
    clock.advance(2)
    await controller.tick_once()
    clock.advance(.5)
    await controller.submit_intent(intent("new", "tie", "open", clock))
    clock.advance(1.9)
    await controller.tick_once()
    assert controller.status()[0].active_event_key.endswith(":old"), "Confirmation still applies"
    clock.advance(.1)
    await controller.tick_once()
    expected = "new" if policy == "newest_confirmed" else "old"
    assert controller.status()[0].active_event_key.endswith(":" + expected)
    for _ in range(4):
        clock.advance(1)
        await controller.submit_intent(intent("old", "low", "update", clock))
        await controller.tick_once()
    assert controller.status()[0].active_event_key.endswith(":" + expected), "Updates do not renew recency"
    assert controller.status()[0].movements_last_minute == (2 if policy == "newest_confirmed" else 1)
    await controller.shutdown()
    store.close()


@pytest.mark.asyncio
@pytest.mark.parametrize("same_view", [False, True])
async def test_newer_confirmed_event_can_take_focus_without_redundant_same_view_move(same_view):
    clock, services, calls = Clock(), ServiceRegistry(), []
    register_resolver(services, calls)
    store = AttentionStore(None)
    store.create_profile(profile(equal_priority_policy="newest_confirmed", stale_timeout_seconds=60))
    controller = PtzAttentionController(store=store, services=services, clock=clock)
    await controller.submit_intent(intent("old", "low", "open", clock))
    clock.advance(1)
    await controller.submit_intent(intent("new", "low" if same_view else "tie", "open", clock))
    assert controller.status()[0].active_event_key.endswith(":new")
    assert controller.status()[0].movements_last_minute == (1 if same_view else 2)
    decisions, _ = store.list_decisions()
    assert any(d.reason.startswith("newer_equal_priority") for d in decisions)
    await controller.submit_intent(intent("higher", "high", "open", clock))
    assert controller.status()[0].active_event_key.endswith(":higher"), "Priority dominates recency"
    await controller.shutdown()
    store.close()


@pytest.mark.asyncio
async def test_new_equal_priority_interest_can_replace_closed_interest_during_grace():
    clock, services, calls = Clock(), ServiceRegistry(), []
    register_resolver(services, calls)
    store = AttentionStore(None)
    store.create_profile(profile(equal_priority_policy="newest_confirmed", close_grace_seconds=30,
                                 stale_timeout_seconds=60))
    controller = PtzAttentionController(store=store, services=services, clock=clock)
    await controller.submit_intent(intent("old", "low", "open", clock))
    clock.advance(1)
    await controller.submit_intent(intent("old", "low", "close", clock, target=False))
    assert controller.status()[0].state == "GRACE"
    clock.advance(1)
    await controller.submit_intent(intent("new", "tie", "open", clock))
    assert controller.status()[0].active_event_key.endswith(":new")
    assert controller.status()[0].state == "FOCUSED"
    await controller.shutdown()
    store.close()


def test_recency_policy_defaults_and_persistence(tmp_path):
    from toposync_ext_ptz_attention.models import AttentionProfile
    assert AttentionProfile.model_validate(profile().model_dump(exclude={"equal_priority_policy"})).equal_priority_policy == "newest_confirmed"
    assert profile(equal_priority_policy="keep_current").equal_priority_policy == "keep_current"
    with pytest.raises(ValidationError):
        profile(equal_priority_policy="latest_frame")
    path = tmp_path / "attention.sqlite3"
    store = AttentionStore(path)
    store.create_profile(profile(equal_priority_policy="newest_confirmed"))
    store.close()
    store = AttentionStore(path)
    assert store.get_profile("front_attention").equal_priority_policy == "newest_confirmed"
    store.close()


@pytest.mark.asyncio
async def test_unconfirmed_new_arrivals_do_not_starve_confirmed_candidate():
    clock, services, calls = Clock(), ServiceRegistry(), []
    register_resolver(services, calls)
    store = AttentionStore(None)
    store.create_profile(profile(equal_priority_policy="newest_confirmed", candidate_confirm_seconds=2,
                                 stale_timeout_seconds=60))
    controller = PtzAttentionController(store=store, services=services, clock=clock)
    await controller.submit_intent(intent("first", "low", "open", clock))
    clock.advance(1)
    await controller.submit_intent(intent("second", "tie", "open", clock))
    clock.advance(1)
    await controller.submit_intent(intent("third", "tie", "open", clock))
    assert controller.status()[0].active_event_key.endswith(":first")
    clock.advance(1)
    await controller.submit_intent(intent("fourth", "tie", "open", clock))
    assert controller.status()[0].active_event_key.endswith(":second")
    await controller.shutdown()
    store.close()


@pytest.mark.asyncio
async def test_same_view_replacement_still_requires_confirmation_after_close():
    clock, services, calls = Clock(), ServiceRegistry(), []
    register_resolver(services, calls)
    store = AttentionStore(None)
    store.create_profile(profile(equal_priority_policy="newest_confirmed", candidate_confirm_seconds=1,
                                 close_grace_seconds=30, stale_timeout_seconds=60))
    controller = PtzAttentionController(store=store, services=services, clock=clock)
    await controller.submit_intent(intent("old", "low", "open", clock))
    clock.advance(1)
    await controller.tick_once()
    await controller.submit_intent(intent("old", "low", "close", clock, target=False))
    clock.advance(.2)
    await controller.submit_intent(intent("new", "low", "open", clock))
    assert controller.status()[0].state == "GRACE"
    assert controller.status()[0].active_event_key.endswith(":old")
    clock.advance(1)
    await controller.tick_once()
    assert controller.status()[0].active_event_key.endswith(":new")
    assert controller.status()[0].movements_last_minute == 1
    await controller.shutdown()
    store.close()


@pytest.mark.asyncio
async def test_recency_respects_movement_budget_and_retained_occurrence_identity():
    clock, services, calls = Clock(), ServiceRegistry(), []
    register_resolver(services, calls)
    store = AttentionStore(None)
    store.create_profile(profile(equal_priority_policy="newest_confirmed", max_movements_per_minute=1,
                                 stale_timeout_seconds=60))
    controller = PtzAttentionController(store=store, services=services, clock=clock)
    await controller.submit_intent(intent("old", "low", "open", clock))
    clock.advance(1)
    await controller.submit_intent(intent("new", "tie", "open", clock))
    assert controller.status()[0].active_event_key.endswith(":old")
    assert controller.status()[0].movements_last_minute == 1
    assert any(d.action == "movement_blocked" for d in store.list_decisions()[0])
    runtime = controller._devices["front"]
    born = runtime.events["front:pipeline:attention:new"].interest_started_monotonic
    await controller.submit_intent(intent("new", "tie", "close", clock, target=False))
    clock.advance(1)
    await controller.submit_intent(intent("new", "tie", "open", clock))
    assert runtime.events["front:pipeline:attention:new"].interest_started_monotonic == born
    assert runtime.events["front:pipeline:attention:new"].opened_monotonic > born
    await controller.shutdown()
    store.close()
