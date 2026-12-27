"""Observed stops, spatial authorization and re-identification are separate decisions."""

import asyncio
from dataclasses import replace
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

import numpy as np
import pytest

from toposync.runtime.pipelines.execution import PipelineRuntimeDependencies
from toposync.runtime.pipelines.runtime import Lifecycle
from toposync_ext_cameras.pipelines.parking_activity import ParkingActivityConfig, ParkingActivityRuntime
from toposync_ext_cameras.processing.parking_activity import Position
from toposync_ext_cameras.processing.visual_region import evaluate_mapped_bases

from test_camera_parking_activity import Scene, capture, config, person, vehicle


class ObservedScene(Scene):
    """Drive the real tracking assembler and operator with controlled optical measurements."""

    def __init__(self, *, optical=False, separation=None):
        super().__init__()
        settings = config()
        self.optical = optical
        if optical:
            settings.update(optical_point=True, composition_id="")
            for area in settings["areas"]:
                area["maximum_base_angle_radians"] = separation
        self.runtime = ParkingActivityRuntime(settings, PipelineRuntimeDependencies(services=self.services))
        self.services.register("cameras.visual_region.localize_parking", self.localize)
        self.services.register("cameras.visual_region.remember_parking", self.remember)
        self.decisions = []
        self.membership = {}
        self.unavailable = {}
        self.angular_error = .001
        self.optical_recording = True
        self.localizations = 0
        self.context = SimpleNamespace(emit=AsyncMock(side_effect=self.observe))

    async def observe(self, packet, port):
        assert port == "observations"
        self.decisions.append(packet.payload["parking_decision"])

    async def localize(self, **kwargs):
        self.localizations += 1
        return self.located

    async def remember(self, *, packet, config, located, geometry, bases, decisions, pipeline_id):
        if not self.optical_recording:
            raise ValueError("unavailable")
        assert not packet.payload.get("mapping") and "world_anchor" not in packet.payload
        assert located["capture_evidence"] == geometry["capture_evidence"] == packet.payload["capture_evidence"]
        assert set(bases) == set(decisions)
        return {"observation_id": "proof", "area_id": packet.payload["area_id"],
                "occupancy_id": packet.payload["parking_activity"]["occupancy_id"],
                "subject_id": packet.payload["tracklet_id"],
                "subject_category": packet.payload["subject"]["category"],
                "published_at": located["capture_evidence"]["published_at"]}

    async def evaluate(self, *, bases, previous, diagnostics, **kwargs):
        decisions, visible = await super().evaluate(bases=bases, previous=previous)
        for key, result in decisions.items():
            if key in self.unavailable:
                decisions[key] = None
                diagnostics[key] = self.unavailable[key]
            else:
                result.update(error_radians=self.angular_error, membership=self.membership.get(key, result["membership"]))
        return decisions, visible

    async def feed(self, t, *objects, yaw=0, measured=False, **options):
        frame = capture(t, *objects, **options)
        if self.optical:
            mapping = frame.payload.pop("mapping")
            self.located = dict(mapping["visual_localization"], motion_epoch=mapping["motion_epoch"],
                                validation_matches=23, inlier_fraction=.74)
            if yaw:
                cosine, sine = np.cos(yaw), np.sin(yaw)
                self.located["rotation_matrix"] = [[cosine, 0, sine], [0, 1, 0], [-sine, 0, cosine]]
            for item in frame.payload["vision"]["tracks"]:
                if measured:
                    left, top, right, bottom = item["bbox01"]
                    center = (left + right) / 2
                    item["metadata"]["source_shape"] = {
                        "capture_evidence": frame.payload["capture_evidence"],
                        "polygon01": [[left, top], [right, top], [right, bottom], [left, bottom]],
                        "center01": [center, (top + bottom) / 2], "base01": [center, bottom],
                    }
                item.pop("world_anchor", None)
                item["metadata"].pop("world_projection", None)
        events = []
        for packet in await self.tracker.process_packet(frame, None):
            events.extend(await self.runtime.process_packet(packet, self.context))
        return events


def test_pair_is_observed_before_area_assignment_without_pretending_the_street_is_verified():
    async def scenario():
        scene = ObservedScene()
        scene.unavailable["car"] = "local_support_missing"
        for i in range(6):
            assert not await scene.feed(i / 2, vehicle(), person())
        candidate, = scene.decisions[-1]["candidates"]
        assert candidate["vehicle"] == "car" and candidate["person"] == "person"
        assert candidate["reason"] == "local_support_missing"
        assert np.allclose(candidate["vehicle_base01"], [.2, .66])
        assert candidate["local_support"] is None
        assert candidate["observed_seconds"] == 2.5 and not candidate["area_confirmed"]
        assert scene.decisions[-1]["selected"] is None
        scene.unavailable.clear()
        scene.membership["car"] = [False, False, False, True]
        street, = await scene.feed(3, vehicle(), person())
        assert street.payload["event_type"] == "person_near_car.street"
        scene.membership["car"] = [True, False, False, True]
        closed, front = await scene.feed(3.5, vehicle(), person())
        assert [closed.lifecycle, front.lifecycle] == [Lifecycle.CLOSE, Lifecycle.OPEN]
        assert street.payload["event_id"] == closed.payload["event_id"] != front.payload["event_id"]
        assert front.payload["event_type"] == "person_near_car.front"
        scene.membership["car"] = [None, False, False, True]
        suspended, = await scene.feed(4, vehicle(), person())
        assert suspended.lifecycle == Lifecycle.CLOSE
        assert suspended.payload["parking_activity"]["reason"] == "area_boundary"
        scene.membership["car"] = [False] * 4
        assert not await scene.feed(4.5, vehicle(), person())
        assert scene.decisions[-1]["areas"] == {"car": "area_excluded"}
        scene.membership.clear()
        resumed, = await scene.feed(5, vehicle(), person())
        assert resumed.payload["parking_activity"]["observed_seconds"] == 5
        assert all(event.payload["parking_activity"]["occupancy_id"] == candidate["occupancy_id"]
                   for event in [street, closed, front, suspended, resumed])
    asyncio.run(scenario())


