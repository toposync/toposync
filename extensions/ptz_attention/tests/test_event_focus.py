"""A focus outlives a single observation, command and photograph."""

from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest

import test_optical_point as point
from test_event_routes import settle
from toposync_ext_ptz_attention import bindings, optical_point
from toposync_ext_ptz_attention.models import AttentionIntent, AttentionProfile
from toposync_ext_ptz_attention.pipelines import _event_evidence

route_rig = point.route_rig
optical = point.optical
pytestmark = pytest.mark.asyncio


def sample(clock, *args, stopped=995., expires=1595., **kwargs):
    intent = point.observation(clock, *args, **kwargs)
    return intent.model_copy(update={"event_evidence": dict(pipeline_revision="a"*64, observed_seconds=4.5,
                                                          stopped_at=stopped, expires_at=expires)})


@pytest.fixture
def focus(optical, monkeypatch):
    clock, camera, controller, store, state = optical
    store.replace_profile(point.configured(event_focus={}, stale_timeout_seconds=12, interior_grace_seconds=60))
    # Real binding checks are exercised by test_event_focus_bindings.py.
    monkeypatch.setattr(bindings, "event_focus_binding_issue", AsyncMock(return_value=None))
    state.update(legs=[], releases=[], response=dict(source_artifact_id="panorama", source_artifact_revision=1,
                                                     geometry_digest="geometry"))

    async def leg(*, command_id, lease_id, fence, event_focus_id, return_command_reservation, **options):
        outbound = "destination" in options
        decision = options["destination"]["decision"] if outbound else "return"
        if outbound:
            assert options["event_focus_binding"]["pipeline_revision"] == "a"*64
            assert await options["original_valid"]()
            assert options["target_provider"]()
        returning = decision == "return"
        moved = decision == "move"
        if moved:
            reservation = options["command_reservation"]()
            state["decision"] = "observe"
            state["response"].update(reason=optical_point.HELD, attention_qualified=False)
        elif returning:
            reservation = return_command_reservation()
            state["decision"] = "move"
            state["response"].update(reason="optical_point_ready", attention_qualified=True)
        else:
            reservation = None
        if returning or moved:
            assert reservation and reservation["returning"] == returning
        state["legs"].append((decision, event_focus_id, lease_id, fence))
        return dict(kind="optical_point", event_focus_id=event_focus_id, decision=decision,
                    command_id=command_id, status="completed", physical_state="stopped",
                    commands=int(bool(reservation)), acknowledged_commands=int(bool(reservation)),
                    outbound_commands=int(moved), return_commands=int(returning),
                    reservations=[reservation["command"]] if reservation else [],
                    movement_observed=bool(reservation), arrival_verified=moved, recovery_required=False,
                    return_pending=moved, return_verified=returning,
                    photo_verified=not returning) | state.get(decision+"_receipt", {})

    async def abandon(**options):
        state["releases"].append(options["event_focus_id"])
        return True

    controller.services.register(optical_point.RUN, leg)
    controller.services.register(optical_point.RETURN_FOCUS, leg)
    controller.services.register(optical_point.ABANDON_FOCUS, abandon)
    state["adopt"] = AsyncMock(return_value=True)
    controller.services.register(optical_point.ADOPT_FOCUS, state["adopt"])
    return optical


async def send(focus, *args, **kwargs):
    clock, _, controller, _, _ = focus
    await controller.submit_intent(sample(clock, *args, **kwargs))
    await settle(controller)
    return controller.status()[0]


@pytest.mark.parametrize("area, elapsed, allowed", [
    ("street", 2.28, True), ("street", 4.915, True), ("street", 10., False), ("", 2.28, False),
])
async def test_only_an_accepted_direct_move_survives_frame_expiry(focus, area, elapsed, allowed):
    clock, _, controller, store, state = focus
    store.replace_profile(point.configured(event_focus={"direct_area_ids": [area] if area else []},
                                          stale_timeout_seconds=12))
    state["response"]["expires_at"] = clock() + 10.
    checks = []

    async def prepare(**options):
        target = options["target_provider"]
        first = target()
        clock.advance(elapsed)
        checks.append((bool(first), target() == first, bool(options["command_reservation"]())))
        return {}

    controller.services.register(optical_point.RUN, prepare)
    await send(focus)
    assert checks == [(True, allowed, allowed)]


