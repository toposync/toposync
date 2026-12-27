"""Reacquire a held parking event without lending its evidence to another person."""

import asyncio
from dataclasses import replace
from types import SimpleNamespace
from unittest.mock import patch

import pytest

from toposync.runtime.pipelines.runtime import Lifecycle
from toposync_ext_cameras.pipelines import parking_activity

from test_camera_parking_activity import Scene, capture, person, vehicle
from test_camera_parking_continuity import ObservedScene


class FocusScene(ObservedScene):
    def __init__(self, *, separation=.025):
        super().__init__(optical=True, separation=separation)
        self.focus = None
        self.services.register("cameras.panorama.optical_focus_state", self.state)

    def state(self, camera_id, source_id):
        assert (camera_id, source_id) == ("one", "wide")
        return self.focus

    async def remember(self, **kwargs):
        proof = await super().remember(**kwargs)
        return {**proof, "observation_id": str(kwargs["packet"].payload["capture_evidence"]["sequence"])}

    async def start(self, *, with_person=False):
        if with_person:
            for tick in range(5):
                events = await self.feed(tick / 2, vehicle(.4), person(.5), measured=True)
        else:
            for tick, x in enumerate([.18, .31, .4, .4, .4, .4, .4]):
                events = await self.feed(tick, vehicle(x), measured=True)
        event, = events
        assert event.lifecycle == Lifecycle.OPEN
        self.focus = dict(phase="moving", event_focus_id="visit", event_id=event.payload["event_id"],
                          subject_id=event.payload["event_id"],
                          occupancy_id=event.payload["parking_activity"]["occupancy_id"])
        return event


@pytest.mark.parametrize("separation", [None, .025])
def test_focus_updates_the_original_arrival_from_fresh_observations_only(separation):
    async def scenario():
        scene = FocusScene(separation=separation)
        opened = await scene.start()
        original = opened.payload["parking_activity"]
        assert not await scene.feed(7, vehicle(.1), epoch=1, measured=True)
        assert not await scene.runtime.on_idle(None)
        assert not scene.runtime.scene.stops
        scene.focus["phase"] = "holding"
        scene.optical_recording = False
        for tick in range(9, 14):
            assert not await scene.feed(tick, vehicle(.4, "next"), epoch=2, measured=True)
        assert scene.decisions[-1]["selected"] == "next"
        scene.optical_recording = True
        for tick in (14, 15):
            updated, = await scene.feed(tick, vehicle(.4, "next"), epoch=2, measured=True)
            activity = updated.payload["parking_activity"]
            assert updated.lifecycle == Lifecycle.UPDATE
            assert updated.payload["event_id"] == opened.payload["event_id"]
            assert activity["occupancy_id"] == original["occupancy_id"]
            assert activity["resumptions"] == 1
            assert activity["expires_at"] == original["expires_at"] == 602
            assert activity["observed_seconds"] == 4 + tick - 9
            assert activity["optical_observation"]["subject_id"] == "next"
            assert activity["optical_observation"]["observation_id"] != original["optical_observation"]["observation_id"]
        scene.focus["phase"] = "returning"
        assert not await scene.feed(16, vehicle(.4), epoch=3, measured=True)
        scene.focus = None
        closed, = await scene.runtime.on_idle(None)
        assert closed.lifecycle == Lifecycle.CLOSE
        assert closed.payload["parking_activity"]["reason"] == "visit_finished"
        assert closed.payload["event_end"] == {"event_id": opened.payload["event_id"], "cause": "unknown",
                                              "unobserved_seconds": 0}
        assert not await scene.runtime.on_idle(None)
        for tick in range(17, 23):
            assert not await scene.feed(tick, vehicle(.4), epoch=4, measured=True)
        assert scene.decisions[-1]["occupations"]["car"]["occupancy_id"] == original["occupancy_id"]
    asyncio.run(scenario())