def test_unknown_candidate_never_blocks_a_supported_vehicle_and_motion_restarts_the_stop():
    async def scenario():
        scene = ObservedScene()
        scene.unavailable["car"] = "coverage_missing"
        for i in range(5):
            events = await scene.feed(i / 2, vehicle(), person(), vehicle(.56, "other"), person(.66, "second"))
        assert events[0].payload["event_type"] == "person_near_car.north"
        assert scene.decisions[-1]["selected"] == "second"
        assert len(scene.decisions[-1]["candidates"]) == 2
        old = next(item for item in scene.decisions[-1]["candidates"] if item["person"] == "person")
        scene.unavailable.clear()
        for i in range(5):
            events = await scene.feed(2.5 + i / 2, vehicle(.36), person(.46))
        assert events[0].payload["parking_activity"]["occupancy_id"] != old["occupancy_id"]
        assert events[0].payload["parking_activity"]["stopped_at"] == 2.5
    asyncio.run(scenario())


def test_unsupported_maneuver_preserves_stop_origin_until_authorization_or_expiry():
    async def scenario():
        scene = ObservedScene()
        scene.runtime.config.arrival_seconds = 7
        scene.unavailable["car"] = "coverage_missing"
        for tick, x in enumerate([.18, .31, .4, .4, .4, .4, .4]):
            assert not await scene.feed(tick, vehicle(x))
        arrival, = scene.decisions[-1]["candidates"]
        assert arrival["kind"] == "car_arrival" and not arrival["area_confirmed"]
        scene.unavailable.clear()
        event, = await scene.feed(7, vehicle(.4))
        assert event.payload["parking_activity"]["stopped_at"] == 2
        assert event.payload["parking_activity"]["expires_at"] == 9
        await scene.feed(8, vehicle(.4))
        expired, = await scene.feed(9, vehicle(.4))
        assert expired.lifecycle == Lifecycle.CLOSE
    asyncio.run(scenario())


def test_projected_parking_base_requires_full_fallback_and_direct_pose():
    packet = capture(1, vehicle())
    geometry = packet.artifacts["main"].metadata["image_geometry"]
    located = dict(packet.payload["mapping"]["visual_localization"], status="localized",
                   parking_frame_id="frame", validation_matches=32, inlier_fraction=.9, support_pixels=[])
    mask = np.ones((240, 480), np.uint8)

    def check(fallback, **changes):
        decisions, _ = evaluate_mapped_bases([mask, fallback], mask, geometry, {**located, **changes},
                                             {"car": (.5, .5)}, {}, project_fallback=True)
        return decisions["car"]

    assert check(mask)["error_pixels"] == 32
    assert check(mask * 0) is None
    assert check(mask, continuity_only=True) is None
    assert check(mask, validation_matches=3) is None


def test_error_band_and_reason_distinguish_missing_support_from_coverage():
    packet = capture(1, vehicle())
    geometry = packet.artifacts["main"].metadata["image_geometry"]
    located = packet.payload["mapping"]["visual_localization"]
    mask = np.ones((240, 480), np.uint8)
    diagnostics = {}
    bases = {"car": (.2, .66)}
    valid, _ = evaluate_mapped_bases([mask], mask, geometry, located, bases, {}, diagnostics=diagnostics)
    assert 0 < valid["car"]["error_radians"] < .02 and not diagnostics
    uncovered, _ = evaluate_mapped_bases([mask], mask * 0, geometry, located, bases, {}, diagnostics=diagnostics)
    assert uncovered["car"] is None and diagnostics["car"] == "coverage_missing"
    located["support_pixels"].pop()
    unavailable, _ = evaluate_mapped_bases([mask], mask, geometry, located, bases, {}, diagnostics=diagnostics)
    assert unavailable["car"] is None and diagnostics["car"] == "local_support_missing"


