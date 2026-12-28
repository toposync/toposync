"""Regression cases for a safety stop during arrival and for changing vehicle outlines."""

import asyncio
from unittest.mock import patch

import numpy as np
import pytest

from test_camera_parking_activity import capture, person, vehicle
from test_camera_parking_continuity import ObservedScene
from toposync_ext_cameras.pipelines.operators import _pan_tilt_zoom_state_from_snapshot


def expiry_snapshot():
    return {"last_command": {"command_id": "current", "kind": "stop"},
            "last_automatic_stop": {"command_id": "current", "accepted": True, "reason": "lease_expired"},
            "motion_epoch": 2, "motion_state": "stable", "geometry_safe": True}


@pytest.mark.parametrize("change", [{"accepted": False}, {"command_id": "previous"},
                                    {"reason": "continuous_move_timeout"}])
def test_only_the_current_accepted_expiry_receipt_explains_a_stop(change):
    snapshot = expiry_snapshot()
    assert _pan_tilt_zoom_state_from_snapshot(snapshot)["lease_expiry_stop"] is True
    snapshot["last_automatic_stop"].update(change)
    assert not _pan_tilt_zoom_state_from_snapshot(snapshot).get("lease_expiry_stop")


@pytest.mark.parametrize("case", ["idle", "timeout", "turn", "moving", "new_epoch", "unmeasured", "ambiguous", "unknown"])
def test_unfinished_maneuver_is_rechecked_after_a_short_status_gap(case):
    async def scenario():
        scene = ObservedScene(optical=True)
        for tick, x in enumerate((.18, .31, .4)):
            assert not await scene.feed(tick, vehicle(x), measured=True, stable=True, epoch=0)

        def sample(t, *objects, **kwargs):
            frame = capture(t, *objects, **kwargs)
            state = frame.payload["pan_tilt_zoom_state"]
            state["move_status"] = "UNKNOWN" if case == "unknown" else "IDLE"
            if t < 4:
                state.update(geometry_safe=False, motion_state="unknown" if t < 3 else "settling")
                if case == "moving":
                    state["motion_state"] = "moving"
            return frame

        with patch("test_camera_parking_continuity.capture", sample):
            for tick in (2.5, 3, 3.5):
                assert not await scene.feed(tick, vehicle(.4), measured=True, stable=True, epoch=0)
                assert not scene.decisions[-1]["candidates"]
            start = 5 if case == "timeout" else 4
            for tick in range(5):
                targets = [vehicle(.4)]
                if case == "ambiguous":
                    targets.append(vehicle(.42, "other"))
                result = await scene.feed(start + tick, *targets, stable=True, epoch=int(case == "new_epoch"),
                                          measured=case != "unmeasured", yaw=.15 if case == "turn" else 0)
                if case == "idle" and tick == 4:
                    event, = result
                    activity = event.payload["parking_activity"]
                    assert activity["kind"] == "car_arrival"
                    assert activity["stopped_at"] == start
                    assert activity["observed_seconds"] == 4
                else:
                    assert not result
    asyncio.run(scenario())


@pytest.mark.parametrize("case", ["confirmed", "no_receipt", "turn", "two_commands", "expired", "other_track",
                                  "two_cars", "new_generation", "moved", "empty", "moving", "no_measurement"])
def test_expiry_carries_only_the_witnessed_maneuver_into_a_whole_new_stop(case):
    async def scenario():
        scene = ObservedScene(optical=True)
        for tick, x in enumerate((.18, .31, .4)):
            assert not await scene.feed(tick, vehicle(x), measured=True, stable=True, epoch=1)
        assert scene.runtime.maneuver_evidence is not None

        def sample(t, *objects, **kwargs):
            frame = capture(t, *objects, **kwargs)
            state = _pan_tilt_zoom_state_from_snapshot(expiry_snapshot())
            state["motion_epoch"] = kwargs["epoch"]
            if case == "no_receipt":
                state.pop("lease_expiry_stop")
            if t < 4:
                state.update(motion_state="settling", geometry_safe=False)
                if case == "moving":
                    state.update(move_status="MOVING")
            frame.payload["pan_tilt_zoom_state"] = state
            return frame

        with patch("test_camera_parking_continuity.capture", sample):
            for tick in (2.5, 3.5):
                assert not await scene.feed(tick, vehicle(.4), measured=True, stable=True, epoch=2)
                assert not scene.decisions[-1]["occupations"]
            for i in range(6):
                targets = [vehicle(.6 if case == "moved" else .4, "next" if case == "other_track" else "car")]
                if case == "two_cars":
                    targets.append(vehicle(.41, "second"))
                if i == 0 and case == "empty":
                    targets = [vehicle(.8, "distant")]
                result = await scene.feed((6 if case == "expired" else 4) + i, *targets, stable=True,
                                          measured=case != "no_measurement", epoch=3 if case == "two_commands" else 2,
                                          generation=int(case == "new_generation"), yaw=.12 if case == "turn" else 0)
                if i == 0 and case == "confirmed":
                    transition, = scene.decisions[-1]["vehicle_transitions"]
                    assert transition["reason"] == "maneuver_after_expiry_stop"
                if case == "confirmed" and i >= 4:
                    event, = result
                    activity = event.payload["parking_activity"]
                    assert activity["kind"] == "car_arrival"
                    assert activity["stopped_at"] == 4
                    assert activity["observed_seconds"] == i
                else:
                    assert not result
    asyncio.run(scenario())