def test_first_view_without_support_cannot_consume_a_calibrated_reunion():
    async def scenario():
        scene = FocusScene()
        opened = await scene.start()
        assert not await scene.runtime.on_idle(None)
        scene.focus["phase"] = "holding"
        scene.unavailable["next"] = "local_support_missing"
        assert not await scene.feed(8, vehicle(.4, "next"), epoch=2, measured=True)
        scene.unavailable.clear()
        for tick in range(9, 13):
            assert not await scene.feed(tick, vehicle(.4, "next"), epoch=2, measured=True)
        updated, = await scene.feed(13, vehicle(.4, "next"), epoch=2, measured=True)
        assert updated.lifecycle == Lifecycle.UPDATE
        assert updated.payload["event_id"] == opened.payload["event_id"]
        assert updated.payload["parking_activity"]["observed_seconds"] == 8
    asyncio.run(scenario())


@pytest.mark.parametrize("failure", ["previous_proof", "focus_ended", "other_subject", "expired_capture"])
def test_reunion_rechecks_proof_and_focus_after_recording(failure):
    async def scenario():
        scene = FocusScene()
        opened = await scene.start()
        assert not await scene.runtime.on_idle(None)
        scene.focus["phase"] = "holding"
        for tick in range(9, 13):
            assert not await scene.feed(tick, vehicle(.4, "next"), epoch=2, measured=True)

        async def broken(**kwargs):
            proof = await scene.remember(**kwargs)
            if failure == "focus_ended":
                scene.focus = None
            if failure == "previous_proof":
                return opened.payload["parking_activity"]["optical_observation"]
            if failure == "other_subject":
                proof["subject_id"] = "other"
            if failure == "expired_capture":
                kwargs["packet"].payload["capture_evidence"]["published_at"] -= 3
                proof["published_at"] -= 3
            return proof

        scene.services.register("cameras.visual_region.remember_parking", broken)
        result = await scene.feed(13, vehicle(.4, "next"), epoch=2, measured=True)
        if failure == "focus_ended":
            closed, = result
            assert closed.lifecycle == Lifecycle.CLOSE
        else:
            assert not result
            assert scene.runtime.current.payload["parking_activity"]["observed_seconds"] == 4
        assert "optical_frame" not in scene.decisions[-1]
    asyncio.run(scenario())


@pytest.mark.parametrize("people", [["person"], ["other"], ["person", "other"]])
def test_short_person_stop_keeps_car_and_distinguishes_people(people):
    async def scenario():
        scene = FocusScene()
        opened = await scene.start(with_person=True)
        original = opened.payload["parking_activity"]
        assert original["observed_seconds"] == 2
        assert not await scene.feed(3, vehicle(.4), epoch=1)
        scene.focus["phase"] = "holding"
        targets = [person(.5, key) for key in people]
        for i in range(9):
            result = await scene.feed(5 + i / 2, vehicle(.4, "after"), *targets, epoch=2)
            if i < 8:
                assert result == []
        if people == ["person"]:
            updated, = result
            assert updated.lifecycle == Lifecycle.UPDATE and updated.payload["event_id"] == opened.payload["event_id"]
            assert updated.payload["parking_activity"]["observed_seconds"] == 6
        else:
            closed, updated = result
            assert (closed.lifecycle, updated.lifecycle) == (Lifecycle.CLOSE, Lifecycle.OPEN)
            assert closed.payload["event_end"]["cause"] == "unknown"
            assert updated.payload["event_id"] != opened.payload["event_id"]
            assert updated.payload["parking_activity"]["observed_seconds"] == 4
        assert updated.payload["parking_activity"]["occupancy_id"] == original["occupancy_id"]
        assert updated.payload["parking_activity"]["vehicle_observed_seconds"] == 6
    asyncio.run(scenario())


def test_better_winner_is_emitted_while_the_camera_holds_its_first_target():
    async def scenario():
        scene = FocusScene()
        opened = await scene.start()
        assert not await scene.runtime.on_idle(None)
        scene.focus["phase"] = "holding"
        for i in range(5):
            result = await scene.feed(7 + i / 2, vehicle(.2, "better"), person(.3), epoch=2)
        closed, better = result
        assert closed.lifecycle == Lifecycle.CLOSE and closed.payload["event_id"] == opened.payload["event_id"]
        assert closed.payload["parking_activity"]["reason"] == "superseded"
        assert better.lifecycle == Lifecycle.OPEN and better.payload["event_type"] == "person_near_car.front"
        assert better.payload["parking_activity"]["observed_seconds"] == 2
    asyncio.run(scenario())