def test_local_support_diagnostics_explain_rejections_without_changing_admission():
    packet = capture(1, vehicle())
    geometry = packet.artifacts["main"].metadata["image_geometry"]
    located = packet.payload["mapping"]["visual_localization"]
    mask = np.ones((240, 480), np.uint8)
    bases = {"inside": (.2, .66), "outside": (.02, .66), "far": (.5, .5)}
    support, reasons = {}, {}
    observed, _ = evaluate_mapped_bases([mask], mask, geometry, located, bases, {}, diagnostics=reasons,
                                        support_diagnostics=support)
    assert observed["inside"] and support["inside"]["matches"] == 5
    assert support["inside"]["nearest_source_pixels"] < support["inside"]["limit_source_pixels"]
    assert reasons == {"outside": "local_support_missing", "far": "local_support_missing"}
    assert support["outside"]["reason"] == "outside_hull" and support["outside"]["hull_gap_frame_pixels"] > 0
    assert support["far"]["reason"] == "nearest_too_far"
    assert support["far"]["nearest_source_pixels"] > support["far"]["limit_source_pixels"] == 36
    located["support_pixels"] = located["support_pixels"][:2]
    rejected, _ = evaluate_mapped_bases([mask], mask, geometry, located, bases, {}, support_diagnostics=support)
    assert not any(rejected.values())
    assert support["inside"] == {"matches": 2, "reason": "insufficient_matches"}


def test_angular_comparison_wraps_and_rejects_uncertainty_without_explicit_measurements():
    point = Position(0, (.999, .5), 1, None, "region", .002, .020)
    other = replace(point, base=(.001, .5))
    assert point.matches(other) and other.matches(point)
    assert not point.matches(replace(other, area_revision="changed"))
    assert not point.matches(replace(other, area=1))
    assert not point.matches(replace(other, error_radians=.01))
    assert not point.matches(replace(other, maximum_base_angle_radians=None))
    with pytest.raises(ValueError):
        ParkingActivityConfig.model_validate({**config(), "optical_point": True})


@pytest.mark.parametrize("mode", ["supported", "unmeasured", "uncertain", "ambiguous"])
def test_angular_recovery_only_for_unique_revalidated_stops(mode):
    async def scenario():
        scene = ObservedScene(optical=True, separation=None if mode == "unmeasured" else .025)
        for tick, x in enumerate([.18, .31, .4, .4, .4, .4, .4]):
            events = await scene.feed(tick, vehicle(x))
        previous, = events
        assert previous.payload["parking_activity"]["optical_observation"]["observation_id"] == "proof"
        assert "panorama_id" not in previous.payload["parking_activity"]
        scene.angular_error = .02 if mode == "uncertain" else .001
        other = [vehicle(.402, "other")] if mode == "ambiguous" else []
        for tick in range(7, 12):
            events = await scene.feed(tick, vehicle(.401, "reacquired"), *other, epoch=1)
            if tick == 7:
                assert [item.lifecycle for item in events] == [Lifecycle.CLOSE]
            elif mode == "supported" and tick == 11:
                assert events[0].payload["parking_activity"]["occupancy_id"] == previous.payload["parking_activity"]["occupancy_id"]
                assert events[0].payload["parking_activity"]["observed_seconds"] == 8
            else:
                assert not events
        assert scene.localizations == 12
    asyncio.run(scenario())


def test_missing_optical_record_preserves_original_event_without_any_command_target():
    async def scenario():
        scene = ObservedScene(optical=True)
        scene.optical_recording = False
        for i in range(5):
            events = await scene.feed(i / 2, vehicle(), person())
        opened, = events
        assert opened.payload["parking_activity"]["reason"] == "optical_observation_unavailable"
        assert "optical_observation" not in opened.payload["parking_activity"]
        assert "world_anchor" not in opened.payload and "mapping" not in opened.payload
        assert "main" in opened.artifacts and opened.payload["subject"]["category"] == "person"
    asyncio.run(scenario())


@pytest.mark.parametrize("x, delay, windows", [(.3, 10, [12, 30, 60, 120]), (.3, 26, [30, 60, 120]),
                                               (.3, 42, [60, 120]), (.3, 81, [120]), (.3, 121, []), (.03, 10, [])])
def test_reappearance_windows_are_diagnostic_only(x, delay, windows):
    async def scenario():
        scene = ObservedScene()
        car = vehicle(.2 if x == .3 else .12)
        for i in range(5):
            events = await scene.feed(i / 2, car, person(x))
        assert events[0].lifecycle == Lifecycle.OPEN
        for i in range(1, delay):
            events = await scene.feed(2 + i, car)
            if i == 1:
                assert events[0].lifecycle == Lifecycle.CLOSE
            else:
                assert not events
        assert not await scene.feed(2 + delay, car, person(x))
        returns = scene.decisions[-1]["reappearances"]
        assert (returns[0]["matching_windows"] if returns else []) == windows
        for i in range(1, 5):
            events = await scene.feed(2 + delay + i / 2, car, person(x))
        assert events[0].payload["parking_activity"]["observed_seconds"] == 2
    asyncio.run(scenario())


def test_optical_reservation_may_start_while_frame_localization_is_pending():
    class ReservingScene(ObservedScene):
        reserved = False
        begin = False

        async def localize(self, **kwargs):
            if self.begin:
                self.begin = False
                self.reserved = True
                raise ValueError("panorama_visual_localization_failed")
            return await super().localize(**kwargs)

    async def scenario():
        scene = ReservingScene(optical=True)
        scene.services.register("cameras.panorama.optical_visit_active", lambda **kwargs: scene.reserved)
        for i in range(5):
            events = await scene.feed(i / 2, vehicle(), person())
        opened, = events
        prior_window = scene.runtime.continuity_id
        scene.begin = True
        assert not await scene.feed(2.5, vehicle(), person())
        assert prior_window != scene.runtime.continuity_id
        paused_window = scene.runtime.continuity_id
        assert not await scene.runtime.on_idle(None)
        assert paused_window == scene.runtime.continuity_id
        assert not scene.runtime.scene.people
        scene.reserved = False
        closed, = await scene.feed(3, vehicle(), person())
        assert closed.lifecycle == Lifecycle.CLOSE and closed.payload["event_id"] == opened.payload["event_id"]
        assert closed.payload["parking_activity"]["observed_seconds"] == 2
        assert not await scene.runtime.on_idle(None)
    asyncio.run(scenario())