@pytest.mark.parametrize("change", ["hatch", "translation", "occlusion", "textureless", "base"])
def test_body_evidence_can_explain_an_outline_change_but_not_a_departure(change):
    async def scenario():
        scene = ObservedScene(optical=True)
        image = np.random.default_rng(398).integers(0, 255, (180, 320, 3), dtype=np.uint8)
        if change == "textureless":
            image.fill(100)

        def sample(t, *objects, **options):
            frame = capture(t, *objects, **options)
            data = frame.artifacts["main"].data
            data[:] = np.roll(image, 6 if t >= 5 and change == "translation" else 0, axis=1)
            if t >= 5 and change == "occlusion":
                data[:, :155] = 0
            return frame

        with patch("test_camera_parking_continuity.capture", sample):
            for t in range(7):
                bottom = .73 if t >= 5 and change == "base" else .72
                box = [.25, .36 if t < 5 else .31, .55, bottom]
                assert not await scene.feed(t, ("car", "car", box, .95), measured=True)
                if t == 4:
                    initial = scene.decisions[-1]["occupations"]["car"]
                if t == 5:
                    transition, = scene.decisions[-1]["vehicle_transitions"]
                    assert transition["reason"] == ("stationary_body" if change == "hatch" else "box_displaced")
            current = scene.decisions[-1]["occupations"]
            if change == "hatch":
                assert current["car"] == {**initial, "observed_seconds": 6}
            else:
                assert not current
    asyncio.run(scenario())


@pytest.mark.parametrize("departing", [True, False])
def test_departure_ends_the_selected_stop_but_an_occlusion_can_keep_its_grace(departing):
    async def scenario():
        scene = ObservedScene(optical=True)
        for tick, x in enumerate((.18, .31, .40, .40, .40, .40, .40)):
            result = await scene.feed(tick, vehicle(x), vehicle(.76, "other"), stable=True, measured=True)
        opened, = result
        activity = opened.payload["parking_activity"]
        assert activity["kind"] == "car_arrival"
        # A different car moving must not veto the selected car's observation gap.
        objects = [vehicle(.38)] if departing else []
        closed, = await scene.feed(7, *objects, vehicle(.7, "other"), stable=True, measured=True)
        assert closed.payload["parking_activity"]["occupancy_id"] == activity["occupancy_id"]
        assert closed.payload["parking_activity"]["reason"] == ("stop_ended" if departing else "unconfirmed")
        if departing:
            assert any(item["vehicle"] == "car" and item["reason"] == "box_displaced"
                       for item in scene.decisions[-1]["vehicle_transitions"])

    asyncio.run(scenario())


def test_external_turn_retains_a_short_vehicle_stop_but_not_person_time():
    async def scenario():
        scene = ObservedScene(optical=True)
        for i in range(5):
            result = await scene.feed(i / 2, vehicle(.4), person(.5), measured=True)
        opened, = result
        for i in range(9):
            result = await scene.feed(2.5 + i / 2, vehicle(.4, "next"), person(.5, "other"), epoch=1, measured=True)
        next_event, = result
        assert next_event.payload["event_id"] != opened.payload["event_id"]
        activity = next_event.payload["parking_activity"]
        assert activity["occupancy_id"] == opened.payload["parking_activity"]["occupancy_id"]
        assert activity["vehicle_observed_seconds"] == 6
        assert activity["observed_seconds"] == 4
    asyncio.run(scenario())