@pytest.mark.parametrize("finish", ["expired", "ended", "foreign", "other_session"])
def test_stale_or_missing_focus_cannot_extend_a_reunion(monkeypatch, finish):
    async def scenario():
        scene = FocusScene()
        opened = await scene.start()
        clock = 100
        monkeypatch.setattr(parking_activity, "time", SimpleNamespace(monotonic=lambda: clock))
        assert not await scene.runtime.on_idle(None)
        scene.focus["phase"] = "holding"
        assert not await scene.runtime.on_idle(None)
        clock += 11
        assert not await scene.runtime.on_idle(None)
        if finish == "expired":
            clock += 1
        elif finish == "ended":
            scene.focus = None
        elif finish == "other_session":
            scene.focus["event_focus_id"] = "another"
        else:
            scene.focus["occupancy_id"] = "foreign"
        closed, = await scene.runtime.on_idle(None)
        assert closed.payload["event_end"]["cause"] == "unknown"
        assert closed.payload["event_id"] == opened.payload["event_id"]
        assert closed.payload["parking_activity"]["observed_seconds"] == 4
        assert not await scene.runtime.on_idle(None)
    asyncio.run(scenario())


@pytest.mark.parametrize("role,cause,seconds,expected", [
    ("person", "border", 3., ("border", 3.)), ("person", "interior", 5., ("interior", 5.)),
    ("vehicle", "border", 3., ("unknown", 0.)), ("person", "border", -1., ("unknown", 0.)),
    ("person", "invalid", 2., ("unknown", 0.)), ("person", "interior", float("nan"), ("unknown", 0.)),
])
def test_member_close_carries_only_verified_selected_member_loss(role, cause, seconds, expected):
    async def scenario():
        scene = Scene()
        for i in range(5):
            events = await scene.feed(i / 2, vehicle(), person())
        opened, = events
        member = next(item for item in opened.payload["parking_activity"]["members"] if item["role"] == role)
        reason = {"event_id": member["event_id"], "cause": cause, "unobserved_seconds": seconds}
        packet = replace(opened, lifecycle=Lifecycle.CLOSE, payload={**opened.payload, "event_id": member["event_id"],
                        "tracklet_id": member["tracklet_id"], "event_end": reason})
        closed, = await scene.runtime.process_packet(packet, None)
        assert closed.payload["event_end"] == {"event_id": opened.payload["event_id"], "cause": expected[0],
                                              "unobserved_seconds": expected[1]}
    asyncio.run(scenario())


@pytest.mark.parametrize("x,changed,expected", [(.3, False, "interior"), (.05, False, "border"), (.3, True, "unknown")])
def test_absence_before_tracker_timeout_requires_a_new_image_in_the_same_view(x, changed, expected):
    async def scenario():
        scene = Scene()
        for tick in range(6):
            results = await scene.feed(tick / 2, vehicle(.2 if x == .3 else .12), *([person(x)] if tick < 5 else []),
                                       stable=True, epoch=int(changed and tick == 5))
        closed, = results
        assert closed.lifecycle == Lifecycle.CLOSE
        assert closed.payload["event_end"]["cause"] == expected
        assert closed.payload["event_end"]["unobserved_seconds"] == (0 if changed else .5)
    asyncio.run(scenario())


def gap_frame(t, *objects, **kwargs):
    packet = capture(t, *objects, **kwargs)
    packet.payload["pan_tilt_zoom_state"].update(
        motion_state="unknown" if t == 5.5 else "settling", geometry_safe=False)
    return packet


async def visible_pair(scene, t, *objects, **options):
    return await scene.feed(t, *(objects or (vehicle(), person())), measured=True, stable=True, **options)


async def interrupted_pair(*, short_stop=False):
    scene = FocusScene()
    for tick in range(4 if short_stop else 0, 11):
        await visible_pair(scene, tick / 2)
    original = scene.runtime.current.payload
    assert original["parking_activity"]["observed_seconds"] == (3 if short_stop else 5)
    with patch("test_camera_parking_continuity.capture", gap_frame):
        for tick in range(11, 17):
            assert not await visible_pair(scene, tick / 2)
            assert scene.decisions[-1]["selected"] is None
            assert not scene.runtime.scene.people
            assert scene.decisions[-1]["pair_reacquisition"] == "waiting"
            assert not await scene.runtime.on_idle(None)
    return scene, original