@pytest.mark.parametrize(("state", "expected"), [
    ({"move_status": "moving"}, "ptz_moving"),
    ({"geometry_safe": False, "motion_state": "settling"}, "ptz_settling"),
    ({"geometry_safe": False, "motion_state": "unknown"}, "ptz_unknown"),
    ({"geometry_safe": False, "motion_state": "other"}, "ptz_geometry_unsafe"),
])
def test_unsafe_camera_view_reports_the_control_gate_before_localization(state, expected):
    async def scenario():
        scene = ObservedScene(optical=True)
        frame = capture(1, vehicle())
        frame.payload["pan_tilt_zoom_state"] = state
        for packet in await scene.tracker.process_packet(frame, None):
            assert not await scene.runtime.process_packet(packet, scene.context)
        decision, = scene.decisions
        assert decision["rejection_reason"] == expected
        assert not decision["candidates"] and scene.localizations == 0
    asyncio.run(scenario())


def test_optical_guard_window_forgets_skipped_frames_and_gaps_without_restarting_on_a_verified_turn():
    class RecordingScene(ObservedScene):
        async def localize(self, *, continuity_id, evidence_timeout_seconds, **kwargs):
            self.windows.append((continuity_id, evidence_timeout_seconds))
            return await super().localize(**kwargs)

    async def scenario():
        scene = RecordingScene(optical=True)
        scene.windows = []
        scene.runtime.config.evidence_timeout_seconds = .75
        for t in (0, .5):
            assert not await scene.feed(t, vehicle())
        first, second = scene.windows
        assert first == second and second[1] == .75
        # The movement flag prevents this frame from reaching the localizer.
        frame = capture(.6, vehicle())
        frame.payload["pan_tilt_zoom_state"] = {"move_status": "moving"}
        for packet in await scene.tracker.process_packet(frame, None):
            assert not await scene.runtime.process_packet(packet, scene.context)
        assert len(scene.windows) == 2
        assert not await scene.feed(1, vehicle())
        changed = scene.windows[-1]
        assert changed != second
        assert not await scene.feed(2, vehicle())
        after_gap = scene.windows[-1]
        assert after_gap != changed
        for t in (2.5, 3):
            assert not await scene.feed(t, vehicle(), epoch=1)
        assert scene.windows[-2:] == [after_gap, after_gap]
    asyncio.run(scenario())


def test_visual_view_change_is_reported_even_when_motion_epoch_stays_still():
    async def scenario():
        scene = ObservedScene(optical=True)
        for tick, yaw, epoch in [(0, 0, 0), (1, .002, 0), (2, .12, 0), (3, .12, 0), (4, .12, 1)]:
            assert not await scene.feed(tick, vehicle(), measured=True, yaw=yaw, epoch=epoch)
        assert [decision.get("view_change") for decision in scene.decisions] == [
            None, None,
            {"orientation_changed": True, "motion_epoch_changed": False},
            None,
            {"orientation_changed": False, "motion_epoch_changed": True},
        ]
        assert not await scene.feed(5, vehicle(), measured=True, generation=1, epoch=2)
        assert "view_change" not in scene.decisions[-1]
    asyncio.run(scenario())


def test_parked_cars_follow_panorama_instead_of_swapped_tracker_numbers():
    async def scenario():
        scene = ObservedScene(optical=True)
        scene.unavailable.update(left="local_support_missing", right="local_support_missing")
        for tick in range(5):
            assert not await scene.feed(tick, vehicle(.4, "left"), vehicle(.65, "right"), measured=True)
        original = scene.decisions[-1]["occupations"]
        # Both cars move about 10% of the frame to the left when the camera pans right.
        for tick in range(20, 25):
            assert not await scene.feed(tick, vehicle(.295, "right"), vehicle(.548, "left"),
                                        yaw=.12, epoch=1, measured=True)
            if tick < 24:
                assert scene.decisions[-1]["occupations"] == {}
        returned = scene.decisions[-1]["occupations"]
        for old, new in (("left", "right"), ("right", "left")):
            assert returned[new] == {**original[old], "observed_seconds": 8, "resumptions": 1}
        # A parked vehicle may have no event candidate after the move.
        # Join its new box to the recovered occupancy in this exact frame.
        current = scene.decisions[-1]["observed_subjects"]
        for key, category, box, score in (vehicle(.295, "right"), vehicle(.548, "left")):
            assert current[key]["category"] == category
            assert current[key]["confidence"] == pytest.approx(score)
            assert np.allclose(current[key]["bbox01"], box)
        assert not scene.runtime.scene.retained
        assert scene.decisions[-1]["selected"] is None
    asyncio.run(scenario())