@pytest.mark.parametrize("change, allowed", [
    ("same", True), ("closed", False), ("changed", False), ("generation", False),
    ("priority", False), ("unconfirmed", False), ("late_start", False),
])
async def test_direct_move_keeps_only_the_selected_event(focus, change, allowed):
    clock, _, controller, store, state = focus
    store.replace_profile(point.configured(event_focus={"direct_area_ids": ["street"]},
                                          stale_timeout_seconds=12))
    state["response"]["expires_at"] = clock() + 10.
    checks = []

    async def prepare(**options):
        target = options["target_provider"]
        if change == "late_start":
            clock.advance(2.)
            checks.append(bool(target()))
            return {}
        first = target()
        assert first
        clock.advance(.62)
        if change == "unconfirmed":
            state["response"].update(status="blocked", reason="optical_area_unconfirmed")
        if change == "priority":
            await controller.submit_intent(sample(clock, "urgent", "high"))
        else:
            await controller.submit_intent(sample(
                clock, sequence=2, lifecycle="close" if change == "closed" else "update",
                generation=2 if change == "generation" else 1,
                subject_id="other" if change == "changed" else "selected"))
            clock.advance(1.63)
        checks.append(target() == first and bool(options["command_reservation"]()))
        return {}

    controller.services.register(optical_point.RUN, prepare)
    await send(focus)
    assert checks == [allowed]


@pytest.mark.parametrize("blocker, close, recover", [
    ("capture_expired", False, True),
    ("observation_expired", False, True),
    ("capture_expired", True, False),
    ("optical_area_unconfirmed", False, False),
])
async def test_blocked_direct_departure_needs_a_fresh_observation(focus, blocker, close, recover):
    clock, _, controller, store, state = focus
    store.replace_profile(point.configured(event_focus={"direct_area_ids": ["street"]},
                                          stale_timeout_seconds=12))
    state["response"]["expires_at"] = clock() + 10.
    attempts = []

    async def prepare(*, command_id, target_provider, command_reservation, **options):
        attempts.append(target_provider()["sequence"])
        if len(attempts) == 1:
            clock.advance(3.92)
            state["response"].update(status="blocked", reason=blocker)
            await controller.submit_intent(sample(clock, sequence=2, lifecycle="update"))
            assert target_provider() is None
            assert command_reservation() is None
            state["response"].update(status="ready", reason="optical_point_ready")
        return dict(kind="optical_point", decision="move", command_id=command_id,
                    status="failed", physical_state="stopped", reason="optical_observation_unavailable",
                    outbound_commands=0, return_commands=0, commands=0, acknowledged_commands=0,
                    reservations=[], movement_observed=False, arrival_verified=False,
                    photo_verified=False, return_verified=False, recovery_required=False)

    controller.services.register(optical_point.RUN, prepare)
    await send(focus)
    clock.advance(.4)
    await settle(controller)
    assert len(attempts) == 1
    await send(focus, sequence=1, lifecycle="update")
    assert len(attempts) == 1
    if close:
        await send(focus, sequence=3, lifecycle="close")
    await send(focus, sequence=4, lifecycle="update")
    assert attempts == ([1, 4] if recover else [1])


@pytest.mark.parametrize("cause, grace, delay, receipt_state, allowed, reason", [
    ("interior", 60., 3., "retained", True, "ptz_status_gap"), ("unknown", 5., 2., "retained", True, "ptz_status_gap"),
    ("border", 60., 1., "retained", False, "ptz_status_gap"), ("interior", 1., 3., "retained", False, "ptz_status_gap"),
    ("interior", 60., 10., "retained", False, "ptz_status_gap"), ("interior", 60., 3., "revoked", False, "ptz_status_gap"),
    ("interior", 60., 3., "unchecked", False, "ptz_status_gap"),
    ("unknown", 5., 1.4, "retained", False, "stop_ended"),
    ("unknown", 5., 1.4, "retained", True, "unconfirmed"),
])
async def test_observation_gap_can_finish_one_accepted_click_within_grace(
        focus, cause, grace, delay, receipt_state, allowed, reason):
    clock, _, controller, store, state = focus
    store.replace_profile(point.configured(event_focus={"direct_area_ids": ["street"]},
                                          stale_timeout_seconds=12))
    state["response"]["expires_at"] = clock() + 10.
    checks = []

    car = reason != "ptz_status_gap"
    closed = False

    async def receipt(*, reference, evidence, closed_member=False):
        return closed_member is closed and not (closed and receipt_state == "revoked")

    controller.services.register("occurrences.capture_confirmed", receipt)

    async def prepare(**options):
        nonlocal closed
        if receipt_state != "unchecked":
            assert await options["original_valid"]()
        first = options["target_provider"]()
        assert first
        ending = sample(clock, car=car, lifecycle="close", sequence=2)
        packet = SimpleNamespace(metadata={}, payload={
            "event_end": {"cause": cause}, "media": {"ts": clock()},
            "parking_activity": {"reason": reason, "stopped_at": clock() - 3},
        })
        # Reconstruct the intent through the same evidence filter as the pipeline.
        await controller.submit_intent(AttentionIntent.model_validate(ending.model_dump() | {
            "event_evidence": _event_evidence(packet, "a" * 64),
            "close_cause": cause, "hold_after_close_seconds": grace}))
        closed = True
        clock.advance(delay)
        valid = await options["original_valid"]()
        reserved = valid and options["target_provider"]() == first and bool(options["command_reservation"]())
        checks.append((valid, reserved, await options["original_valid"]()))
        return {}

    controller.services.register(optical_point.RUN, prepare)
    await send(focus, car=car)
    assert checks == [(allowed, allowed, False)]