@pytest.mark.parametrize("case", ["same", "no_proof", "another_gap", "short_stop"])
def test_status_gap_requires_fresh_proof_and_does_not_add_presence(case):
    async def scenario():
        scene, original = await interrupted_pair(short_stop=case == "short_stop")
        scene.optical_recording = case != "no_proof"
        for tick in range(17, 21):
            assert not await visible_pair(scene, tick / 2)
        if case == "no_proof":
            assert not await visible_pair(scene, 10.5)
            scene.optical_recording = True
        if case == "another_gap":
            with patch("test_camera_parking_continuity.capture", gap_frame):
                assert not await visible_pair(scene, 10.5)
            for tick in range(22, 26):
                assert not await visible_pair(scene, tick / 2)
        if case == "short_stop":
            # A previously unconfirmed vehicle still needs the full four seconds.
            for tick in range(21, 25):
                assert not await visible_pair(scene, tick / 2)
        resumed = {"another_gap": 13., "no_proof": 11., "short_stop": 12.5}.get(case, 10.5)
        updated, = await visible_pair(scene, resumed)
        assert updated.lifecycle == Lifecycle.UPDATE
        assert updated.payload["event_id"] == original["event_id"]
        activity = updated.payload["parking_activity"]
        assert activity["occupancy_id"] == original["parking_activity"]["occupancy_id"]
        assert activity["observed_seconds"] == (7.5 if case == "no_proof" else 7.)
        assert activity["optical_observation"] != original["parking_activity"]["optical_observation"]
        assert scene.decisions[-1]["pair_reacquisition"] == "confirmed"
    asyncio.run(scenario())


@pytest.mark.parametrize("case", ["other_person", "other_car", "moving", "epoch", "rotation",
                                  "restart", "missing", "timeout", "idle", "frame_gap"])
def test_status_gap_cannot_extend_past_a_change_or_the_original_deadline(case):
    async def scenario():
        scene, original = await interrupted_pair()
        if case == "idle":
            with patch.object(parking_activity, "time", SimpleNamespace(monotonic=lambda: scene.runtime.reacquire_until + 1)):
                closed, = await scene.runtime.on_idle(None)
        elif case == "frame_gap":
            closed, = await visible_pair(scene, 8 + scene.runtime.config.evidence_timeout_seconds + .3)
            assert closed.payload["parking_activity"]["reason"] == "evidence_gap"
        elif case == "timeout":
            with patch("test_camera_parking_continuity.capture", gap_frame):
                for tick in range(17, 34):
                    assert not await visible_pair(scene, tick / 2)
                closed, = await visible_pair(scene, 17)
        else:
            objects = [vehicle(.4, "second") if case == "other_car" else vehicle()]
            if case != "missing":
                objects.append(person(.5, "another") if case == "other_person" else person())

            def next_frame(*args, **kwargs):
                packet = capture(*args, **kwargs)
                if case == "moving":
                    packet.payload["pan_tilt_zoom_state"].update(motion_state="moving", geometry_safe=False)
                return packet

            with patch("test_camera_parking_continuity.capture", next_frame):
                closed, = await visible_pair(scene, 8.5, *objects, yaw=.15 if case == "rotation" else 0,
                                             epoch=int(case == "epoch"), generation=int(case == "restart"))
        assert closed.lifecycle == Lifecycle.CLOSE and closed.payload["event_id"] == original["event_id"]
        assert scene.runtime.current is None
    asyncio.run(scenario())


def test_owned_move_takes_over_a_pending_status_gap_without_double_counting():
    async def scenario():
        scene, original = await interrupted_pair()
        scene.focus = dict(event_id=original["event_id"], subject_id=original["event_id"],
                           occupancy_id=original["parking_activity"]["occupancy_id"],
                           event_focus_id="ours", phase="moving")
        assert not await visible_pair(scene, 8.5, epoch=1)
        assert scene.runtime.pending_close and scene.runtime.reacquire_until is None
        scene.focus["phase"] = "holding"
        for tick in range(18, 26):
            assert not await visible_pair(scene, tick / 2, epoch=2)
        updated, = await visible_pair(scene, 13., epoch=2)
        assert updated.lifecycle == Lifecycle.UPDATE
        assert updated.payload["event_id"] == original["event_id"]
        assert updated.payload["parking_activity"]["observed_seconds"] == 9
    asyncio.run(scenario())