@pytest.mark.parametrize(("failure", "expected"), [
    ("panorama_visual_localization_failed", "panorama_visual_localization_failed"),
    ("capture_expired", "capture_expired"),
    ("visual_region_busy", "visual_region_busy"),
    ("source_panorama_changed", "source_or_map_changed"),
    ("private exception details", "unverified_view"),
])
def test_failed_localization_reports_one_safe_observation_per_frame(failure, expected):
    async def scenario():
        scene = ObservedScene(optical=True)
        cars = (vehicle(.2, "first"), vehicle(.7, "second"))
        for tick in range(5):
            await scene.feed(tick, *cars, measured=True)
        assert scene.decisions[-1]["occupations"]
        scene.decisions.clear()
        with patch.object(scene.services, "call", side_effect=ValueError(failure)):
            assert not await scene.feed(5, *cars, measured=True)
        rejected, = scene.decisions
        assert rejected["rejection_reason"] == expected
        assert rejected["evidence_age_seconds"] >= 0
        assert not rejected["occupations"] and not rejected["candidates"]
        assert rejected["selected"] is None and "optical_frame" not in rejected
        await scene.feed(6, *cars, measured=True)
        assert "rejection_reason" not in scene.decisions[-1]
    asyncio.run(scenario())


@pytest.mark.parametrize("case", [
    "generation", "expired", "vacant", "missing_measurement", "different_car", "two_before",
    "two_after", "incompatible_size", "calibration_veto", "lost_map", "other_source",
])
def test_inventory_continuity_needs_unique_current_evidence(case):
    async def scenario():
        scene = ObservedScene(optical=True, separation=.02 if case == "calibration_veto" else None)
        if case == "calibration_veto":
            scene.angular_error = .03
        previous = [vehicle(.4, "first")]
        if case == "two_before":
            previous.append(vehicle(.405, "second"))
        for tick in range(5):
            assert not await scene.feed(tick, *previous, measured=True)
        originals = {item["occupancy_id"] for item in scene.decisions[-1]["occupations"].values()}
        if case == "vacant":
            await scene.feed(5, vehicle(.7, "another"), measured=True, epoch=1)
        if case == "lost_map":
            scene.runtime._interrupt("source_or_map_changed", same_map=False)
        if case == "other_source":
            scene.runtime.scope = (*scene.runtime.scope[:2], "another", *scene.runtime.scope[3:])
        current = [vehicle(.75 if case == "different_car" else .4, "now")]
        if case == "two_after":
            current.append(vehicle(.405, "other"))
        if case == "incompatible_size":
            current = [("now", "car", [.365, .54, .435, .66], .9)]
        for tick in range(5):
            assert not await scene.feed((125 if case == "expired" else 10) + tick, *current,
                                        measured=case != "missing_measurement", generation=1, epoch=2)
        result = scene.decisions[-1]["occupations"]
        assert len(result) == len(current)
        for item in result.values():
            assert (item["occupancy_id"] in originals) == (case == "generation")
            assert item["observed_seconds"] == (8 if case == "generation" else 4)
    asyncio.run(scenario())


def test_optical_diagnostics_distinguish_the_person_base_from_the_selected_car():
    async def scenario():
        scene = ObservedScene(optical=True)
        scene.membership["person"] = [None, False, False, None]
        for tick in range(6):
            await scene.feed(tick * .5, vehicle(), person(), measured=True)
        decision = scene.decisions[-1]
        assert decision["selected"] == "person"
        assert decision["candidates"][0]["area_id"] == "front"
        frame = decision["optical_frame"]
        assert np.allclose(frame["subject_base01"], [.30, .67])
        assert np.allclose(frame["subject_base_panorama01"], [.30, .67])
        assert frame["subject_error_pixels"] == 1
        assert frame["subject_membership"] == {"front": None, "south": False, "north": False, "street": None}
        await scene.feed(3, vehicle(.4), measured=True)
        transition, = scene.decisions[-1]["vehicle_transitions"]
        assert np.allclose(transition["bbox01"], vehicle(.4)[2])
        assert np.allclose(transition["base01"], [.4, .66])
        assert not scene.decisions[-1]["selected"]
    asyncio.run(scenario())


def test_approximate_recovery_keeps_vehicle_time_without_reopening_an_arrival():
    async def scenario():
        scene = ObservedScene(optical=True)
        for tick, x in enumerate([.18, .31, .4, .4, .4, .4, .4]):
            outputs = await scene.feed(tick, vehicle(x), measured=True)
        initial, = outputs
        assert initial.payload["event_type"] == "car_arrival.south"
        optical_frame = scene.decisions[-1]["optical_frame"]
        assert optical_frame["observation_id"] == initial.payload["parking_activity"]["optical_observation"]["observation_id"]
        assert optical_frame["geometry_digest"] == "digest"
        assert optical_frame["rotation_matrix"] == scene.located["rotation_matrix"]
        assert optical_frame["validation_matches"] == scene.located["validation_matches"]
        assert optical_frame["inlier_fraction"] == scene.located["inlier_fraction"]
        for tick in range(20, 25):
            results = await scene.feed(tick, vehicle(.4, "new"), epoch=1, measured=True)
            assert [event.lifecycle for event in results] == ([Lifecycle.CLOSE] if tick == 20 else [])
        for tick in (25, 25.5, 26, 26.5, 27):
            results = await scene.feed(tick, vehicle(.4, "new"), person(.50), epoch=1, measured=True)
        event, = results
        activity = event.payload["parking_activity"]
        assert event.payload["event_id"] != initial.payload["event_id"]
        assert activity["occupancy_id"] == initial.payload["parking_activity"]["occupancy_id"]
        assert activity["resumptions"] == 1
        assert activity["vehicle_observed_seconds"] == 11
        assert activity["observed_seconds"] == 2
    asyncio.run(scenario())