async def test_held_marker_and_100_updates_one_outbound_one_return(focus):
    clock, _, controller, store, state = focus
    status = await send(focus)
    assert status.state == "FOCUSED" and status.lease_id
    assert status.event_focus.source_artifact_id == "panorama"
    assert status.event_focus.redirect_remaining_seconds == 10
    assert status.event_focus.observed_seconds == 4.5
    for sequence in range(2, 102):
        clock.advance(.2)
        status = await send(focus, lifecycle="update", sequence=sequence)
        assert status.state == "FOCUSED" and status.event_focus.reason == optical_point.HELD
    assert not status.event_focus.redirect_remaining_seconds
    assert len(state["legs"]) == 1 and not state["releases"]
    status = await send(focus, lifecycle="close", sequence=102)
    assert status.state == "IDLE" and not status.event_focus and not status.lease_id
    first, last = state["legs"]
    assert (first[0], last[0]) == ("move", "return") and first[1:] == last[1:]
    assert not store.is_recovery_required("front")


@pytest.mark.parametrize("mode", ["shadow", "live_panorama"])
async def test_already_framed_never_moves_or_returns(focus, mode):
    clock, _, controller, store, state = focus
    store.replace_profile(point.configured(event_focus={}, mode=mode))
    state["decision"] = "guard"
    status = await send(focus)
    assert status.state == "FOCUSED" and status.event_focus and not status.lease_id
    assert (await send(focus, lifecycle="close")).state == "IDLE"
    assert [item[0] for item in state["legs"]] == ([] if mode == "shadow" else ["guard"])


async def test_vehicle_reacquired_with_another_track_keeps_deadline(focus):
    clock, _, controller, store, state = focus
    await send(focus, car=True, expires=1010.)
    clock.advance(6)
    status = await send(focus, lifecycle="update", sequence=2, car=True, subject_id="new", expires=1010.)
    assert status.event_focus.subject_id == "new"
    clock.advance(4.1)
    await settle(controller)
    assert [item[0] for item in state["legs"]] == ["move", "return"]
    assert not store.is_recovery_required("front")


async def test_higher_priority_already_visible_takes_over_without_another_trip(focus):
    clock, _, _, _, state = focus
    await send(focus, car=True)
    clock.advance(.4)
    status = await send(focus, key="person", kind="high")
    assert status.event_focus.event_id == "person" and status.state == "FOCUSED"
    assert state["adopt"].await_count == 1
    assert state["adopt"].await_args.kwargs["event_id"] == "person"
    await send(focus, car=True, lifecycle="close")
    status = await send(focus, key="person", kind="high", lifecycle="close")
    assert status.state == "IDLE" and len(state["legs"]) == 2


async def test_unqualified_transfer_needs_fresh_observation_from_guard(focus):
    clock, _, controller, _, state = focus
    await send(focus, car=True)
    state["response"].update(reason=optical_point.OUTSIDE)
    clock.advance(.4)
    await send(focus, key="person", kind="high")
    await settle(controller)
    assert [item[0] for item in state["legs"]] == ["move", "return"]
    clock.advance(.4)
    assert (await send(focus, key="person", kind="high", lifecycle="update", sequence=2)).state == "FOCUSED"
    assert [item[0] for item in state["legs"]] == ["move", "return", "move"]


@pytest.mark.parametrize(("cause", "seconds"), [("border", 3), ("interior", 60)])
async def test_hold_discounts_loss_once(focus, cause, seconds):
    clock, _, controller, _, state = focus
    await send(focus)
    clock.advance(.5)
    end = sample(clock, lifecycle="close").model_copy(update={"close_cause": cause, "unobserved_seconds": .5})
    await controller.submit_intent(end)
    assert controller.status()[0].state == "GRACE"
    clock.advance(seconds-.6)
    await settle(controller)
    assert len(state["legs"]) == 1 and controller.status()[0].event_focus.stale
    clock.advance(.11)
    await settle(controller)
    assert len(state["legs"]) == 2