@pytest.mark.parametrize("motion, epoch, gap", [
    ("settling", 17, True), ("unknown", 17, True), ("moving", 17, False),
    ("settling", 18, False), ("unknown", None, False),
])
def test_status_gap_can_only_retain_the_existing_mapped_point(motion, epoch, gap):
    async def scenario():
        scene = ObservedScene(optical=True)
        for tick in range(7):
            await scene.feed(tick / 2, vehicle(), person(), measured=True, stable=True, epoch=17)
        original = scene.runtime.current
        assert original

        def sample(*args, **kwargs):
            frame = capture(*args, **kwargs)
            frame.payload["pan_tilt_zoom_state"].update(
                motion_epoch=epoch, geometry_safe=False, motion_state=motion)
            return frame

        with patch("test_camera_parking_continuity.capture", sample):
            # Without both live members only the pending point can survive the gap.
            objects = (vehicle(),) if gap else (vehicle(), person())
            closed, = await scene.feed(3.5, *objects, measured=True, stable=True, epoch=17)
        assert closed.payload["event_id"] == original.payload["event_id"]
        assert closed.payload["event_end"]["cause"] == "unknown"
        assert (closed.payload["parking_activity"]["reason"] == "ptz_status_gap") is gap
        assert not scene.runtime.current and not scene.decisions[-1]["selected"]
        assert scene.decisions[-1]["rejection_reason"] == "ptz_" + motion

    asyncio.run(scenario())


def test_person_at_a_returning_car_needs_fresh_presence_but_not_a_solo_arrival():
    async def scenario():
        scene = ObservedScene(optical=True)
        for tick in range(5):
            assert not await scene.feed(tick, vehicle(), measured=True)
        original = scene.decisions[-1]["occupations"]["car"]
        scene.runtime._interrupt("unverified_view")
        events = []
        for delta in (0, .8, 1.3, 1.9, 2.4, 3.2, 4.1):
            result = await scene.feed(10 + delta, vehicle(), person(), measured=True)
            if delta < 2:
                assert not result
            events.extend(result)
        assert events[0].payload["parking_activity"]["observed_seconds"] == pytest.approx(2.4)
        assert {event.payload["event_type"] for event in events} == {"person_near_car.front"}
        assert len({event.payload["event_id"] for event in events}) == 1
        for event in events:
            activity = event.payload["parking_activity"]
            assert activity["occupancy_id"] == original["occupancy_id"]
            assert activity["vehicle_observed_seconds"] == pytest.approx(4 + activity["observed_seconds"])
            assert activity["resumptions"] == 1
        assert scene.decisions[-1]["occupations"]["car"]["observed_seconds"] == pytest.approx(8.1)
    asyncio.run(scenario())


def test_verified_turn_still_requires_full_vehicle_reconfirmation_with_same_track():
    async def scenario():
        scene = ObservedScene(optical=True)
        for tick in range(5):
            assert not await scene.feed(tick, vehicle(), measured=True)
        for i in range(9):
            result = await scene.feed(6 + i / 2, vehicle(), person(), measured=True, epoch=1)
            if i < 8:
                assert not result
        assert len(result) == 1 and result[0].payload["parking_activity"]["observed_seconds"] == 4
    asyncio.run(scenario())


@pytest.mark.parametrize("case", ["retry", "uncertain_again", "ambiguous", "changed_track", "vacant", "gap"])
def test_one_uncertain_inventory_frame_never_counts_towards_reconfirmation(case):
    async def scenario():
        scene = ObservedScene(optical=True)
        for tick in range(5):
            assert not await scene.feed(tick, vehicle(), measured=True)
        before = scene.decisions[-1]["occupations"]["car"]
        localize = scene.runtime._localize

        async def uncertain(*args):
            located, failure = await localize(*args)
            return dict(located, validation_p95_pixels=20), failure
        with patch.object(scene.runtime, "_localize", side_effect=uncertain):
            assert not await scene.feed(10, vehicle(), measured=True)
            if case == "uncertain_again":
                assert not await scene.feed(10.5, vehicle(), measured=True)
        if case == "gap":
            scene.runtime._interrupt("unverified_view")
        if case == "vacant":
            assert not await scene.feed(10.5, vehicle(.72, "other"), measured=True)
        if case == "ambiguous":
            assert not await scene.feed(10.5, vehicle(), vehicle(.201, "nearby"), measured=True)
        name = "another" if case == "changed_track" else "car"
        for tick in range(11, 16):
            assert not await scene.feed(tick, vehicle(.20, name), measured=True)
            if case == "retry" and tick < 15:
                assert not scene.decisions[-1]["occupations"]
        after = scene.decisions[-1]["occupations"][name]
        if case == "retry":
            assert after == {**before, "observed_seconds": 8, "resumptions": 1}
        else:
            assert before["occupancy_id"] != after["occupancy_id"]
    asyncio.run(scenario())