def test_relative_view_preserves_history_but_cannot_approve_regions_or_rearm_the_motor():
    async def scenario():
        scene = ObservedScene(optical=True)
        for tick in range(5):
            await scene.feed(tick, vehicle(), measured=True)
        previous = scene.decisions[-1]["occupations"]["car"]
        origin = scene.located["capture_evidence"]

        async def relative(**kwargs):
            return dict(scene.located, continuity_only=True, reference_capture=origin, relative_p95_pixels=1)

        scene.services.register("cameras.visual_region.localize_parking", relative)
        for tick in range(40, 52):
            assert not await scene.feed(tick / 2, vehicle(), person(), epoch=1, measured=True)
        decision = scene.decisions[-1]
        assert decision["continuity_only"] and decision["selected"] is None
        assert "optical_frame" not in decision
        assert decision["areas"]["car"] == "relative_view_only"
        assert decision["occupations"]["car"] == {**previous, "resumptions": 1, "observed_seconds": 9.5}
        assert not scene.runtime.scene.stops[("one", "wide", "car")].occupation.arrival
    asyncio.run(scenario())


def test_same_vehicle_at_a_different_resolution_needs_a_fresh_source_box():
    from toposync.runtime.pipelines.image_geometry import image_geometry
    from toposync_ext_cameras.processing.parking_footprint import parking_footprints

    def footprint(scale, stale=False):
        packet = capture(scale, vehicle(.4))
        evidence = packet.payload["capture_evidence"]
        geometry = image_geometry(320 * scale, 180 * scale, evidence)
        located = packet.payload["mapping"]["visual_localization"]
        located["lens"] = {name: value * scale for name, value in located["lens"].items()}
        packet.payload["vision"]["tracks"][0]["metadata"]["source_shape"] = {
            "capture_evidence": dict(evidence, sequence=0) if stale else evidence,
            "polygon01": [[.31, .42], [.49, .42], [.49, .66], [.31, .66]],
            "center01": [.4, .54], "base01": [.4, .66],
        }
        return parking_footprints({"car": packet}, {"car": [.4, .66]}, geometry, located)

    assert footprint(1)["car"].comparison(footprint(4)["car"]) is True
    assert not footprint(4, stale=True)


def test_optical_boundary_requires_one_uncertain_primary_and_confirmed_fallback():
    from toposync_ext_cameras.optical_observations import parking_policy_digest
    from toposync_ext_cameras.panorama import _digest

    settings = dict(config(), optical_point=True, composition_id="")
    original = ParkingActivityConfig.model_validate(settings)
    assert parking_policy_digest(original) == _digest(original.model_dump(mode="json", exclude={"allow_boundary_fallback"}))
    assert original.resolve_area([False, False, None, True]) is None
    enabled = ParkingActivityConfig.model_validate(dict(settings, allow_boundary_fallback=True))
    assert parking_policy_digest(enabled) != parking_policy_digest(original)
    assert enabled.classify_area([False, False, None, True]) == (3, 2)
    assert enabled.resolve_area([False, None, None, True]) is None
    assert enabled.resolve_area([False, None, True, True]) is None
    assert enabled.resolve_area([False, False, None, False]) is None
    assert enabled.resolve_area([False, False, None, None]) is None
    assert enabled.resolve_area([False, False, True, True]) == 2
    assert enabled.resolve_area([False, False, False, True]) == 3


def test_boundary_only_connects_to_the_same_primary_with_valid_measurements():
    from dataclasses import replace

    north = Position(2, (.5, .4), 10, None, "north", .001, .02)
    edge = replace(north, area=3, area_revision="street", boundary_revision="north")
    assert edge.matches(north) and north.matches(edge)
    assert not edge.matches(replace(north, area_revision="revised"))
    assert not edge.matches(replace(north, area=1, area_revision="south"))
    assert not edge.matches(replace(north, base=(.6, .4)))
    assert not edge.matches(replace(north, error_radians=.02))
    assert not north.matches(replace(edge, boundary_revision=None))