@pytest.mark.parametrize("change", [{}, {"departure_not_sent": False}, {"movement_observed": True},
                                    {"event_focus_id": "other"}, {"status": "completed"},
                                    {"acknowledged_commands": 1}, {"physical_state": "unknown"},
                                    {"recovery_required": True}, {"return_pending": True}])
async def test_first_preset_veto_is_not_an_unconfirmed_trip(focus, change):
    _, _, controller, store, state = focus
    store.replace_profile(point.configured(event_focus={"direct_area_ids": ["street"]},
                                          stale_timeout_seconds=12))
    state["move_receipt"] = dict(status="failed", reason="route_evidence_expired",
                                 departure_not_sent=True, acknowledged_commands=0,
                                 movement_observed=False, arrival_verified=False,
                                 return_pending=False, photo_verified=False) | change
    status = await send(focus)
    assert status.state == ("FAULT" if change else "IDLE")
    assert store.is_recovery_required("front") is bool(change)
    assert len(state["legs"]) == 1
    if not change:
        blocked = next(d for d in store.list_decisions()[0] if d.action == "route_blocked")
        assert blocked.details["departure_not_sent"] is True
        state.pop("move_receipt")
        state["decision"] = "move"
        state["response"].update(reason="optical_point_ready", attention_qualified=True)
        clock = focus[0]
        clock.advance(.4)
        await send(focus, sequence=2, lifecycle="update")
        assert len(state["legs"]) == 1
        clock.advance(10.)
        status = await send(focus, sequence=3, lifecycle="update")
        assert status.state == "FOCUSED" and len(state["legs"]) == 2


async def test_takeover_while_holding_keeps_return_debt_without_automatic_command(focus):
    _, _, controller, store, state = focus
    await send(focus)
    state["suspension"] = {"mode": "manual"}
    await settle(controller)
    assert state["releases"] == [state["legs"][0][1]]
    assert len(state["legs"]) == 1 and store.is_recovery_required("front")


async def test_return_receipt_for_a_different_session_requires_recovery(focus):
    _, _, controller, store, state = focus
    await send(focus)
    state["return_receipt"] = dict(event_focus_id="other")
    status = await send(focus, lifecycle="close")
    assert status.state == "FAULT" and store.is_recovery_required("front")
    await settle(controller)
    assert len(state["legs"]) == 2


async def test_no_photo_reacquire_timeout_and_campaign_reserve(focus):
    clock, _, controller, store, state = focus
    policy = point.configured(event_focus={}, stale_timeout_seconds=12, campaign_ends_at=clock()+120,
                              campaign_command_budget=dict(maximum_commands=8, return_commands_reserved=4))
    store.replace_profile(AttentionProfile.model_validate(policy.model_dump()))
    state["move_receipt"] = dict(photo_verified=False, photo_reason="optical_subject_ambiguous")
    assert (await send(focus)).state == "FOCUSED"
    clock.advance(11)
    await settle(controller)
    assert len(state["legs"]) == 1
    clock.advance(1.1)
    await settle(controller)
    assert len(state["legs"]) == 2 and not store.is_recovery_required("front")
    assert store.campaign_command_budget(policy)["consumed"] == 2


@pytest.mark.parametrize("seconds", [10, 30])
async def test_redirect_interval_across_track_change_does_not_reuse_a_stale_plan(focus, seconds):
    clock, _, controller, store, state = focus
    store.replace_profile(point.configured(event_focus={"min_redirect_seconds": seconds}, cooldown_seconds=0))
    await send(focus)
    await send(focus, lifecycle="close")
    clock.advance(seconds-1)
    assert (await send(focus, key="new", subject_id="second")).state == "CANDIDATE"
    clock.advance(2)
    await settle(controller)
    assert len(state["legs"]) == 2
    status = await send(focus, key="new", subject_id="second", sequence=2, lifecycle="update")
    assert status.state == "FOCUSED"
    assert len(state["legs"]) == 3


async def test_interior_close_on_last_observed_packet_does_not_subtract_loss_twice(focus):
    clock, _, controller, _, _ = focus
    await send(focus)
    ending = sample(clock, lifecycle="close").model_copy(update={"close_cause": "interior", "unobserved_seconds": 8.})
    clock.advance(8)
    await controller.submit_intent(ending)
    assert controller.status()[0].grace_until == clock()+52