def test_arrival_after_boundary_requires_two_consecutive_confirmations_in_the_same_area():
    async def scenario():
        scene = ObservedScene(optical=True)
        scene.runtime.config.allow_boundary_fallback = True
        boundary = [False, False, False, None]
        street = [False, False, False, True]
        south = [False, True, False, True]
        scene.membership["car"] = boundary
        for tick, x in enumerate([.18, .31, .4, .4, .4, .4, .4]):
            assert not await scene.feed(tick, vehicle(x))
        arrival, = scene.decisions[-1]["candidates"]
        assert arrival["reason"] == "area_boundary"
        for tick in range(7, 120):
            assert not await scene.feed(tick, vehicle(.4))
        for tick, membership in enumerate([street, boundary, street, south, street], start=120):
            scene.membership["car"] = membership
            assert not await scene.feed(tick, vehicle(.4))
            candidate, = scene.decisions[-1]["candidates"]
            assert candidate["occupancy_id"] == arrival["occupancy_id"]
            assert candidate["reason"] == ("area_boundary" if membership == boundary else "confirming_area")
        opened, = await scene.feed(125, vehicle(.4))
        assert opened.lifecycle == Lifecycle.OPEN
        assert opened.payload["event_type"] == "car_arrival.street"
        activity = opened.payload["parking_activity"]
        assert activity["occupancy_id"] == arrival["occupancy_id"]
        assert activity["stopped_at"] == 2 and activity["expires_at"] == 602
        scene.membership["car"] = boundary
        closed, = await scene.feed(126, vehicle(.4))
        assert closed.lifecycle == Lifecycle.CLOSE
        assert closed.payload["parking_activity"]["reason"] == "area_boundary"
        for tick, membership in enumerate([street, [False] * 4, street, boundary], start=127):
            scene.membership["car"] = membership
            assert not await scene.feed(tick, vehicle(.4))
    asyncio.run(scenario())


@pytest.mark.parametrize("case", ["same", "published", "epoch", "turn", "track", "excluded", "ambiguous", "moving", "expired"])
def test_only_an_unpublished_arrival_at_the_edge_can_resume_after_status_gaps(case):
    async def scenario():
        scene = ObservedScene(optical=True)
        if case == "expired":
            scene.runtime.config.arrival_seconds = 14
        boundary = [False, False, False, None]
        street = [False, False, False, True]
        scene.membership["car"] = street if case == "published" else boundary
        for tick, x in enumerate([.18, .31, .4, .4, .4, .4, .4]):
            events = await scene.feed(tick, vehicle(x), measured=True, stable=True)
        assert bool(events) == (case == "published")
        arrival, = scene.decisions[-1]["candidates"]
        scene.membership["car"] = street
        events = await scene.feed(7, vehicle(.4), measured=True, stable=True)
        assert bool(events) == (case == "published")
        scene.membership["car"] = boundary
        await scene.feed(8, vehicle(.4), measured=True, stable=True)

        def sample(t, *objects, original=capture, **kwargs):
            frame = original(t, *objects, **kwargs)
            if t in (9, 11, 13):
                frame.payload["pan_tilt_zoom_state"].update(
                    geometry_safe=False, motion_state="moving" if case == "moving" else "settling")
            return frame

        with patch("test_camera_parking_continuity.capture", sample):
            for tick in range(9, 19):
                if tick >= 14:
                    scene.membership["car"] = [False] * 4 if case == "excluded" else street
                objects = [vehicle(.4, "other" if case == "track" else "car")]
                if case == "ambiguous":
                    objects.append(vehicle(.41, "other"))
                events = await scene.feed(tick, *objects, measured=True, stable=True,
                                          epoch=int(case == "epoch"), yaw=.15 if case == "turn" else 0)
                if tick < 18 or case != "same":
                    assert not events
                else:
                    opened, = events
                    activity = opened.payload["parking_activity"]
                    assert activity["kind"] == "car_arrival" and activity["area_id"] == "street"
                    assert activity["occupancy_id"] == arrival["occupancy_id"]
                    assert activity["resumptions"] == 1
                    assert activity["stopped_at"] == 2 and activity["expires_at"] == 602
    asyncio.run(scenario())


def test_boundary_reconfirmation_never_delays_other_vehicles_or_uses_their_area():
    async def scenario():
        scene = ObservedScene(optical=True)
        scene.membership["car"] = [None, False, False, False]
        objects = vehicle(), person(), vehicle(.55, "other"), person(.65, "second")
        for tick in range(4):
            assert not await scene.feed(tick / 2, *objects)
        scene.membership.clear()
        other, = await scene.feed(2, *objects)
        assert other.payload["event_type"] == "person_near_car.north"
        assert scene.decisions[-1]["discarded"]["person"] == "confirming_area"
        closed, front = await scene.feed(2.5, *objects)
        assert closed.lifecycle == Lifecycle.CLOSE
        assert front.payload["event_type"] == "person_near_car.front"
    asyncio.run(scenario())


def test_boundary_is_inventory_until_a_person_is_confirmed():
    async def scenario():
        scene = ObservedScene(optical=True)
        scene.runtime.config.allow_boundary_fallback = True
        scene.membership["car"] = [False, False, None, True]
        for i in range(10):
            assert not await scene.feed(i / 2, vehicle())
        for i in range(10, 14):
            assert not await scene.feed(i / 2, vehicle(), person())
        event, = await scene.feed(7, vehicle(), person())
        assert event.payload["event_type"] == "person_near_car.street"
        assert scene.decisions[-1]["areas"]["car"] == "boundary_fallback"
    asyncio.run(scenario())


def test_parking_diagnostics_distinguish_current_people_from_the_vehicle_used_for_area():
    async def scenario():
        scene = ObservedScene()
        for i in range(6):
            await scene.feed(i / 2, vehicle(), person(), person(.8, "distant"))
        decision = scene.decisions[-1]
        assert decision["selected"] == "person"
        evidence = decision["observed_subjects"]
        assert set(evidence) == {"car", "person", "distant"}
        for key, category, box, score in (vehicle(), person(), person(.8, "distant")):
            assert evidence[key]["category"] == category
            assert evidence[key]["confidence"] == pytest.approx(score)
            assert np.allclose(evidence[key]["bbox01"], box)
        assert "distant" in decision["discarded"]
        await scene.feed(3, vehicle())
        assert "person" not in scene.decisions[-1]["observed_subjects"]
        assert evidence["person"]["category"] == "person"

    asyncio.run(scenario())


@pytest.mark.parametrize("category", ["person", "car"])
def test_parking_reports_low_confidence_without_authorizing_or_extending_a_candidate(category):
    async def scenario():
        scene = ObservedScene()
        for index in range(3):
            assert not await scene.feed(index / 2, vehicle(), person())
        objects = [(*item[:3], .3199) if item[1] == category else item for item in (vehicle(), person())]
        assert not await scene.feed(1.5, *objects)
        rejected = scene.decisions[-1]
        assert rejected["discarded"][category] == "below_parking_confidence"
        assert rejected["confidence_rejections"] == {
            category: {"category": category, "confidence": .3199, "minimum": .32}}
        assert category not in rejected["observed_subjects"]
        assert not rejected["selected"] and not rejected["candidates"]
        assert not await scene.feed(2, vehicle(), (*person()[:3], .32))
        assert scene.decisions[-1]["observed_subjects"]["person"]["confidence"] == .32
        assert not scene.decisions[-1].get("confidence_rejections")
        assert rejected["confidence_rejections"][category]["confidence"] == .3199

    asyncio.run(scenario())


@pytest.mark.parametrize("case", [
    "stationary", "brief_gap", "elsewhere", "unmeasured", "vacant", "different_track", "expired",
])
def test_rejected_car_is_not_proof_of_vacancy_at_its_measured_position(case):
    async def scenario():
        scene = ObservedScene(optical=True)
        scene.unavailable["car"] = "local_support_missing"
        for tick in range(5):
            assert not await scene.feed(tick, vehicle(), measured=True)
        original = scene.decisions[-1]["occupations"]["car"]

        track = "other" if case == "different_track" else "car"
        box = vehicle(.8, track) if case == "elsewhere" else vehicle(key=track)
        weak = (*box[:3], .315)
        if case == "brief_gap":
            assert not await scene.feed(4.5, weak, measured=True)
        assert not await scene.feed(5, weak, measured=case != "unmeasured")
        rejected = scene.decisions[-1]
        assert rejected["discarded"][track] == "below_parking_confidence"
        assert not rejected["occupations"] and not rejected["candidates"] and not rejected["observed_subjects"]
        if case == "vacant":
            assert not await scene.feed(5.5, vehicle(.8, "other"), measured=True)
        if case == "expired":
            assert not await scene.feed(5.5, weak, measured=True)
        for tick in range(6, 11):
            assert not await scene.feed(tick, vehicle(), measured=True)
            if tick < 10:
                assert not scene.decisions[-1]["occupations"]
        current = scene.decisions[-1]["occupations"]["car"]
        if case in {"stationary", "brief_gap"}:
            assert current == {**original, "observed_seconds": 8, "resumptions": 1}
        else:
            assert current["occupancy_id"] != original["occupancy_id"]
    asyncio.run(scenario())


@pytest.mark.parametrize("case", ["adjustment", "new_area", "cleared_space", "first_arrival"])
def test_short_reposition_of_a_parked_car_does_not_announce_another_arrival(case):
    async def scenario():
        scene = ObservedScene(optical=True)
        scene.membership["car"] = [False, True, False, True]

        # A parked vehicle rolls back by less than half its width, pauses, then leaves.
        def car(x):
            return ("car", "car", [x - .056, .342, x + .056, .454], .93)

        if case != "first_arrival":
            for tick in range(5):
                assert not await scene.feed(tick, car(.762), measured=True)
            assert scene.decisions[-1]["occupations"]["car"]
        else:
            assert not await scene.feed(4, car(.762), measured=True)
        if case == "new_area":
            scene.membership["car"] = [True, False, False, True]
        end = .904 if case == "cleared_space" else .811
        assert not await scene.feed(5, car(.785), measured=True)
        for tick in range(6, 10):
            assert not await scene.feed(tick, car(end), measured=True)
        events = await scene.feed(10, car(end), measured=True)
        if case != "adjustment":
            assert [event.payload["event_type"] for event in events] == [
                "car_arrival.front" if case == "new_area" else "car_arrival.south"]
            await scene.feed(11, car(end), measured=True)
            assert scene.decisions[-1]["selected"] == "car"
            return
        assert not events
        assert not scene.decisions[-1]["candidates"]
        transition, = scene.decisions[-1]["vehicle_transitions"]
        assert transition["reason"] == "same_space_reposition"
        assert scene.decisions[-1]["occupations"]["car"]["observed_seconds"] == 4
        nearby = ("person", "person", [.869, .31, .892, .46], .87)
        for t in [10.5, 11., 11.5, 12.]:
            assert not await scene.feed(t, car(end), nearby, measured=True)
        person_event, = await scene.feed(12.5, car(end), nearby, measured=True)
        assert person_event.payload["event_type"] == "person_near_car.south"
    asyncio.run(scenario())