async def test_hold_does_not_delay_campaign_return(focus):
    clock, _, controller, store, state = focus
    store.replace_profile(point.configured(event_focus={}, campaign_ends_at=clock()+63,
                                           campaign_command_budget=dict(maximum_commands=8, return_commands_reserved=4)))
    await send(focus)
    clock.advance(3.2)
    await settle(controller)
    assert [item[0] for item in state["legs"]] == ["move", "return"]
    assert not store.is_recovery_required("front")
    assert controller.status()[0].paused


async def test_arrival_receipt_cannot_fake_a_hold_without_movement(focus):
    _, _, _, store, state = focus
    state["move_receipt"] = dict(movement_observed=False)
    assert (await send(focus)).state == "FAULT"
    assert store.is_recovery_required("front")


async def test_stale_close_for_previous_event_and_failed_promotion_preserve_current(focus):
    clock, _, controller, _, state = focus
    first = await send(focus, car=True)
    state["adopt"].return_value = False
    clock.advance(.2)
    assert (await send(focus, key="person", kind="high")).active_event_key == first.active_event_key
    state["adopt"].return_value = True
    await settle(controller)
    status = await send(focus, car=True, lifecycle="close")
    assert status.event_focus.event_id == "person" and len(state["legs"]) == 1


async def test_maximum_duration_does_not_reset_on_update_or_preemption(focus):
    clock, _, controller, store, state = focus
    store.replace_profile(point.configured(event_focus={}, max_focus_seconds=10))
    await send(focus, car=True)
    clock.advance(8)
    await send(focus, key="person", kind="high")
    clock.advance(2)
    await settle(controller)
    assert len(state["legs"]) == 2 and not controller.status()[0].active_event_key


@pytest.mark.parametrize("grace", [12, 30, 60, 120])
@pytest.mark.parametrize("absence", [11, 13, 29, 31, 59, 61, 119, 121])
async def test_interior_reappearance_keeps_only_unexpired_focus(focus, grace, absence):
    clock, _, controller, store, state = focus
    store.replace_profile(point.configured(event_focus={}, interior_grace_seconds=grace, max_focus_seconds=600))
    first = await send(focus)
    ending = sample(clock, lifecycle="close").model_copy(update={"close_cause": "interior"})
    await controller.submit_intent(ending)
    assert controller.status()[0].state == "GRACE"
    clock.advance(absence)
    await settle(controller)
    if absence >= grace:
        assert [item[0] for item in state["legs"]] == ["move", "return"]
        assert controller.status()[0].event_focus is None
        return
    assert controller.status()[0].event_focus.stale
    # Parking opens a fresh episode after CLOSE. Late packets cannot reopen the old one.
    assert (await send(focus, sequence=2, lifecycle="update")).state == "GRACE"
    resumed = await send(focus, key="reappearance", sequence=2, lifecycle="open")
    assert resumed.state == "FOCUSED" and not resumed.event_focus.stale
    assert resumed.event_focus.observed_seconds == first.event_focus.observed_seconds
    assert [item[0] for item in state["legs"]] == ["move"]


async def test_pending_event_keeps_identity_during_frame_gap_without_dispatch_from_old_frame(focus):
    clock, _, controller, store, state = focus
    store.replace_profile(point.configured(event_focus={}, stale_timeout_seconds=12,
                                           candidate_confirm_seconds=1.3))
    await send(focus)
    clock.advance(1.02)
    fresh = sample(clock, lifecycle="update", sequence=2)
    clock.advance(.32)
    await settle(controller)
    assert not state["legs"]
    assert not any(d.action == "event_stale" for d in store.list_decisions()[0])
    await controller.submit_intent(fresh)
    await settle(controller)
    assert [entry[0] for entry in state["legs"]] == ["move"]
    assert sum(d.action == "candidate_opened" for d in store.list_decisions()[0]) == 1


async def test_pending_event_gaps_do_not_grant_candidate_confirmation_or_extend_heartbeat(focus):
    clock, _, controller, store, state = focus
    store.replace_profile(point.configured(event_focus={}, stale_timeout_seconds=12,
                                           candidate_confirm_seconds=1.3))
    await send(focus)
    clock.advance(2)
    await settle(controller)
    await send(focus, lifecycle="update", sequence=2)
    assert not state["legs"]
    clock.advance(12)
    await settle(controller)
    assert not state["legs"]
    assert sum(d.action == "event_stale" for d in store.list_decisions()[0]) == 1
