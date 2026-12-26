from __future__ import annotations

import asyncio
import copy
from types import SimpleNamespace
from unittest.mock import AsyncMock

import cv2
import numpy as np
import pytest

from toposync_ext_cameras.panorama_capture import PanoramaCaptureError
from toposync_ext_cameras.panorama_navigation import (
    _continuous_pulse_plan,
    _matched_target_displacement,
    _fine_correction_has_measured_response,
    _qualified_navigation_pulse_limit,
    correction_step,
    localized_axis_measurement,
    MAXIMUM_LIVE_CENTER_ERROR_PIXELS,
    MAXIMUM_NAVIGATION_PULSE_SECONDS,
    reference_path,
    select_direct_native_reference,
    select_native_reference,
    VisualNavigator,
)
from toposync_ext_cameras.processing.panorama_localization import PanoramaLocalizer
from toposync_ext_cameras.processing.panorama_mapping import _rotation_basis


@pytest.mark.parametrize("case", ["rotation", "unverified", "local_support", "missing", "singular", "nan", "outside", "wrong_size"])
@pytest.mark.parametrize("scale", [1, 4])
def test_target_displacement_uses_valid_same_position_geometry(case, scale):
    lens = {"width": 960 * scale, "height": 540 * scale, "fx": 560 * scale,
            "fy": 560 * scale, "cx": 479.5 * scale, "cy": 269.5 * scale, "distortion": []}
    matrix = np.array([[560., 0, 479.5], [0, 560., 269.5], [0, 0, 1.]])
    angle = .0034
    rotation = np.array([[np.cos(angle), 0, np.sin(angle)], [0, 1, 0], [-np.sin(angle), 0, np.cos(angle)]])
    homography = matrix @ rotation @ np.linalg.inv(matrix)
    point = np.array([361.717903, 297.450046])
    target = _rotation_basis(np.eye(3)) @ np.linalg.solve(matrix, np.r_[point, 1.])
    matching = {"verified": True, "support_scope": "distributed_scene", "analysis_size": [960, 540],
                "homography": homography.tolist()}
    if case == "unverified": matching["verified"] = False
    if case == "local_support": matching["support_scope"] = "banded_command_transition"
    if case == "missing": matching.pop("homography")
    if case == "singular": matching["homography"] = np.zeros((3, 3)).tolist()
    if case == "nan": matching["homography"][0][0] = float("nan")
    if case == "outside": matching["homography"][0][2] = 2000
    if case == "wrong_size": matching["analysis_size"] = [0, 540]
    result = _matched_target_displacement(matching, target, lens, {"rotation_matrix": np.eye(3)})
    if case != "rotation":
        assert result is None
        return
    grid = np.float64([[960*x, 540*y] for y in (.2, .5, .8) for x in (.2, .5, .8)])
    displacement = cv2.perspectiveTransform(grid[None], homography)[0] - grid
    assert result == pytest.approx(1.9869122838459596)
    assert result < 2 < np.percentile(np.linalg.norm(displacement, axis=1), 95)


@pytest.mark.parametrize("case", ["useful", "lost_view", "nearby", "behind", "minor_gain", "nan", "wrong_rotation", "unsupported"])
def test_native_selection_shortens_geometry_without_motor_units(case):
    def rotation(degrees):
        angle = np.radians(degrees)
        return np.array([[np.cos(angle), 0, np.sin(angle)], [0, 1, 0],
                         [-np.sin(angle), 0, np.cos(angle)]])

    target = _rotation_basis(rotation(20))[:, 2]
    anchor_angle = {"nearby": 0, "behind": -10, "minor_gain": 5}.get(case, 18)
    anchor_rotation = rotation(anchor_angle)
    record = {"ray": _rotation_basis(anchor_rotation)[:, 2].tolist(), "rotation_matrix": anchor_rotation.tolist(),
              "destination": {"pan": 23456, "tilt": -789}}
    if case == "nan":
        record["ray"][0] = float("nan")
    if case == "wrong_rotation":
        record["rotation_matrix"] = rotation(0).tolist()
    localizer = SimpleNamespace(
        lens={"width": 100, "height": 80, "fx": 100, "fy": 100, "cx": 49.5, "cy": 39.5, "distortion": []},
        target_reference=lambda ray: None if case == "unsupported" else {"id": "reference"},
    )
    diagnostic = {}
    selected = select_native_reference(localizer, None if case == "lost_view" else {"rotation_matrix": rotation(0)}, target, [record], diagnostics=diagnostic)
    assert (selected is record) == (case in {"useful", "lost_view", "minor_gain"})
    assert diagnostic["reason"] == ("useful_native_approach" if case in {"useful", "lost_view", "minor_gain"} else
        "target_reference_unavailable" if case == "unsupported" else "no_advantageous_reference")
    if case in {"nearby", "behind"}:
        assert diagnostic["insufficient_gain"] == 1
    if case in {"nan", "wrong_rotation"}:
        assert diagnostic["invalid_geometry"] == 1


@pytest.mark.parametrize("width", [640, 3840])
@pytest.mark.parametrize("case", ["exact", "within", "outside", "behind", "nan", "wrong_rotation", "unsupported", "zoom", "invalid_target"])
def test_direct_native_selection_needs_no_departure_but_requires_target_support(width, case):
    lens = {"width": width, "height": width, "fx": width, "fy": width,
            "cx": (width - 1) / 2, "cy": (width - 1) / 2, "distortion": []}
    basis = _rotation_basis(np.eye(3))
    record = {"ray": basis[:, 2].tolist(), "rotation_matrix": np.eye(3).tolist(),
              "destination": {"kind": "preset", "preserve_zoom": case != "zoom"}}
    offset = {"within": 11, "outside": 13}.get(case, 0) / min(width, 960)
    target = basis @ np.array([offset, 0, 1.0])
    target /= np.linalg.norm(target)
    if case == "behind":
        target *= -1
    if case == "invalid_target":
        target *= 2
    if case == "nan":
        record["ray"][0] = float("nan")
    if case == "wrong_rotation":
        record["ray"] = basis[:, 0].tolist()
    localizer = SimpleNamespace(lens=lens, target_reference=lambda ray: None if case == "unsupported" else {"id": "reference"})
    selected = select_direct_native_reference(localizer, target, [record])
    assert (selected is record) == (case in {"exact", "within"})


@pytest.mark.parametrize("offset", [0, 11, 13])
def test_direct_reference_defers_already_centred_hint_to_fresh_visual_measurement(offset):
    lens = {"width": 960, "height": 960, "fx": 960, "fy": 960,
            "cx": 479.5, "cy": 479.5, "distortion": []}
    rotation = np.eye(3)
    target = _rotation_basis(rotation)[:, 2]
    record = {"ray": target.tolist(), "rotation_matrix": rotation.tolist(),
              "destination": {"kind": "preset", "preserve_zoom": True}}
    angle = np.arctan(offset / 960)
    departure = {"rotation_matrix": [[np.cos(angle), 0, np.sin(angle)], [0, 1, 0],
                                     [-np.sin(angle), 0, np.cos(angle)]]}
    localizer = SimpleNamespace(lens=lens, target_reference=lambda ray: {"id": "reference"})
    assert select_direct_native_reference(localizer, target, [record]) is record
    selected = select_direct_native_reference(localizer, target, [record], departure)
    assert (selected is None) == (offset <= MAXIMUM_LIVE_CENTER_ERROR_PIXELS)


@pytest.mark.parametrize("transition", ["motion_not_observed", "stability_timeout", "stationary"])
@pytest.mark.parametrize("superseded", [False, True])
def test_native_observation_keeps_session_guard_during_endpoint_recovery(transition, superseded):
    async def run():
        camera = SimpleNamespace(return_to=AsyncMock())
        scanner = SimpleNamespace(camera=camera, physical_state="stopped", _check=lambda: None)
        navigator = VisualNavigator(scanner, None)
        current = True

        def guard():
            if not current:
                raise PanoramaCaptureError("point_job_interrupted")

        navigator.dispatch_guard = guard

        async def move(command, **kwargs):
            assert kwargs["observation_guard"] is guard
            guard()
            await command()
            if transition == "stationary":
                return {"frame": {}, "stable": False, "stationary": True}
            scanner.physical_state = "unknown"
            raise PanoramaCaptureError(transition)

        async def confirm_stop(**kwargs):
            nonlocal current
            assert kwargs == {"reuse_accepted": True}
            scanner.physical_state = "stopped"
            current = not superseded

        scanner._move = move
        scanner._confirm_stop = AsyncMock(side_effect=confirm_stop)
        destination = {"kind": "preset", "preset_token": "one"}
        if superseded:
            with pytest.raises(PanoramaCaptureError, match="point_job_interrupted"):
                await navigator.observe_native_reference(destination)
        else:
            reason = await navigator.observe_native_reference(destination)
            assert reason == ("stationary_boundary_observed" if transition == "stationary" else transition)
        camera.return_to.assert_awaited_once_with(destination)
        scanner._confirm_stop.assert_awaited_once()

    asyncio.run(run())


@pytest.mark.parametrize("failure", [None, "budget", "campaign_budget", "old_frame", "aged_metadata", "moving", "optical_policy",
                                     "wrong_reference", "nan", "optics", "cancel", "unstable", "expired_once", "expired_always",
                                     "missed_transition", "missed_transition_stop", "missed_transition_localization",
                                     "missed_transition_optics", "missed_transition_frame", "missed_transition_cancel",
                                     "transport_failure"])
@pytest.mark.parametrize("destination_kind", ["preset", "absolute"])
@pytest.mark.parametrize("transition_error", ["motion_not_observed", "stability_timeout"])
def test_native_approach_shares_budget_and_requires_observed_reference(failure, destination_kind, transition_error):
    import time

    async def run():
        frame = {"received_monotonic": time.monotonic()}
        camera = SimpleNamespace(return_to=AsyncMock(return_value={"accepted": True}),
                                 verify_return_optical_state=AsyncMock())
        scanner = SimpleNamespace(camera=camera, physical_state="stopped", last_frame=frame,
                                  checkpoint={}, _check=lambda: None, _persist=AsyncMock(),
                                  refresh_stopped_frame=AsyncMock(return_value=frame))

        async def confirm_stop(**kwargs):
            assert kwargs == {"reuse_accepted": True}
            if failure == "missed_transition_cancel":
                raise asyncio.CancelledError()
            scanner.physical_state = "stop_unconfirmed" if failure == "missed_transition_stop" else "stopped"

        scanner._confirm_stop = AsyncMock(side_effect=confirm_stop)
        if failure == "missed_transition_frame":
            scanner.refresh_stopped_frame.side_effect = PanoramaCaptureError("fresh_frame_unavailable")

        async def move(command, **kwargs):
            assert kwargs == {"allow_stationary": True,
                              "target": {"pan": .2, "tilt": .3} if destination_kind == "absolute" else None}
            await command()
            if failure == "cancel":
                raise asyncio.CancelledError()
            if failure and failure.startswith("missed_transition"):
                scanner.physical_state = "unknown"
                raise PanoramaCaptureError(transition_error)
            if failure == "transport_failure":
                raise PanoramaCaptureError("return_command_uncertain")
            return {"frame": frame, "stable": failure != "unstable"}

        scanner._move = move
        navigator = VisualNavigator(scanner, None, maximum_commands=0 if failure == "budget" else 1)
        navigator.aim = AsyncMock(wraps=navigator.aim)
        if failure == "campaign_budget":
            navigator.command_reservation = lambda: None
        navigator.response = {"pan": np.array([1, 0])}
        navigator.response_rotations = {"pan": np.eye(3)}
        navigator.direction_response_samples = {("pan", 1): 2}
        navigator.locate = AsyncMock(return_value={"status": "localized"})
        if failure == "missed_transition_localization":
            navigator.locate.side_effect = PanoramaCaptureError("panorama_visual_localization_ambiguous")
        error = 13 if failure == "wrong_reference" else float("nan") if failure == "nan" else 1
        navigator._target_measurement = AsyncMock(return_value={"center_error_pixels": error})
        if failure in {"expired_once", "expired_always"}:
            from toposync_ext_cameras.panorama_navigation import _ExpiredQualifiedFrame
            navigator._target_measurement.side_effect = [
                _ExpiredQualifiedFrame(),
                {"center_error_pixels": 1} if failure == "expired_once" else _ExpiredQualifiedFrame(),
            ]
            scanner._reference_window = AsyncMock(return_value=frame)
        destination = {"kind": destination_kind, "preserve_zoom": failure != "optical_policy",
                       "pan": .2, "tilt": .3}
        if failure in {"old_frame", "aged_metadata"}:
            frame["received_monotonic"] -= 2
        if failure == "aged_metadata":
            async def refresh():
                frame["received_monotonic"] = time.monotonic()
                return frame
            scanner.refresh_stopped_frame.side_effect = refresh
        if failure == "moving":
            scanner.physical_state = "moving"
        if failure in {"optics", "missed_transition_optics"}:
            camera.verify_return_optical_state.side_effect = PanoramaCaptureError("return_optical_state_mismatch")
        if failure and failure not in {"expired_once", "missed_transition", "aged_metadata"}:
            with pytest.raises(asyncio.CancelledError if failure in {"cancel", "missed_transition_cancel"} else PanoramaCaptureError):
                await navigator.approach_reference(destination, [0, 0, 1])
        else:
            arrival = await navigator.approach_reference(destination, [0, 0, 1])
            assert arrival["verified"] is True
            assert arrival["native_measurement"] == arrival["measurement"] == {"center_error_pixels": 1}
            assert arrival["refinement_commands"] == 0
            assert navigator.trace[-1]["state"] == "observed"
            if failure == "missed_transition":
                assert arrival["transition_observation_error"] == transition_error
                assert "movement_observed" not in arrival["elapsed_seconds"]
                assert "stopped_endpoint_observed" in arrival["elapsed_seconds"]
        rejected_before_dispatch = failure in {"budget", "campaign_budget", "old_frame", "moving", "optical_policy"}
        assert navigator.commands == (0 if rejected_before_dispatch else 1)
        assert camera.return_to.await_count == navigator.commands
        assert scanner._confirm_stop.await_count == int(bool(failure and failure.startswith("missed_transition")))
        if failure == "missed_transition_stop":
            assert "stopped_endpoint_observed" not in navigator.trace[-1]["elapsed_seconds"]
        navigator.aim.assert_not_awaited()
        if not rejected_before_dispatch:
            assert not navigator.response and not navigator.response_rotations
            assert not navigator.direction_response_samples
        if failure and failure not in {"expired_once", "missed_transition", "aged_metadata"} and not rejected_before_dispatch:
            assert navigator.trace[-1]["state"] == ("failed" if failure == "wrong_reference" else "pending")
        if failure == "wrong_reference":
            assert navigator.trace[-1]["native_measurement"]["center_error_pixels"] == 13
            assert navigator.trace[-1]["failure_code"] == "visual_navigation_budget_exhausted"
        if failure in {"expired_once", "expired_always"}:
            scanner._reference_window.assert_not_awaited()
            assert scanner.refresh_stopped_frame.await_count == 2
            assert navigator._target_measurement.await_count == 2
        if failure in {"optics", "cancel", "unstable"} or rejected_before_dispatch:
            navigator.locate.assert_not_awaited()
    asyncio.run(run())


@pytest.mark.parametrize("destination_kind", ["preset", "absolute"])
@pytest.mark.parametrize("purpose", ["destination", "approach"])
@pytest.mark.parametrize("failure", [None, "policy", "null_policy", "native_state", "digest", "model", "changed_model",
                                     "unlocalized", "quality", "capture", "old_frame", "moving"])
def test_native_visual_optics_require_the_bound_model_and_current_qualified_image(destination_kind, purpose, failure):
    import time

    async def run():
        lens = {"width": 960, "height": 540, "fx": 650, "fy": 650, "cx": 479.5, "cy": 269.5}
        model_digest = "a" * 64
        localizer = SimpleNamespace(lens=lens, model_digest=model_digest)
        frame = {"image": np.zeros((540, 960), np.uint8), "received_monotonic": time.monotonic(),
                 "capture_evidence": {"capture_instance": "visual-optics", "generation": 1, "sequence": 2}}
        camera = SimpleNamespace(return_to=AsyncMock(return_value={"accepted": True}),
                                 verify_return_optical_state=AsyncMock(side_effect=AssertionError("No native optical state")))
        scanner = SimpleNamespace(camera=camera, physical_state="stopped", last_frame=frame,
                                  checkpoint={}, _check=lambda: None, _persist=AsyncMock(),
                                  refresh_stopped_frame=AsyncMock(return_value=frame))

        async def move(command, **_options):
            await command()
            if failure == "changed_model":
                localizer.model_digest = "b" * 64
            return {"frame": frame, "stable": True}

        scanner._move = move
        located = {"status": "localized", "rotation_matrix": np.eye(3).tolist(),
                   "capture_evidence": frame["capture_evidence"].copy(), "reference_id": "original",
                   "analysis_width": 960, "validation_matches": 20, "validation_p95_pixels": 1,
                   "inlier_fraction": .9}
        if failure == "quality":
            located["validation_p95_pixels"] = 9
        if failure == "capture":
            located["capture_evidence"]["sequence"] = 1
        navigator = VisualNavigator(scanner, localizer, maximum_commands=2)
        navigator.locate = AsyncMock(return_value=located)
        if failure == "unlocalized":
            navigator.locate.side_effect = PanoramaCaptureError("panorama_visual_localization_ambiguous")

        async def measure(*_args):
            if failure == "old_frame":
                frame["received_monotonic"] -= 2
            if failure == "moving":
                scanner.physical_state = "unknown"
            return {"center_error_pixels": 1}

        navigator._target_measurement = AsyncMock(side_effect=measure)
        navigator.aim = AsyncMock()
        policy = {"mode": "telemetry" if failure == "policy" else "visual_model",
                  "model_sha256": "bad" if failure == "digest" else "b" * 64 if failure == "model" else model_digest}
        destination = {"kind": destination_kind, "preserve_zoom": True, "pan": .2, "tilt": .3,
                       "optical_validation": None if failure == "null_policy" else policy}
        if failure == "native_state":
            destination["optical_state"] = {"source": "ONVIF.GetStatus", "position": .5}
        if failure:
            with pytest.raises(PanoramaCaptureError):
                await navigator.approach_reference(destination, _rotation_basis(np.eye(3))[:, 2], purpose=purpose)
            assert all(step.get("verified") is not True for step in navigator.trace)
        else:
            result = await navigator.approach_reference(destination, _rotation_basis(np.eye(3))[:, 2], purpose=purpose)
            assert result["purpose"] == purpose
            assert result["verified"] == result["arrival_verified"] == (purpose == "destination")
            assert result["native_optical_validation"] == result["optical_validation"]
            assert result["optical_validation"] == {
                **policy, "state": "visual_compatible", "method": "fixed_lens_feature_localization",
                "capture_evidence": frame["capture_evidence"], "analysis_width": 960,
                "validation_matches": 20, "validation_p95_pixels": 1, "inlier_fraction": .9}
        before_dispatch = failure in {"policy", "null_policy", "native_state", "digest", "model"}
        assert camera.return_to.await_count == (0 if before_dispatch else 1)
        camera.verify_return_optical_state.assert_not_awaited()
        navigator.aim.assert_not_awaited()
        assert all("optical_state_verified" not in step["elapsed_seconds"] for step in navigator.trace)

    asyncio.run(run())


@pytest.mark.parametrize("visual_optics", [False, True])
@pytest.mark.parametrize("case", ["round_trip", "off_center", "guard_wrong", "moving", "optics",
                                  "missing_departure", "same_frame", "reader_changed", "other_capture", "weak_support",
                                  "expired_measurement", "uncertain_dispatch"])
def test_prepared_route_requires_current_stopped_views_without_refinement(case, visual_optics):
    import time
    from toposync_ext_cameras.panorama_navigation import _ExpiredQualifiedFrame

    async def run():
        def frame(sequence):
            return {"image": np.zeros((540, 960), np.uint8), "received_monotonic": time.monotonic(),
                    "capture_evidence": {"capture_instance": "wide", "generation": 1, "sequence": sequence}}

        home = np.eye(3)
        sector = cv2.Rodrigues(np.array([0., .6, 0.]))[0]
        home_ray, sector_ray = (_rotation_basis(rotation)[:, 2] for rotation in (home, sector))
        camera = SimpleNamespace(return_to=AsyncMock(), verify_return_optical_state=AsyncMock())
        scanner = SimpleNamespace(camera=camera, physical_state="stopped", last_frame=frame(1),
                                  checkpoint={}, _check=lambda: None, _persist=AsyncMock())
        if case == "moving":
            scanner.physical_state = "moving"

        async def move(command, **kwargs):
            await command()
            if case == "uncertain_dispatch":
                raise PanoramaCaptureError("return_command_uncertain")
            return {"frame": frame(camera.return_to.await_count * 3), "stable": True}

        async def refresh():
            current = frame(1 if case == "same_frame" else scanner.last_frame["capture_evidence"]["sequence"] + 1)
            if case == "reader_changed":
                current["capture_evidence"]["generation"] += 1
            return current

        scanner._move = move
        scanner.refresh_stopped_frame = AsyncMock(side_effect=refresh)

        def locate(image, capture):
            visiting = camera.return_to.await_count == 1
            return {"status": "localized", "rotation_matrix": (sector if visiting else home).tolist(),
                    "capture_evidence": {**capture, "sequence": 88} if visiting and case == "other_capture" else capture,
                    "reference_id": "sector" if visiting else "home", "analysis_width": 960,
                    "validation_matches": 3 if visiting and case == "weak_support" else 20,
                    "validation_p95_pixels": 1, "inlier_fraction": .9}

        def measure(image, located, target):
            visiting = located["reference_id"] == "sector"
            if visiting and case == "expired_measurement" and scanner.refresh_stopped_frame.await_count == 1:
                raise _ExpiredQualifiedFrame()
            if case == "guard_wrong" or visiting and case == "off_center":
                return {"center_error_pixels": 12.01}
            return {"center_error_pixels": 12 if visiting else 0}

        localizer = SimpleNamespace(locate=locate, measure_target=measure, model_digest="a" * 64,
            lens={"width": 960, "height": 540, "fx": 650, "fy": 650, "cx": 479.5, "cy": 269.5})
        navigator = VisualNavigator(scanner, localizer, maximum_commands=2)
        navigator.aim = AsyncMock(side_effect=AssertionError("No visual refinement"))
        navigator._pulse = AsyncMock(side_effect=AssertionError("No probes"))
        destination = {"kind": "preset", "preserve_zoom": True}
        if visual_optics:
            destination["optical_validation"] = {"mode": "visual_model", "model_sha256": localizer.model_digest}
        if case in {"guard_wrong", "moving"}:
            with pytest.raises(PanoramaCaptureError, match="visual_route_off_center" if case == "guard_wrong"
                               else "stop_unconfirmed"):
                await navigator.verify_stopped_view(home_ray, destination=destination)
            assert navigator.commands == 0 and not navigator.trace
            camera.return_to.assert_not_awaited()
            return
        initial = await navigator.verify_stopped_view(home_ray, destination=destination)
        assert initial["verified"] and initial["commands"] == 0
        if case == "missing_departure":
            scanner.last_frame = frame(0)
        if case == "optics":
            if visual_optics:
                localizer.model_digest = "b" * 64
            else:
                camera.verify_return_optical_state.side_effect = PanoramaCaptureError("return_optical_state_mismatch")
        if case in {"round_trip", "expired_measurement"}:
            for count, ray in enumerate((sector_ray, home_ray), 1):
                arrival = await navigator.approach_reference(destination, ray, purpose="route")
                assert arrival["verified"] and arrival["kind"] == "visual_aim_verified"
                assert arrival["commands"] == count == camera.return_to.await_count
                assert arrival["target_ray"] == ray.tolist()
                assert arrival["capture_evidence"] == arrival["frame_geometry"]["capture_evidence"]
                assert arrival["capture_evidence"] == scanner.last_frame["capture_evidence"]
                assert navigator.trace[-1]["refinement_commands"] == 0
            assert scanner.refresh_stopped_frame.await_count == 2 + int(case == "expired_measurement")
            assert camera.verify_return_optical_state.await_count == (0 if visual_optics else 3)
        else:
            with pytest.raises(PanoramaCaptureError) as rejected:
                await navigator.approach_reference(destination, sector_ray, purpose="route")
            assert (rejected.value.code == "visual_route_off_center") == (case == "off_center")
            if case == "off_center":
                assert navigator.trace[-1]["native_measurement"]["center_error_pixels"] == 12.01
                assert navigator.trace[-1]["state"] == "failed"
            if case in {"missing_departure", "same_frame", "reader_changed"}:
                assert rejected.value.code == "frame_identity_unverified"
            before_dispatch = case == "missing_departure" or case == "optics" and visual_optics
            assert camera.return_to.await_count == navigator.commands == int(not before_dispatch)
            assert all(not step.get("verified") for step in navigator.trace)
        navigator.aim.assert_not_awaited()
        navigator._pulse.assert_not_awaited()

    asyncio.run(run())


@pytest.mark.parametrize("purpose", ["destination", "approach", "recall", "invalid"])
@pytest.mark.parametrize("error", [1, 20])
def test_native_intermediate_keeps_observed_offset_without_refining_its_centre(purpose, error):
    import time

    async def run():
        frame = {"received_monotonic": time.monotonic(), "capture_evidence": {"sequence": 1}}
        camera = SimpleNamespace(return_to=AsyncMock(return_value={"accepted": True}),
                                 verify_return_optical_state=AsyncMock())
        scanner = SimpleNamespace(camera=camera, physical_state="stopped", last_frame=frame, checkpoint={},
                                  _check=lambda: None, _persist=AsyncMock(),
                                  refresh_stopped_frame=AsyncMock(return_value=frame))

        async def move(command, **_options):
            await command()
            return {"frame": frame, "stable": True}

        scanner._move = move
        navigator = VisualNavigator(scanner, None, maximum_commands=3)
        located = {"status": "localized", "rotation_matrix": np.eye(3).tolist()}
        navigator.locate = AsyncMock(return_value=located)
        navigator._target_measurement = AsyncMock(return_value={"center_error_pixels": error})

        async def refine(ray, **options):
            assert options == {"maximum_error_pixels": MAXIMUM_LIVE_CENTER_ERROR_PIXELS}
            navigator._reserve_command()
            located["rotation_matrix"][1][1] = located["rotation_matrix"][2][2] = -1
            scanner.last_frame = {**frame, "capture_evidence": {"sequence": 2}}
            return {"kind": "visual_aim_verified", "verified": True, "target_ray": ray.tolist(),
                    "capture_evidence": scanner.last_frame["capture_evidence"], "measurement": {"center_error_pixels": 1}}

        navigator.aim = AsyncMock(side_effect=refine)
        destination = {"kind": "preset", "preserve_zoom": True}
        if purpose == "invalid":
            with pytest.raises(PanoramaCaptureError, match="native_reference_purpose_invalid"):
                await navigator.approach_reference(destination, [0, 0, 1], purpose=purpose)
            assert navigator.commands == 0
            camera.return_to.assert_not_awaited()
            return
        result = await navigator.approach_reference(destination, [0, 0, 1], purpose=purpose)
        refined = purpose == "destination" and error > MAXIMUM_LIVE_CENTER_ERROR_PIXELS
        assert result["state"] == "observed"
        assert result["purpose"] == purpose
        assert result["verified"] == result["arrival_verified"] == (purpose == "destination")
        if purpose == "recall":
            assert result["localization_status"] == "not_requested"
            assert "measurement" not in result and result["refinement_commands"] == 0
            navigator.locate.assert_not_awaited()
            navigator._target_measurement.assert_not_awaited()
            navigator.aim.assert_not_awaited()
            camera.return_to.assert_awaited_once_with(destination)
            return
        assert result["native_measurement"]["center_error_pixels"] == error
        assert result["native_rotation_matrix"] == np.eye(3).tolist()
        assert (located["rotation_matrix"] != result["native_rotation_matrix"]) is refined
        assert result["native_capture_evidence"] == frame["capture_evidence"]
        assert result["measurement"]["center_error_pixels"] == (1 if refined else error)
        assert result["refinement_commands"] == navigator.aim.await_count == int(refined)
        assert camera.return_to.await_count == 1
        camera.verify_return_optical_state.assert_awaited_once()
        navigator.locate.assert_awaited_once()

    asyncio.run(run())


@pytest.mark.parametrize("failure", ["missing", "capture", "lens", "quality", "model"])
def test_native_visual_optics_reject_unbound_refinement_geometry(failure):
    import time

    async def run():
        lens = {"width": 960, "height": 540, "fx": 650, "fy": 650, "cx": 479.5, "cy": 269.5}
        localizer = SimpleNamespace(lens=lens, model_digest="a" * 64)
        frame = {"image": np.zeros((540, 960), np.uint8), "received_monotonic": time.monotonic(),
                 "capture_evidence": {"capture_instance": "visual-optics", "generation": 1, "sequence": 2}}
        camera = SimpleNamespace(return_to=AsyncMock(return_value={"accepted": True}),
                                 verify_return_optical_state=AsyncMock())
        scanner = SimpleNamespace(camera=camera, physical_state="stopped", last_frame=frame, checkpoint={},
                                  _check=lambda: None, _persist=AsyncMock(),
                                  refresh_stopped_frame=AsyncMock(return_value=frame),
                                  _move=AsyncMock(return_value={"frame": frame, "stable": True}))
        located = {"status": "localized", "rotation_matrix": np.eye(3).tolist(),
                   "capture_evidence": frame["capture_evidence"].copy(), "reference_id": "original",
                   "analysis_width": 960, "validation_matches": 20, "validation_p95_pixels": 1,
                   "inlier_fraction": .9}
        navigator = VisualNavigator(scanner, localizer, maximum_commands=3)
        navigator.locate = AsyncMock(return_value=located)
        navigator._target_measurement = AsyncMock(return_value={"center_error_pixels": 40})

        async def refine(ray, **_options):
            navigator._reserve_command()
            scanner.last_frame = {**frame, "capture_evidence": {**frame["capture_evidence"], "sequence": 3}}
            geometry = {**located, "lens": lens.copy(), "capture_evidence": scanner.last_frame["capture_evidence"].copy()}
            if failure == "capture":
                geometry["capture_evidence"]["sequence"] = 2
            if failure == "lens":
                geometry["lens"]["fx"] += 5
            if failure == "quality":
                geometry["validation_matches"] = 11
            if failure == "model":
                localizer.model_digest = "b" * 64
            return {"verified": True, "kind": "visual_aim_verified", "target_ray": ray.tolist(),
                    "measurement": {"center_error_pixels": 1}, "capture_evidence": scanner.last_frame["capture_evidence"],
                    "frame_geometry": None if failure == "missing" else geometry}

        navigator.aim = AsyncMock(side_effect=refine)
        with pytest.raises(PanoramaCaptureError, match="return_optical_"):
            await navigator.approach_reference({"kind": "preset", "preserve_zoom": True,
                "optical_validation": {"mode": "visual_model", "model_sha256": localizer.model_digest}},
                _rotation_basis(np.eye(3))[:, 2])
        assert navigator.trace[0]["native_optical_validation"]["capture_evidence"]["sequence"] == 2
        assert navigator.trace[0]["state"] == "failed"
        assert navigator.trace[0].get("verified") is not True
        assert "optical_validation" not in navigator.trace[0]
        camera.verify_return_optical_state.assert_not_awaited()

    asyncio.run(run())


@pytest.mark.parametrize("destination_kind", ["preset", "absolute"])
@pytest.mark.parametrize("failure", ["native_ambiguous", "native_unmeasured", "refinement_ambiguous",
    "cancel_before_refinement", "stop_before_refinement", "cancel_during_refinement", "retarget_after_refinement",
    "unverified_final", "wrong_target", "wrong_capture", "final_offset", "final_nan", "stop", "old_frame"])
def test_native_refinement_never_promotes_uncertain_arrival(destination_kind, failure):
    import time
    from toposync_ext_cameras.panorama_scan import _Stopped

    async def run():
        cancelled = False
        frame = {"received_monotonic": time.monotonic(), "capture_evidence": {"sequence": 1}}
        camera = SimpleNamespace(return_to=AsyncMock(return_value={"accepted": True}),
                                 verify_return_optical_state=AsyncMock())

        def check():
            if cancelled:
                raise _Stopped() if failure == "stop_before_refinement" else asyncio.CancelledError()

        async def persist():
            nonlocal cancelled
            if failure in {"cancel_before_refinement", "stop_before_refinement"} and navigator.trace[0].get("state") == "refining":
                cancelled = True

        scanner = SimpleNamespace(camera=camera, physical_state="stopped", last_frame=frame,
                                  checkpoint={}, _check=check, _persist=persist,
                                  refresh_stopped_frame=AsyncMock(return_value=frame))

        async def move(command, **options):
            await command()
            return {"frame": frame, "stable": True}

        scanner._move = move
        navigator = VisualNavigator(scanner, None, maximum_commands=3)
        navigator.locate = AsyncMock(return_value={"status": "localized"})
        if failure == "native_ambiguous":
            navigator.locate.side_effect = PanoramaCaptureError("panorama_visual_localization_ambiguous")
        navigator._target_measurement = AsyncMock(return_value=(
            None if failure == "native_unmeasured" else {"center_error_pixels": 40}))

        async def refine(ray, **options):
            nonlocal cancelled
            assert options == {"maximum_error_pixels": MAXIMUM_LIVE_CENTER_ERROR_PIXELS}
            if failure == "refinement_ambiguous":
                raise PanoramaCaptureError("panorama_visual_localization_ambiguous")
            navigator._reserve_command()
            navigator.trace.append({"kind": "probe", "state": "observed"})
            if failure == "cancel_during_refinement":
                raise asyncio.CancelledError()
            if failure == "retarget_after_refinement":
                cancelled = True
            scanner.last_frame = {"received_monotonic": time.monotonic(), "capture_evidence": {"sequence": 2}}
            if failure == "old_frame":
                scanner.last_frame["received_monotonic"] -= 2
            if failure == "stop":
                scanner.physical_state = "unknown"
            return {"verified": failure != "unverified_final", "kind": "visual_aim_verified",
                    "measurement": {"center_error_pixels": (
                        13 if failure == "final_offset" else float("nan") if failure == "final_nan" else 1)},
                    "target_ray": [1, 0, 0] if failure == "wrong_target" else list(ray),
                    "capture_evidence": {"sequence": 1 if failure == "wrong_capture" else 2}}

        navigator.aim = AsyncMock(side_effect=refine)
        cancelled_case = failure.startswith("cancel_") or failure in {"retarget_after_refinement", "stop_before_refinement"}
        expected_error = _Stopped if failure == "stop_before_refinement" else asyncio.CancelledError if cancelled_case else PanoramaCaptureError
        with pytest.raises(expected_error):
            await navigator.approach_reference(
                {"kind": destination_kind, "preserve_zoom": True, "pan": .2, "tilt": .3}, [0, 0, 1])
        assert camera.return_to.await_count == 1
        assert navigator.trace[0].get("verified") is not True
        before_refinement = failure in {"native_ambiguous", "native_unmeasured", "cancel_before_refinement", "stop_before_refinement"}
        assert navigator.aim.await_count == (0 if before_refinement else 1)
        if failure not in {"native_ambiguous", "native_unmeasured"}:
            assert navigator.trace[0]["native_measurement"] == {"center_error_pixels": 40}
            assert navigator.trace[0]["state"] == ("interrupted" if cancelled_case else "failed")
            assert navigator.trace[0]["refinement_commands"] == navigator.commands - 1

    asyncio.run(run())


@pytest.mark.parametrize("failure", [None, "optics", "frame", "cancel"])
def test_native_arrival_overlaps_reads_and_drains_frame_before_geometry(failure):
    import time

    async def run():
        frame = {"received_monotonic": time.monotonic()}
        optics_started, frame_started, frame_finished = (asyncio.Event() for _ in range(3))
        blocked = asyncio.Event()

        async def verify(_destination):
            optics_started.set()
            await frame_started.wait()
            if failure == "optics":
                raise PanoramaCaptureError("return_optical_state_mismatch")
            if failure == "cancel":
                raise asyncio.CancelledError()

        async def refresh():
            frame_started.set()
            try:
                await optics_started.wait()
                if failure in {"optics", "cancel"}:
                    await blocked.wait()
                if failure == "frame":
                    raise PanoramaCaptureError("stop_unconfirmed")
                return frame
            finally:
                frame_finished.set()

        scanner = SimpleNamespace(
            camera=SimpleNamespace(verify_return_optical_state=verify),
            physical_state="stopped", last_frame=frame, checkpoint={},
            _check=lambda: None, _persist=AsyncMock(), refresh_stopped_frame=refresh,
            _move=AsyncMock(return_value={"frame": frame, "stable": True}),
        )
        navigator = VisualNavigator(scanner, None)
        navigator.locate = AsyncMock(return_value={"status": "localized"})
        navigator._target_measurement = AsyncMock(return_value={"center_error_pixels": 1})
        destination = {"kind": "preset", "preserve_zoom": True}
        operation = navigator.approach_reference(destination, [0, 0, 1])
        if failure:
            with pytest.raises(asyncio.CancelledError if failure == "cancel" else PanoramaCaptureError):
                await asyncio.wait_for(operation, timeout=1)
            navigator.locate.assert_not_awaited()
            assert navigator.trace[-1]["state"] == "pending"
        else:
            await asyncio.wait_for(operation, timeout=1)
            navigator.locate.assert_awaited_once()
            assert navigator.trace[-1]["state"] == "observed"
        assert frame_finished.is_set()

    asyncio.run(run())


@pytest.mark.parametrize("failure", [None, "position", "localization", "cancel"])
def test_stopped_preparation_overlaps_reads_and_drains_observation_on_failure(failure):
    async def run():
        position_started = asyncio.Event()
        observation_started = asyncio.Event()
        observation_finished = asyncio.Event()
        blocked = asyncio.Event()

        async def position():
            position_started.set()
            await observation_started.wait()
            if failure == "position":
                raise PanoramaCaptureError("position_unavailable")
            if failure == "cancel":
                await blocked.wait()
            return {"pan": .25}

        scanner = SimpleNamespace(camera=SimpleNamespace(position=position), physical_state="stopped",
                                  _check=lambda: None, last_pose=None)
        navigator = VisualNavigator(scanner, None)

        async def locate():
            observation_started.set()
            try:
                await position_started.wait()
                if failure == "localization":
                    raise PanoramaCaptureError("panorama_visual_support_insufficient")
                if failure in {"position", "cancel"}:
                    await blocked.wait()
                return {"status": "localized"}
            finally:
                observation_finished.set()

        navigator.locate = locate
        task = asyncio.create_task(navigator.prepare_stopped_view())
        await asyncio.wait_for(observation_started.wait(), timeout=1)
        if failure == "cancel":
            task.cancel()
            with pytest.raises(asyncio.CancelledError):
                await task
        elif failure:
            with pytest.raises(PanoramaCaptureError) as error:
                await asyncio.wait_for(task, timeout=1)
            assert error.value.code == ("position_unavailable" if failure == "position"
                                        else "panorama_visual_support_insufficient")
        else:
            await asyncio.wait_for(task, timeout=1)
            assert scanner.last_pose == {"pan": .25}
        assert observation_finished.is_set()
        assert navigator.commands == 0

    asyncio.run(run())


@pytest.mark.parametrize("argument", ["native_destination", "native_ray", "native_references"])
def test_aim_rejects_retired_native_shortcuts_without_camera_io(argument):
    navigator = VisualNavigator(SimpleNamespace(), SimpleNamespace())
    navigator.locate = AsyncMock()
    with pytest.raises(TypeError):
        asyncio.run(navigator.aim([1, 0, 0], **{argument: []}))
    navigator.locate.assert_not_awaited()


@pytest.mark.parametrize("limit", [0, -1, 13, True, float("nan"), float("inf")])
def test_aim_cannot_relax_arrival_limit(limit):
    navigator = VisualNavigator(SimpleNamespace(), SimpleNamespace())
    navigator.locate = AsyncMock()
    with pytest.raises(PanoramaCaptureError, match="invalid_arrival_limit"):
        asyncio.run(navigator.aim([1, 0, 0], maximum_error_pixels=limit))
    navigator.locate.assert_not_awaited()


def test_stopped_preparation_refuses_unconfirmed_motion():
    scanner = SimpleNamespace(physical_state="unknown", _check=lambda: None)
    navigator = VisualNavigator(scanner, None)
    with pytest.raises(PanoramaCaptureError, match="stop_unconfirmed"):
        asyncio.run(navigator.prepare_stopped_view())


@pytest.mark.parametrize("matrix", [np.array([[-2.0, 0.2], [0.1, 1.5]]), np.array([[2.0], [0.1]])])
def test_correction_measures_command_sign_and_reduces_controllable_error(matrix):
    error = matrix @ np.ones(matrix.shape[1]) * 0.1
    step = correction_step(matrix, error)
    assert np.linalg.norm(error + matrix @ step) < np.linalg.norm(error) * 0.25
    assert max(abs(step)) <= MAXIMUM_NAVIGATION_PULSE_SECONDS


@pytest.mark.parametrize(
    "matrix", [np.zeros((2, 2)), np.array([[1.0, 1.0], [1.0, 1.0]]), np.array([[np.nan], [1.0]])]
)
def test_unobservable_axis_response_never_returns_a_command(matrix):
    with pytest.raises(PanoramaCaptureError, match="visual_response_unavailable"):
        correction_step(matrix, np.array([1.0, 1.0]))


@pytest.mark.parametrize('changes', [
    {'verified': False}, {'support_scope': 'localized_command_transition'},
    {'inliers': 95}, {'overlap': .74}, {'target_features': 79},
    {'source_features': None}, {'analysis_size': []}, {'displacement': float('nan')},
])
def test_longer_navigation_pulse_requires_strong_distributed_overlap(changes):
    match = {'verified': True, 'support_scope': 'distributed_scene', 'inliers': 120,
             'overlap': .9, 'source_features': 100, 'target_features': 100,
             'analysis_size': [960, 540], 'displacement': 70.}
    assert _qualified_navigation_pulse_limit(.12, match) == .6
    assert _qualified_navigation_pulse_limit(.6, match) == 1.2
    assert _qualified_navigation_pulse_limit(.6, {**match, **changes}) == .6


def test_navigation_duration_adapts_to_diagonal_displacement_and_never_exceeds_scanner_limit():
    match = {'verified': True, 'support_scope': 'distributed_scene', 'inliers': 120,
             'overlap': .8, 'source_features': 100, 'target_features': 100,
             'analysis_size': [960, 540], 'displacement': 200.}
    assert _qualified_navigation_pulse_limit(.6, match) == pytest.approx(.648)
    assert _qualified_navigation_pulse_limit(1.2, {**match, 'displacement': 5.}) == 1.2


@pytest.mark.parametrize('duration', [.6, 1.2])
@pytest.mark.parametrize('calibrated', [False, True])
def test_extended_navigation_pulse_uses_existing_fresh_image_precondition(duration, calibrated):
    import time
    frame = {'received_monotonic': time.monotonic()}
    calls = []

    async def persist():
        pass

    async def pulse(axis, sign, seconds, **options):
        calls.append(options)
        return {'frame': frame, 'stable': True, 'match': {}}

    scanner = SimpleNamespace(last_frame=frame, checkpoint={}, _check=lambda: None,
                              _persist=persist, _pulse=pulse, capabilities={'velocity_supported': True},
                              physical_state='stopped')
    estimator = lambda before, after: None
    navigator = VisualNavigator(scanner, SimpleNamespace(calibrated_transition=estimator) if calibrated else None)
    asyncio.run(navigator._pulse('pan', duration))
    expected = {'expected_frame': frame} if duration > .6 else {}
    if calibrated:
        expected['transition_estimator'] = estimator
    assert calls == [expected]


@pytest.mark.parametrize("shifted", [False, True])
def test_target_guard_survives_persistence_wait_and_is_removed_after_rejection(shifted):
    import time
    from toposync_ext_cameras.panorama_navigation import _TargetDispatchChanged
    current = [True]
    dispatched = []
    camera = SimpleNamespace(dispatch_guard=None)
    frame = {"received_monotonic": time.monotonic()}

    def guard():
        if not current[0]:
            if shifted:
                raise _TargetDispatchChanged("target_shifted", .5, 9.)
            raise PanoramaCaptureError("attention_target_lost")

    async def persist():
        current[0] = False

    async def pulse(*args, **options):
        if camera.dispatch_guard is not None:
            camera.dispatch_guard()
        dispatched.append(args)
        return {"frame": frame}

    scanner = SimpleNamespace(camera=camera, last_frame=frame, checkpoint={}, _check=lambda: None,
        _persist=persist, _pulse=pulse, capabilities={"velocity_supported": True}, physical_state="stopped")
    navigator = VisualNavigator(scanner, None)
    navigator.dispatch_guard = guard
    with pytest.raises(PanoramaCaptureError, match="attention_target_changed_before_dispatch" if shifted else "attention_target_lost"):
        asyncio.run(navigator._pulse("pan", .1))
    assert dispatched == [] and camera.dispatch_guard is None
    if shifted:
        assert navigator.trace[-1]["dispatch_rejection"] == {
            "reason": "target_shifted", "frame_age_seconds": .5, "target_shift_pixels": 9.}
        assert navigator.trace[-1]["state"] == "rejected_before_transport"


def test_cancelled_navigation_pulse_records_interruption_without_claiming_transport_outcome():
    import time
    previous_guard = lambda: None
    camera = SimpleNamespace(dispatch_guard=previous_guard)

    async def persist():
        pass

    async def pulse(*args, **options):
        raise asyncio.CancelledError()

    scanner = SimpleNamespace(camera=camera, last_frame={"received_monotonic": time.monotonic()},
        checkpoint={}, _check=lambda: None, _persist=persist, _pulse=pulse,
        capabilities={"velocity_supported": True}, physical_state="stopped")
    navigator = VisualNavigator(scanner, None)
    navigator.dispatch_guard = lambda: None
    with pytest.raises(asyncio.CancelledError):
        asyncio.run(navigator._pulse("pan", .12))
    assert camera.dispatch_guard is previous_guard
    command, = scanner.checkpoint["navigation_commands"]
    assert command["state"] == "interrupted"
    assert command["failure_code"] == "capture_cancelled"
    assert "command_outcome" not in command
    assert "stationary_verified" not in command


@pytest.mark.parametrize("failure", [None, "small", "small_pose", "stationary", "support", "overlap", "nonfinite", "cancel"])
@pytest.mark.parametrize("speed,duration", [(.2, .12), (.2, .24), (.1, .6), (.05, .6), (.025, .6)])
def test_velocity_qualification_updates_default_gain_only_after_observed_success(failure, speed, duration):
    import time
    lens = {"width": 960, "height": 540, "fx": 560, "fy": 560,
        "cx": 479.5, "cy": 269.5, "distortion": []}
    match = {"verified": True, "support_scope": "distributed_scene", "overlap": .9,
        "analysis_size": [960, 540], "homography": [[1., 0, 4.], [0, 1., 0], [0, 0, 1.]]}
    if failure == "small": match["homography"][0][2] = .5
    if failure == "support": match["support_scope"] = "localized_command_transition"
    if failure == "overlap": match["overlap"] = .7
    baseline = {"received_monotonic": time.monotonic(), "capture_evidence": {"sequence": 1}}
    observed = {"received_monotonic": time.monotonic(), "capture_evidence": {"sequence": 2}}
    calls = []

    async def pulse(axis, sign, duration, **options):
        calls.append((axis, sign, duration, options))
        if failure == "cancel": raise asyncio.CancelledError()
        return {"frame": observed, "stable": True, "stationary": failure == "stationary", "match": match}

    scanner = SimpleNamespace(last_frame=baseline, checkpoint={}, _check=lambda: None,
        _persist=AsyncMock(), _pulse=pulse, capabilities={"velocity_supported": True}, physical_state="stopped")
    navigator = VisualNavigator(scanner, SimpleNamespace(lens=lens))
    navigator.response["pan"] = np.array([.1, .2])
    navigator.locate = AsyncMock(return_value={"rotation_matrix": np.eye(3)})
    navigator._error = lambda target, located: np.array([0., 0.]) if not calls else np.array([
        float("nan") if failure == "nonfinite" else .002 if failure == "small_pose" else .008, 0.])
    if failure:
        with pytest.raises(asyncio.CancelledError if failure == "cancel" else PanoramaCaptureError):
            asyncio.run(navigator.qualify_velocity("pan", -1, speed, duration))
        assert navigator.trace[-1]["response_qualified"] is False
    else:
        result = asyncio.run(navigator.qualify_velocity("pan", -1, speed, duration))
        assert result["response_qualified"] is True
        assert result["response"] == pytest.approx([-.008/duration, 0.])
        assert result["duration_seconds"] == duration
        assert result["capture_evidence"] == {"sequence": 2}
        assert result["speed"] == speed and result["direction"] == -1
    command = navigator.trace[-1]
    assert command["response_before"]["capture_evidence"] == {"sequence": 1}
    assert command["response_before"]["rotation_matrix"] == np.eye(3).tolist()
    if failure != "cancel":
        assert command["response_after"]["capture_evidence"] == {"sequence": 2}
        observed["capture_evidence"]["sequence"] = 999
        assert command["response_after"]["capture_evidence"] == {"sequence": 2}
    else:
        assert "response_after" not in command
    baseline["capture_evidence"]["sequence"] = 998
    assert command["response_before"]["capture_evidence"] == {"sequence": 1}
    assert callable(calls[0][3].pop("frame_observer"))
    assert calls[0][3].pop("preserve_probe_replay") is True
    assert calls == [("pan", -1, duration, {"speed": speed, "expected_frame": baseline} if speed != .1 else {"expected_frame": baseline})]
    assert navigator.response["pan"] == pytest.approx([-.008 / duration, 0.] if speed == .1 and not failure else [.1, .2])


@pytest.mark.parametrize("speed,duration", [(.025, .601), (.05, .601), (.05, 1.2), (.099, .6)])
def test_fine_velocity_probe_cannot_borrow_default_speed_capacity(speed, duration):
    navigator = VisualNavigator(SimpleNamespace(physical_state="stopped"), None)
    navigator.locate = AsyncMock()
    navigator._pulse = AsyncMock()
    navigator.pulse_limits["pan"] = 1.2
    with pytest.raises(PanoramaCaptureError, match="invalid_velocity"):
        asyncio.run(navigator.qualify_velocity("pan", 1, speed, duration))
    navigator.locate.assert_not_awaited()
    navigator._pulse.assert_not_awaited()


@pytest.mark.parametrize("direction", [-1, 1])
@pytest.mark.parametrize("distributed_support", [False, True])
def test_default_velocity_preparation_reuses_measured_response_and_overlap_budget(direction, distributed_support):
    import time
    lens = {"width": 960, "height": 540, "fx": 560, "fy": 560, "cx": 479.5, "cy": 269.5}
    match = {"verified": True, "support_scope": "distributed_scene", "overlap": .9,
        "analysis_size": [960, 540], "homography": [[1., 0, -direction * 56.], [0, 1., 0], [0, 0, 1.]],
        "inliers": 120 if distributed_support else 95, "source_features": 140, "target_features": 140,
        "displacement": 56.}
    calls = []
    async def pulse(axis, sign, duration, **options):
        calls.append((axis, sign, duration, options))
        return {"frame": {"received_monotonic": time.monotonic(), "capture_evidence": {"sequence": 2}},
            "stable": True, "match": match}
    scanner = SimpleNamespace(last_frame={"received_monotonic": time.monotonic()}, checkpoint={},
        _check=lambda: None, _persist=AsyncMock(), _pulse=pulse,
        capabilities={"velocity_supported": True}, physical_state="stopped")
    navigator = VisualNavigator(scanner, SimpleNamespace(lens=lens))
    navigator.locate = AsyncMock(return_value={"rotation_matrix": np.eye(3)})
    navigator._error = lambda *_: np.array([-direction * .1, 0.]) if calls else np.zeros(2)
    baseline = scanner.last_frame
    result = asyncio.run(navigator.qualify_velocity("pan", direction, .1, .6))
    assert callable(calls[0][3].pop("frame_observer"))
    assert calls[0][3].pop("expected_frame") is baseline
    assert calls[0][3].pop("preserve_probe_replay") is True
    assert calls == [("pan", direction, .6, {})]
    assert result["response_qualified"] is True
    assert navigator.response["pan"] == pytest.approx([-.1 / .6, 0.])
    assert navigator.direction_responses[("pan", direction)][0] == .6
    assert navigator.direction_responses[("pan", direction)][1] == pytest.approx([-direction * .1, 0.])
    assert navigator.pulse_limits["pan"] == (1.2 if distributed_support else .6)
    assert result["following_pulse_limit_seconds"] == navigator.pulse_limits["pan"]


def test_navigation_consumes_confirmed_fresh_observation_without_renewing_ranked_frame():
    import time
    ranked = {'received_monotonic': time.monotonic(), 'sequence': 1}
    confirmed = {'received_monotonic': time.monotonic(), 'sequence': 4}

    async def persist():
        pass

    async def pulse(*_args, **_options):
        return {'frame': ranked, 'observation_frame': confirmed, 'stable': True, 'match': {}}

    scanner = SimpleNamespace(last_frame=ranked, checkpoint={}, _check=lambda: None,
                              _persist=persist, _pulse=pulse, capabilities={'velocity_supported': True},
                              physical_state='stopped')
    original_timestamp = ranked['received_monotonic']
    asyncio.run(VisualNavigator(scanner, None)._pulse('pan', .6))
    assert scanner.last_frame is confirmed
    assert ranked['received_monotonic'] == original_timestamp


def test_route_uses_only_existing_verified_overlaps_and_handles_cycles():
    localizer = SimpleNamespace(
        references=[{"id": name} for name in "abcd"],
        model={"overlap_links": [["a", "b"], ["b", "c"], ["c", "a"], ["unknown", "d"]]},
    )
    assert reference_path(localizer, "a", "c") == ["a", "c"]
    assert reference_path(localizer, "a", "d") is None
    assert reference_path(localizer, "a", "a") == ["a"]


def test_target_arrival_uses_image_measurement_instead_of_pose_prediction(tmp_path):
    random = np.random.default_rng(271)
    image = cv2.GaussianBlur(random.integers(0, 255, (540, 960), np.uint8), (5, 5), 1)
    path = tmp_path / "photograph.png"
    cv2.imwrite(str(path), image)
    lens = {"width": 960, "height": 540, "fx": 650, "fy": 650, "cx": 479.5, "cy": 269.5}
    localizer = PanoramaLocalizer(
        {"lens": lens, "captures": [{"id": "one", "rotation_matrix": np.eye(3).tolist()}]},
        [{"id": "one", "path": str(path)}],
    )
    # External image translation simulates pose-estimation error. The predicted
    # target is still at the centre; the observed texture is over twenty pixels away.
    current = cv2.warpAffine(image, np.float32([[1, 0, 18], [0, 1, -12]]), (960, 540))
    measured = localizer.measure_target(current, {"rotation_matrix": np.eye(3).tolist()}, [1, 0, 0])
    assert measured is not None
    assert measured["error_pixels"] == pytest.approx([18, -12], abs=0.1)
    assert measured["center_error_pixels"] > MAXIMUM_LIVE_CENTER_ERROR_PIXELS
    assert (
        localizer.measure_target(
            np.zeros_like(image), {"rotation_matrix": np.eye(3).tolist()}, [1, 0, 0]
        )
        is None
    )


def test_localized_axis_measurement_keeps_pixels_angles_and_motor_units_separate():
    lens = {"width": 960, "height": 540, "fx": 650, "fy": 650, "cx": 479.5, "cy": 269.5}
    located = {
        "rotation_matrix": np.eye(3).tolist(),
        "reference_id": "reference",
        "analysis_width": 960,
        "validation_matches": 24,
        "validation_p95_pixels": 1.5,
        "inlier_fraction": 0.8,
    }
    measured = localized_axis_measurement([1, 0, 0], lens, located)
    assert measured == {
        "method": "localized_optical_axis",
        "evidence": "held_out_feature_localization",
        "error_pixels": [0.0, 0.0],
        "center_error_pixels": 0.0,
        "analysis_width": 960.0,
        "validation_matches": 24,
        "validation_p95_pixels": 1.5,
        "inlier_fraction": 0.8,
        "reference_id": "reference",
    }
    assert localized_axis_measurement(
        [1, 0, 0], lens, {**located, "validation_p95_pixels": 8.1}
    ) is None


def test_navigation_accepts_qualified_localized_optical_axis_without_a_motor_command():
    import time

    lens = {"width": 960, "height": 540, "fx": 650, "fy": 650, "cx": 479.5, "cy": 269.5}
    reference = {"id": "reference", "rotation_matrix": np.eye(3).tolist()}

    class Scanner:
        capabilities = {"axes": {"pan": True, "tilt": True}}
        checkpoint = {}
        last_pose = {}
        last_frame = {
            "image": np.zeros((540, 960), np.uint8),
            "received_monotonic": time.monotonic(),
            "capture_evidence": {"capture_instance": "test", "generation": 1, "sequence": 1},
        }

        def _check(self):
            pass

    class Localizer:
        references = [reference]
        model = {"overlap_links": []}

        def __init__(self):
            self.lens = lens

        def target_reference(self, _ray):
            return reference

        def locate(self, *_args):
            return {
                "status": "localized",
                "rotation_matrix": np.eye(3).tolist(),
                "reference_id": "reference",
                "analysis_width": 960,
                "validation_matches": 24,
                "validation_p95_pixels": 1.5,
                "inlier_fraction": 0.8,
            }

        def measure_target(self, *_args):
            return None

    result = asyncio.run(VisualNavigator(Scanner(), Localizer()).aim([1, 0, 0]))
    assert result["verified"] is True
    assert result["commands"] == 0
    assert result["measurement"]["method"] == "localized_optical_axis"


def test_navigation_checks_fresh_image_arrival_before_rejecting_a_small_response():
    import time

    lens = {"width": 960, "height": 540, "fx": 650, "fy": 650, "cx": 479.5, "cy": 269.5}
    reference = {"id": "reference", "rotation_matrix": np.eye(3).tolist()}

    class Scanner:
        capabilities = {
            "relative_supported": True,
            "axes": {"pan": True, "tilt": True},
        }
        checkpoint = {}
        last_pose = {}
        pulses = 0
        last_frame = {
            "image": np.zeros((540, 960), np.uint8),
            "received_monotonic": time.monotonic(),
            "capture_evidence": {"capture_instance": "test", "generation": 1, "sequence": 1},
        }

        def _check(self):
            pass

        async def _persist(self):
            pass

        async def _pulse(self, *_args, **_kwargs):
            self.pulses += 1
            self.last_frame = {
                **self.last_frame,
                "received_monotonic": time.monotonic(),
                "capture_evidence": {
                    "capture_instance": "test",
                    "generation": 1,
                    "sequence": self.pulses + 1,
                },
            }
            return {"frame": self.last_frame, "pose": {}}

    scanner = Scanner()

    class Localizer:
        references = [reference]
        model = {"overlap_links": []}

        def __init__(self):
            self.lens = lens

        def target_reference(self, _ray):
            return reference

        def locate(self, *_args):
            angle = .001 * scanner.pulses
            c, s = np.cos(angle), np.sin(angle)
            return {
                "status": "localized",
                "rotation_matrix": [[c, 0, s], [0, 1, 0], [-s, 0, c]],
                "reference_id": "reference",
                "analysis_width": 960,
                "validation_matches": 24,
                "validation_p95_pixels": 1.5,
                "inlier_fraction": 0.8,
            }

        def measure_target(self, *_args):
            if scanner.pulses == 0:
                return None
            return {
                "method": "target_patch_correlation",
                "error_pixels": [0.0, 0.0],
                "center_error_pixels": 0.0,
                "analysis_width": 960,
            }

    result = asyncio.run(VisualNavigator(scanner, Localizer()).aim([1, 0.02, 0]))
    assert result["verified"] is True
    assert result["commands"] == 1
    assert result["measurement"]["method"] == "target_patch_correlation"
    assert result["frame_geometry"]["capture_evidence"]["sequence"] == 2
    assert result["frame_geometry"]["rotation_matrix"][0][2] == pytest.approx(np.sin(.001))


def test_navigation_without_frame_identity_does_not_probe_a_motor():
    class Scanner:
        last_frame = {"image": np.zeros((32, 32), np.uint8), "received_monotonic": 0}
        checkpoint = {}

        async def _reference_window(self):
            import time

            self.last_frame["received_monotonic"] = time.monotonic()
            return self.last_frame

        def _check(self):
            pass

    localizer = SimpleNamespace(
        locate=lambda *args: {"status": "unlocalized", "reason": "panorama_frame_identity_missing"}
    )
    navigator = VisualNavigator(Scanner(), localizer)
    with pytest.raises(PanoramaCaptureError, match="panorama_frame_identity_missing"):
        asyncio.run(navigator.aim([1, 0, 0]))
    assert navigator.commands == 0


@pytest.mark.parametrize("target_yaw,inverted", [(0.12, False), (0.95, True)])
@pytest.mark.parametrize("continuous", [False, True])
@pytest.mark.parametrize("nearby_departure", [False, True])
@pytest.mark.parametrize("native_kind", [None, "preset", "absolute", "visual_preset", "visual_absolute"])
def test_navigation_converges_or_refuses_unattainable_motor_precision(target_yaw, inverted, continuous, nearby_departure, native_kind):
    import math
    import time

    visual_optics = bool(native_kind and native_kind.startswith("visual_"))
    native_kind = native_kind.removeprefix("visual_") if native_kind else None
    # Physical plant: yaw/height respond with unknown signs and cross coupling.
    class Plant:
        angles = np.zeros(2)
        commands = []
        capabilities = {"continuous_supported": continuous, "velocity_supported": continuous,
                        "relative_supported": not continuous,
                        "axes": {"pan": True, "tilt": True}}
        checkpoint = {}
        last_frame = None
        last_pose = {}
        physical_state = "stopped"
        native_calls = 0

        def _check(self):
            pass

        async def _persist(self):
            pass

        async def _reference_window(self):
            self.last_frame = {
                "image": np.zeros((540, 960), np.uint8),
                "received_monotonic": time.monotonic(),
                "capture_evidence": {
                    "capture_instance": "simulator",
                    "generation": 1,
                    "sequence": len(self.commands) + self.native_calls + 1,
                },
            }
            return self.last_frame

        async def refresh_stopped_frame(self):
            return await self._reference_window()

        async def return_to(self, destination):
            assert destination["kind"] == native_kind
            self.native_calls += 1
            # Native coordinates/presets repeat with a physical offset; only
            # the image model below observes the true resulting orientation.
            self.angles = np.array([target_yaw - .06, .03])
            return {"accepted": True}

        async def _move(self, command, **options):
            await command()
            return {"frame": await self._reference_window(), "pose": {}, "stable": True}

        async def _pulse(self, axis, sign, amount, **_options):
            self.commands.append((axis, sign * amount))
            response = np.array([[-0.85 if inverted else 0.85, 0.06], [0.04, 0.75]])
            self.angles += response[:, 0 if axis == "pan" else 1] * sign * amount * (_options.get("speed", .1) / .1)
            return {"frame": await self._reference_window(), "pose": {}}

    def basis(yaw, height):
        c, s, ch, sh = math.cos(yaw), math.sin(yaw), math.cos(height), math.sin(height)
        return np.array([[-s, sh * c, ch * c], [c, sh * s, ch * s], [0, -ch, sh]])

    origin = basis(0, 0)
    plant = Plant()
    plant.camera = SimpleNamespace(return_to=plant.return_to, verify_return_optical_state=AsyncMock())
    lens = {"width": 960, "height": 540, "fx": 650, "fy": 650, "cx": 479.5, "cy": 269.5}
    references = [
        {"id": str(i), "rotation_matrix": (origin.T @ basis(yaw, 0)).tolist()}
        for i, yaw in enumerate([0, 0.35, 0.7, 1.05])
    ]

    class Localizer:
        def locate(self, *_args):
            return {
                "status": "localized",
                "rotation_matrix": (origin.T @ basis(*plant.angles)).tolist(),
                "capture_evidence": plant.last_frame["capture_evidence"].copy(),
                "analysis_width": 960, "validation_matches": 20,
                "validation_p95_pixels": 1, "inlier_fraction": .9,
                "reference_id": str(
                    int(np.argmin(abs(np.array([0, 0.35, 0.7, 1.05]) - plant.angles[0])))
                ),
            }

        def target_reference(self, ray):
            return references[
                int(np.argmin(abs(np.array([0, 0.35, 0.7, 1.05]) - math.atan2(ray[1], ray[0]))))
            ]

        def measure_target(self, image, located, ray):
            # Independent pinhole measurement from the simulator's true pose.
            local = basis(*plant.angles).T @ ray
            error = 650 * local[:2] / local[2]
            return {
                "center_error_pixels": float(np.linalg.norm(error)),
                "error_pixels": error.tolist(),
                "analysis_width": 960,
            }

    localizer = Localizer()
    localizer.references, localizer.lens = references, lens
    localizer.model_digest = "a" * 64
    localizer.model = {"overlap_links": [["0", "1"], ["1", "2"], ["2", "3"]]}
    target = basis(target_yaw, 0.05)[:, 2]

    async def run():
        await plant._reference_window()
        navigator = VisualNavigator(plant, localizer)
        if nearby_departure:
            plant.angles = np.array([target_yaw * .8, 0])
            await plant._reference_window()
        if native_kind:
            optical_policy = ({"optical_validation": {"mode": "visual_model", "model_sha256": localizer.model_digest}}
                              if visual_optics else {})
            result = await navigator.approach_reference(
                {"kind": native_kind, "preserve_zoom": True, "pan": .2, "tilt": .3, **optical_policy}, target)
            assert result["native_measurement"]["center_error_pixels"] > MAXIMUM_LIVE_CENTER_ERROR_PIXELS
            assert result["measurement"]["center_error_pixels"] <= MAXIMUM_LIVE_CENTER_ERROR_PIXELS
            assert result["refinement_commands"] == len(plant.commands)
            assert result["command"] == 1
            assert navigator.commands == len(plant.commands) + 1
            assert navigator.trace[0]["native_measurement"] != result["measurement"]
            if visual_optics:
                plant.camera.verify_return_optical_state.assert_not_awaited()
                assert result["native_optical_validation"]["capture_evidence"]["sequence"] == 2
                assert result["optical_validation"]["capture_evidence"] == result["capture_evidence"]
                assert result["optical_validation"]["capture_evidence"]["sequence"] > 2
                assert result["optical_validation"]["model_sha256"] == localizer.model_digest
            return result
        return await navigator.aim(target, maximum_error_pixels=3 if nearby_departure else 12)

    if continuous:
        # A high fixed speed may still exceed the accepted image-space arrival
        # tolerance. It must either arrive from fresh pixels or refuse the move.
        try:
            result = asyncio.run(run())
        except PanoramaCaptureError as error:
            assert error.code == "visual_control_resolution_unverified"
        else:
            assert result["verified"]
            assert result["measurement"]["center_error_pixels"] <= MAXIMUM_LIVE_CENTER_ERROR_PIXELS
        assert all(abs(amount) >= .05 for _, amount in plant.commands)
        assert len(plant.commands) <= 64
        return
    result = asyncio.run(run())
    assert result["verified"]
    assert result["measurement"]["center_error_pixels"] <= MAXIMUM_LIVE_CENTER_ERROR_PIXELS
    assert 0 < len(plant.commands) <= 16
    assert max(abs(command[1]) for command in plant.commands) <= MAXIMUM_NAVIGATION_PULSE_SECONDS
    assert plant.angles == pytest.approx(
        [target_yaw, 0.05], abs=MAXIMUM_LIVE_CENTER_ERROR_PIXELS / 650 * 1.1
    )


@pytest.mark.parametrize("stopped", [True, False])
def test_navigation_does_not_invent_support_for_a_fine_velocity(stopped):
    lens = {"width": 960, "height": 540, "fx": 573.3, "fy": 573.3, "cx": 479.5, "cy": 269.5}
    reference = {"id": "reference", "rotation_matrix": np.eye(3).tolist()}
    scanner = SimpleNamespace(capabilities={"velocity_supported": True, "axes": {"pan": True}},
        checkpoint={}, last_frame={"capture_evidence": {}}, physical_state="stopped" if stopped else "unknown")
    localizer = SimpleNamespace(lens=lens, references=[reference], model={"overlap_links": []}, target_reference=lambda _: reference)
    class Navigator(VisualNavigator):
        async def locate(self):
            return {**reference, "reference_id": "reference"}
        def _error(self, *_):
            return np.array([-.005886505, 0.])
        async def _target_measurement(self, *_):
            return {"error_pixels": [-3.375, 0.], "center_error_pixels": 3.375, "analysis_width": 960}
        async def _pulse(self, *args, **kwargs):
            pytest.fail("No normalized fine velocity has been announced")
    navigator = Navigator(scanner, localizer)
    navigator.response = {"pan": np.array([-.28619564, 0.])}
    with pytest.raises(PanoramaCaptureError, match="visual_control_resolution_unverified"):
        asyncio.run(navigator.aim([1, 0, 0], maximum_error_pixels=3))
    assert navigator.commands == 0


def test_minimum_pulse_is_used_only_when_observed_response_predicts_improvement():
    # Ideal correction is 22 ms, but a 50 ms pulse still improves this error.
    response = np.array([[.28], [0]])
    command = correction_step(response, np.array([-.008, .001]), minimum=.05)
    assert command == pytest.approx([.05])
    assert np.linalg.norm(np.array([-.008, .001]) + response @ command) < .0081
    # A smaller residual cannot justify the same minimum pulse. Stop instead.
    assert correction_step(response, np.array([-.002, .001]), minimum=.05) == pytest.approx([0])


def test_continuous_micro_pulse_uses_legal_duration_and_bounded_velocity():
    plan = _continuous_pulse_plan(
        np.array([-320.0, 0.0]), np.array([4.0, 0.0]), 0.01
    )
    assert plan is None
    assert _continuous_pulse_plan(np.array([-80., 0.]), np.array([4., 0.]), .04,
                                  measured_speed=.025) == pytest.approx((.05, .025, .05))
    assert _continuous_pulse_plan(
        np.array([-20.0, 0.0]), np.array([4.0, 0.0]), 0.01
    ) is None
    assert _continuous_pulse_plan(
        np.array([-320.0, 0.0]), np.array([4.0, 0.0]), 0.08
    ) == pytest.approx((0.08, 0.1, 0.08))


@pytest.mark.parametrize("direction", [-1, 1])
def test_fine_pulse_quantization_does_not_plan_a_target_crossing(direction):
    # Frente return: the 50 ms floor at default speed overshot the requested correction.
    error = direction * np.array([3.1869606454823156, .07042337115018427])
    response = np.array([-.12022948398630345, -.0013143753309662071]) * 573.3
    requested = direction * .03695734173046558
    plan = _continuous_pulse_plan(response, error, requested)
    assert plan is None


def test_reference_correction_uses_committed_observation_before_and_after_pulse(monkeypatch):
    from toposync_ext_cameras import panorama_navigation as navigation

    def frame(error, sequence):
        return {"image": np.full((2, 2), error), "capture_evidence": {"sequence": sequence}}

    photograph, observation = frame(30., 1), frame(25., 2)
    captured_after, observed_after = frame(6., 3), frame(2., 4)
    scanner = SimpleNamespace(checkpoint={}, physical_state="stopped", last_frame=observation,
        capabilities={"velocity_supported": True, "axes": {"pan": True}})

    def match(reference, image):
        error = float(image[0, 0])
        return {"verified": True, "overlap": .99, "displacement": abs(error), "shift_x": error, "shift_y": 0.}

    async def direction(axis, current, comparison):
        assert current is scanner.last_frame is observation
        assert comparison["displacement"] == 25.
        return 1

    async def pulse(axis, sign, duration, **options):
        assert options["expected_frame"] is observation
        scanner.last_frame = observed_after
        return {"frame": captured_after, "observation_frame": observed_after}

    scanner._pulse = AsyncMock(side_effect=pulse)
    monkeypatch.setattr(navigation, "_match", match)
    result = asyncio.run(navigation.correct_reference(scanner, np.zeros((2, 2)),
        {"frame": photograph, "observation_frame": observation}, direction_provider=direction))
    assert result["frame"] is observed_after
    assert scanner._pulse.await_count == 1
    correction, = scanner.checkpoint["return_corrections"]
    assert correction["before_pixels"] == 25.
    assert correction["after_pixels"] == 2.
    assert scanner.checkpoint["return_correction_state"] == "complete"


def test_reference_return_qualifies_lower_velocity_from_the_resulting_image(monkeypatch):
    from toposync_ext_cameras import panorama_navigation as navigation

    state = np.array([30.0, 0.0])
    commands = []

    def match(reference, image):
        return {
            "verified": True,
            "overlap": 1.0,
            "displacement": float(np.linalg.norm(state)),
            "shift_x": float(state[0]),
            "shift_y": float(state[1]),
        }

    async def pulse(axis, sign, amount, **options):
        speed = options.get("speed", 0.1)
        equivalent_amount = sign * amount * speed / 0.1
        commands.append((axis, sign, amount, speed, equivalent_amount))
        state[0] += -325 * equivalent_amount
        return {"frame": {"image": np.zeros((1, 1), np.uint8)}}

    monkeypatch.setattr(navigation, "_match", match)
    scanner = SimpleNamespace(
        checkpoint={}, physical_state="stopped",
        capabilities={
            "defaults": {"continuous": "normalized"},
            "spaces": {"continuous": [{"uri": "normalized", "normalized": True,
                "x": {"min": -1., "max": 1.}, "y": {"min": -1., "max": 1.}}]},
            "continuous_supported": True,
            "velocity_supported": True,
            "axes": {"pan": True, "tilt": True},
        },
        _pulse=pulse,
    )
    asyncio.run(
        navigation.correct_reference(
            scanner,
            np.zeros((1, 1), np.uint8),
            {"frame": {"image": np.zeros((1, 1), np.uint8)}},
        )
    )
    assert [command[:4] for command in commands] == [
        ("pan", 1, 0.08, 0.1),
        ("pan", 1, 0.05, 0.025),
    ]
    assert [command[4] for command in commands] == pytest.approx([0.08, 0.0125])
    assert np.linalg.norm(state) <= 3
    correction = scanner.checkpoint["return_corrections"][-1]
    assert correction["prediction_basis"] is None
    assert correction["expected_shift_delta"] is None
    assert correction["kind"] == "velocity_probe"
    assert correction["velocity_measured"] is False
    assert "response_ratio" not in correction
    assert correction["response_vector"] == pytest.approx([-81.25, 0.])


@pytest.mark.parametrize(
    "lower_velocity_behavior, expected_reason",
    [
        ("ignored", "visual_response_unavailable"),
        ("quantized_to_default", "visual_error_increased"),
    ],
)
def test_reference_return_stops_after_unqualified_lower_velocity(
    monkeypatch, lower_velocity_behavior, expected_reason
):
    from toposync_ext_cameras import panorama_navigation as navigation

    state = np.array([30.0, 0.0])
    commands = []

    def match(reference, image):
        return {
            "verified": True,
            "overlap": 1.0,
            "displacement": float(np.linalg.norm(state)),
            "shift_x": float(state[0]),
            "shift_y": float(state[1]),
        }

    async def pulse(axis, sign, amount, **options):
        speed = options.get("speed", 0.1)
        commands.append((axis, sign, amount, speed))
        if len(commands) == 1:
            effective_amount = sign * amount
        elif lower_velocity_behavior == "ignored":
            effective_amount = 0.0
        else:
            effective_amount = sign * amount
        state[0] += -325 * effective_amount
        return {"frame": {"image": np.zeros((1, 1), np.uint8)}}

    monkeypatch.setattr(navigation, "_match", match)
    scanner = SimpleNamespace(
        checkpoint={}, physical_state="stopped",
        capabilities={
            "defaults": {"continuous": "normalized"},
            "spaces": {"continuous": [{"uri": "normalized", "normalized": True,
                "x": {"min": -1., "max": 1.}, "y": {"min": -1., "max": 1.}}]},
            "velocity_supported": True,
            "axes": {"pan": True, "tilt": True},
        },
        _pulse=pulse,
    )
    asyncio.run(
        navigation.correct_reference(
            scanner,
            np.zeros((1, 1), np.uint8),
            {"frame": {"image": np.zeros((1, 1), np.uint8)}},
        )
    )
    assert len(commands) == 2
    correction = scanner.checkpoint["return_corrections"][-1]
    assert correction["reason"] == expected_reason
    assert correction["response_qualified"] is False


def test_axis_response_is_aged_from_its_own_latest_measurement():
    import time
    current = cv2.Rodrigues(np.array([0., .3, 0.]))[0]
    scanner = SimpleNamespace(
        checkpoint={},
        _check=lambda: None,
        last_frame={'image': np.zeros((20, 20), np.uint8), 'received_monotonic': time.monotonic()},
    )
    navigator = VisualNavigator(scanner, SimpleNamespace(locate=lambda *_: {'status': 'localized', 'rotation_matrix': current.tolist()}))
    navigator.response = {'pan': np.array([1., 0.]), 'tilt': np.array([0., 1.])}
    navigator.response_rotations = {'pan': np.eye(3), 'tilt': current.copy()}
    navigator.pulse_limits = {'pan': .3, 'tilt': .2}
    navigator.direction_responses = {('pan', -1): (.3, np.array([-.1, 0.]))}
    navigator.stationary_durations = {('pan', -1): .12}
    navigator.direction_response_samples = {('pan', -1): 2, ('tilt', 1): 1}
    asyncio.run(navigator.locate())
    assert set(navigator.response) == {'tilt'}
    assert set(navigator.response_rotations) == {'tilt'}
    assert navigator.pulse_limits == {'tilt': .2}
    assert not navigator.direction_responses and not navigator.stationary_durations
    assert navigator.direction_response_samples == {('tilt', 1): 1}
    assert scanner.checkpoint['navigation_response_invalidations'] == [{
        'commands': 0, 'axis': 'pan', 'reason': 'view_rotation_exceeded',
        'angle_degrees': pytest.approx(np.degrees(.3)),
    }]


@pytest.mark.parametrize('backlash', [False, True])
def test_reference_return_uses_observed_axis_and_refuses_noise_as_motor_gain(monkeypatch, backlash):
    from toposync_ext_cameras import panorama_navigation as navigation
    state = np.array([-10., 0.])
    commands = []

    def match(reference, image):
        return {'verified': True, 'overlap': 1., 'displacement': float(np.linalg.norm(state)),
                'shift_x': float(state[0]), 'shift_y': float(state[1])}

    async def pulse(axis, sign, amount, **options):
        commands.append((axis, sign * amount))
        # Fixed response on one axis; reversal can be swallowed by backlash.
        if not (backlash and sign < 0):
            speed = options.get("speed", 0.1)
            state[0 if axis == 'pan' else 1] += 200 * sign * amount * speed / 0.1
        return {'frame': {'image': np.zeros((1, 1), np.uint8)}}

    monkeypatch.setattr(navigation, '_match', match)
    scanner = SimpleNamespace(checkpoint={}, capabilities={'continuous_supported': True,
        'velocity_supported': True, 'axes': {'pan': True, 'tilt': True}}, _pulse=pulse)
    asyncio.run(navigation.correct_reference(scanner, np.zeros((1, 1)), {'frame': {'image': np.zeros((1, 1))}}))
    assert [axis for axis, _ in commands] == ['pan'] * 2
    assert commands[1][1] == -0.08, 'Reversal is measured before a larger correction'
    if backlash:
        assert scanner.checkpoint['return_corrections'][-1]['reason'] == 'visual_response_unavailable'
    else:
        assert scanner.checkpoint['return_corrections'][-1]['reason'] == 'visual_error_increased'
    assert np.linalg.norm(state) > 3


def test_reference_return_reverses_a_worsening_probe_before_trying_another_axis(
    monkeypatch,
):
    """Regression for Garagem capture 10: pan+ must not be followed by tilt+."""
    from toposync_ext_cameras import panorama_navigation as navigation

    state = np.array([-26.98, 2.95])
    initial_error = float(np.linalg.norm(state))
    gains = {
        "pan": np.array([-59.7, -18.3]),
        "tilt": np.array([14.5, 302.3]),
    }
    commands = []

    def match(reference, image):
        return {
            "verified": True,
            "overlap": 0.96,
            "displacement": float(np.linalg.norm(state)),
            "shift_x": float(state[0]),
            "shift_y": float(state[1]),
        }

    async def pulse(axis, sign, amount, **options):
        speed = options.get("speed", 0.1)
        effective = sign * amount * speed / 0.1
        commands.append((axis, effective, options["expected_frame"]))
        state[:] += gains[axis] * effective
        return {
            "frame": {
                "image": np.zeros((1, 1), np.uint8),
                "capture_evidence": {"sequence": len(commands)},
            }
        }

    monkeypatch.setattr(navigation, "_match", match)
    initial_frame = {
        "image": np.zeros((1, 1), np.uint8),
        "capture_evidence": {"sequence": 0},
    }
    scanner = SimpleNamespace(
        checkpoint={"return_epoch": "final"},
        capabilities={
            "continuous_supported": True,
            "velocity_supported": True,
            "axes": {"pan": True, "tilt": True},
        },
        _pulse=pulse,
    )

    asyncio.run(
        navigation.correct_reference(
            scanner,
            np.zeros((1, 1), np.uint8),
            {"frame": initial_frame},
        )
    )

    assert [axis for axis, *_ in commands] == ["pan"] * 4
    assert commands[0][1] == pytest.approx(0.08)
    assert commands[1][1] == pytest.approx(-0.08)
    assert commands[0][2] is initial_frame
    assert np.linalg.norm(state) < initial_error
    assert [entry["kind"] for entry in scanner.checkpoint["return_corrections"]] == [
        "probe",
        "direction_probe",
        "correction",
        "correction",
    ]
    assert scanner.checkpoint["return_correction_state"] == "budget_exhausted"


def test_reference_return_uses_same_epoch_outbound_shift_to_choose_its_first_probe(monkeypatch):
    """A verified outward move can choose a safer first return direction.

    The seed remains a one-pulse visual probe: it has not earned a reusable
    mechanical response model until the post-pulse image qualifies it.
    """
    from toposync_ext_cameras import panorama_navigation as navigation

    state = np.array([-26.0, -1.7])
    commands = []

    def match(_reference, _image):
        return {
            "verified": True,
            "overlap": 0.97,
            "displacement": float(np.linalg.norm(state)),
            "shift_x": float(state[0]),
            "shift_y": float(state[1]),
        }

    async def pulse(axis, sign, amount, **_options):
        commands.append((axis, sign, amount))
        assert axis == "pan"
        # The recorded outbound pan+ moved the image left.  The opposing
        # physical direction therefore reduces the current visual residual.
        state[:] += np.array([-300.0, -20.0]) * sign * amount
        return {
            "frame": {
                "image": np.zeros((1, 1), np.uint8),
                "capture_evidence": {"sequence": len(commands)},
            }
        }

    monkeypatch.setattr(navigation, "_match", match)
    scanner = SimpleNamespace(
        checkpoint={
            "return_epoch": "control:1:1:pan:1",
            "return_outbound_seed": {
                "return_epoch": "control:1:1:pan:1",
                "axis": "pan",
                "direction": 1,
                "duration_seconds": 0.35,
                "overlap": 0.97,
                "displacement": 26.7,
                "observed_shift": [-22.56, -1.70],
            },
        },
        capabilities={
            "continuous_supported": True,
            "velocity_supported": True,
            "axes": {"pan": True, "tilt": True},
        },
        _pulse=pulse,
    )

    asyncio.run(
        navigation.correct_reference(
            scanner,
            np.zeros((1, 1), np.uint8),
            {"frame": {"image": np.zeros((1, 1), np.uint8)}},
        )
    )

    assert commands == [("pan", -1, 0.08)]
    correction = scanner.checkpoint["return_corrections"][-1]
    assert correction["kind"] == "outbound_inverse_probe"
    assert correction["outbound_seed"] == {
        "axis": "pan",
        "outbound_direction": 1,
        "duration_seconds": 0.35,
        "observed_shift": [-22.56, -1.7],
    }
    assert correction["response_qualified"] is True
    assert np.linalg.norm(state) <= 3


def test_reference_return_does_not_expand_pulse_after_one_direction_probe(monkeypatch):
    from toposync_ext_cameras import panorama_navigation as navigation

    state = np.array([-26.0, 0.0])
    commands = []

    monkeypatch.setattr(
        navigation,
        "_match",
        lambda *_: {
            "verified": True,
            "overlap": 0.97,
            "displacement": float(np.linalg.norm(state)),
            "shift_x": float(state[0]),
            "shift_y": float(state[1]),
        },
    )

    async def pulse(axis, sign, amount, **_options):
        commands.append((axis, sign, amount))
        state[0] += -45.0 * sign * amount
        return {"frame": {"image": np.zeros((1, 1), np.uint8)}}

    scanner = SimpleNamespace(
        checkpoint={
            "return_epoch": "control:1:1:pan:1",
            "return_outbound_seed": {
                "return_epoch": "control:1:1:pan:1",
                "axis": "pan",
                "direction": 1,
                "duration_seconds": 0.35,
                "overlap": 0.97,
                "displacement": 26.0,
                "observed_shift": [-22.9, 0.0],
            },
        },
        capabilities={"velocity_supported": True, "axes": {"pan": True}},
        _pulse=pulse,
    )
    asyncio.run(
        navigation.correct_reference(
            scanner,
            np.zeros((1, 1), np.uint8),
            {"frame": {"image": np.zeros((1, 1), np.uint8)}},
        )
    )

    assert commands[:2] == [("pan", -1, 0.08)] * 2
    assert commands[2:] == [("pan", -1, 0.15)] * 2
    corrections = scanner.checkpoint["return_corrections"]
    assert corrections[0]["kind"] == "outbound_inverse_probe"
    assert corrections[0]["qualified_response_samples"] == 0
    assert corrections[1]["kind"] == "correction"
    assert corrections[1]["qualified_response_samples"] == 1
    assert scanner.checkpoint["return_correction_state"] == "budget_exhausted"


def test_reference_return_ignores_stale_outbound_shift_seed(monkeypatch):
    from toposync_ext_cameras import panorama_navigation as navigation

    state = np.array([-10.0, 0.0])
    commands = []
    monkeypatch.setattr(
        navigation,
        "_match",
        lambda *_: {
            "verified": True,
            "overlap": 1.0,
            "displacement": float(np.linalg.norm(state)),
            "shift_x": float(state[0]),
            "shift_y": float(state[1]),
        },
    )

    async def pulse(axis, sign, amount, **_options):
        commands.append((axis, sign, amount))
        state[0] = 2.0
        return {"frame": {"image": np.zeros((1, 1), np.uint8)}}

    scanner = SimpleNamespace(
        checkpoint={
            "return_epoch": "current",
            "return_outbound_seed": {
                "return_epoch": "stale",
                "axis": "pan",
                "direction": 1,
                "duration_seconds": 0.35,
                "overlap": 0.97,
                "displacement": 10.0,
                "observed_shift": [-8.0, 0.0],
            },
        },
        capabilities={"velocity_supported": True, "axes": {"pan": True}},
        _pulse=pulse,
    )
    asyncio.run(
        navigation.correct_reference(
            scanner,
            np.zeros((1, 1), np.uint8),
            {"frame": {"image": np.zeros((1, 1), np.uint8)}},
        )
    )
    assert commands == [("pan", 1, 0.08)]
    assert scanner.checkpoint["return_corrections"][-1]["kind"] == "probe"


def test_reference_return_reuses_persisted_jacobian_only_from_the_same_view(
    monkeypatch,
):
    from toposync_ext_cameras import panorama_navigation as navigation

    state = np.array([-31.0, 1.0])
    commands = []
    persisted_probe = {
        "kind": "probe",
        "axis": "pan",
        "amount": 0.08,
        "state": "observed",
        "response_qualified": True,
        "response_vector": [-60.0, -10.0],
        "response_direction": 1,
        "response_velocity": 0.1,
        "after_shift": state.tolist(),
        "after_pixels": float(np.linalg.norm(state)),
        "return_epoch": "final",
        "modality": "visual_continuous",
        "correction_command_index": 1,
    }
    checkpoint = {
        "return_epoch": "final",
        "return_correction_state": "active",
        "return_corrections": [copy.deepcopy(persisted_probe)],
        "return_correction_commands": [copy.deepcopy(persisted_probe)],
    }

    def match(reference, image):
        return {
            "verified": True,
            "overlap": 0.97,
            "displacement": float(np.linalg.norm(state)),
            "shift_x": float(state[0]),
            "shift_y": float(state[1]),
        }

    async def pulse(axis, sign, amount, **options):
        commands.append((axis, sign * amount, options["expected_frame"]))
        state[:] += np.array([-60.0, -10.0]) * sign * amount
        return {
            "frame": {
                "image": np.zeros((1, 1), np.uint8),
                "capture_evidence": {"sequence": len(commands) + 1},
            }
        }

    monkeypatch.setattr(navigation, "_match", match)
    resumed_frame = {
        "image": np.zeros((1, 1), np.uint8),
        "capture_evidence": {"sequence": 2},
    }
    scanner = SimpleNamespace(
        checkpoint=checkpoint,
        capabilities={"velocity_supported": True, "axes": {"pan": True, "tilt": True}},
        _pulse=pulse,
    )

    asyncio.run(
        navigation.correct_reference(
            scanner,
            np.zeros((1, 1), np.uint8),
            {"frame": resumed_frame},
        )
    )

    assert commands
    assert commands[0][0] == "pan"
    assert commands[0][1] == pytest.approx(-0.08)
    assert commands[0][2] is resumed_frame
    assert scanner.checkpoint["return_correction_resume"] == {
        "state": "verified",
        "axes": ["pan"],
        "return_epoch": "final",
    }
    assert len(scanner.checkpoint["return_correction_commands"]) <= 4


@pytest.mark.parametrize(
    "checkpoint_mutation, expected_reason",
    [
        ("planned", "return_correction_outcome_uncertain"),
        ("changed_view", "return_response_view_changed"),
        ("ledger_mismatch", "return_correction_ledger_mismatch"),
    ],
)
def test_reference_return_restart_fails_closed_without_replaying_or_resetting_budget(
    monkeypatch, checkpoint_mutation, expected_reason
):
    from toposync_ext_cameras import panorama_navigation as navigation

    state = np.array([12.0, 0.0])
    entry = {
        "kind": "probe",
        "axis": "pan",
        "amount": 0.08,
        "state": "observed",
        "response_qualified": True,
        "response_vector": [-50.0, 0.0],
        "response_direction": 1,
        "response_velocity": 0.1,
        "after_shift": state.tolist(),
        "after_pixels": 12.0,
        "return_epoch": "final",
        "modality": "visual_continuous",
        "correction_command_index": 1,
    }
    trace_entry = copy.deepcopy(entry)
    command_entry = copy.deepcopy(entry)
    if checkpoint_mutation == "planned":
        trace_entry.update(state="planned", response_qualified=False)
        command_entry.update(state="planned", response_qualified=False)
    elif checkpoint_mutation == "changed_view":
        state[0] = 16.0
    else:
        command_entry["axis"] = "tilt"
    checkpoint = {
        "return_epoch": "final",
        "return_correction_state": "active",
        "return_corrections": [trace_entry],
        "return_correction_commands": [command_entry],
    }

    monkeypatch.setattr(
        navigation,
        "_match",
        lambda *_: {
            "verified": True,
            "overlap": 1.0,
            "displacement": float(np.linalg.norm(state)),
            "shift_x": float(state[0]),
            "shift_y": float(state[1]),
        },
    )
    commands = []

    async def pulse(*args, **kwargs):
        commands.append((args, kwargs))
        raise AssertionError("An uncertain return command must not be replayed")

    scanner = SimpleNamespace(
        checkpoint=checkpoint,
        capabilities={"velocity_supported": True, "axes": {"pan": True}},
        _pulse=pulse,
    )
    asyncio.run(
        navigation.correct_reference(
            scanner,
            np.zeros((1, 1), np.uint8),
            {"frame": {"image": np.zeros((1, 1), np.uint8)}},
        )
    )

    assert commands == []
    assert len(scanner.checkpoint["return_correction_commands"]) == 1
    assert scanner.checkpoint["return_correction_state"] == "resume_unavailable"
    assert scanner.checkpoint["return_correction_resume"]["reason"] == expected_reason


def test_reference_return_rejects_low_overlap_before_learning_response(monkeypatch):
    from toposync_ext_cameras import panorama_navigation as navigation

    matches = iter(
        [
            {"verified": True, "overlap": 1.0, "displacement": 10.0,
             "shift_x": 10.0, "shift_y": 0.0},
            {"verified": True, "overlap": 0.84, "displacement": 5.0,
             "shift_x": 5.0, "shift_y": 0.0},
        ]
    )
    monkeypatch.setattr(navigation, "_match", lambda *_: next(matches))
    commands = []

    async def pulse(*args, **kwargs):
        commands.append((args, kwargs))
        return {"frame": {"image": np.zeros((1, 1), np.uint8)}}

    scanner = SimpleNamespace(
        checkpoint={},
        capabilities={"continuous_supported": True, "velocity_supported": True,
                      "axes": {"pan": True}},
        _pulse=pulse,
    )
    asyncio.run(
        navigation.correct_reference(
            scanner, np.zeros((1, 1)), {"frame": {"image": np.zeros((1, 1))}}
        )
    )
    assert len(commands) == 1
    assert scanner.checkpoint["return_corrections"][-1]["reason"] == "insufficient_overlap"
    assert scanner.checkpoint["return_corrections"][-1]["response_qualified"] is False


def test_reference_return_stops_when_an_unmodeled_probe_increases_error(monkeypatch):
    from toposync_ext_cameras import panorama_navigation as navigation

    matches = iter(
        [
            {"verified": True, "overlap": 1.0, "displacement": 4.0,
             "shift_x": 4.0, "shift_y": 0.0},
            {"verified": True, "overlap": 1.0, "displacement": 6.0,
             "shift_x": 6.0, "shift_y": 0.0},
        ]
    )
    monkeypatch.setattr(navigation, "_match", lambda *_: next(matches))
    commands = []

    async def pulse(*args, **kwargs):
        commands.append((args, kwargs))
        return {"frame": {"image": np.zeros((1, 1), np.uint8)}}

    scanner = SimpleNamespace(
        checkpoint={},
        capabilities={"continuous_supported": True, "velocity_supported": True,
                      "axes": {"pan": True}},
        _pulse=pulse,
    )
    asyncio.run(
        navigation.correct_reference(
            scanner, np.zeros((1, 1)), {"frame": {"image": np.zeros((1, 1))}}
        )
    )
    assert len(commands) == 1
    assert scanner.checkpoint["return_corrections"][-1]["reason"] == "visual_error_increased"
    assert scanner.checkpoint["return_corrections"][-1]["response_qualified"] is False


def test_reference_return_persists_intent_before_a_cancellable_microcommand(monkeypatch):
    from toposync_ext_cameras import panorama_navigation as navigation

    monkeypatch.setattr(
        navigation,
        "_match",
        lambda *_: {"verified": True, "overlap": 1.0, "displacement": 10.0,
                    "shift_x": 10.0, "shift_y": 0.0},
    )
    snapshots = []

    async def persist():
        snapshots.append(copy.deepcopy(scanner.checkpoint))

    async def pulse(*args, **kwargs):
        raise asyncio.CancelledError

    scanner = SimpleNamespace(
        checkpoint={},
        capabilities={"continuous_supported": True, "velocity_supported": True,
                      "axes": {"pan": True}},
        _pulse=pulse,
        _persist=persist,
    )
    with pytest.raises(asyncio.CancelledError):
        asyncio.run(
            navigation.correct_reference(
                scanner, np.zeros((1, 1)), {"frame": {"image": np.zeros((1, 1))}}
            )
        )
    planned = snapshots[-1]["return_corrections"][-1]
    assert planned["state"] == "planned"
    assert planned["pulse_seconds"] == 0.08
    assert planned["velocity"] == 0.1
    assert planned["amount"] == 0.08
    assert snapshots[-1]["return_correction_state"] == "active"


def test_reference_return_resumes_only_the_remaining_interrupted_budget(monkeypatch):
    from toposync_ext_cameras import panorama_navigation as navigation

    state = np.array([10.0, 0.0])
    monkeypatch.setattr(
        navigation,
        "_match",
        lambda *_: {"verified": True, "overlap": 1.0,
                    "displacement": float(np.linalg.norm(state)),
                    "shift_x": float(state[0]), "shift_y": float(state[1])},
    )
    commands = []

    async def pulse(*args, **kwargs):
        commands.append((args, kwargs))
        state[0] = 2.0
        return {"frame": {"image": np.zeros((1, 1), np.uint8)}}

    scanner = SimpleNamespace(
        checkpoint={
            "return_correction_state": "active",
            "return_corrections": [{"state": "observed"} for _ in range(3)],
        },
        capabilities={"continuous_supported": True, "velocity_supported": True,
                      "axes": {"pan": True}},
        _pulse=pulse,
    )
    asyncio.run(
        navigation.correct_reference(
            scanner, np.zeros((1, 1)), {"frame": {"image": np.zeros((1, 1))}}
        )
    )
    assert len(commands) == 1
    assert len(scanner.checkpoint["return_corrections"]) == 4


def test_reference_return_rejection_blocks_retries_without_resetting_job_budget(monkeypatch):
    from toposync_ext_cameras import panorama_navigation as navigation

    monkeypatch.setattr(
        navigation,
        "_match",
        lambda *_: {
            "verified": True,
            "overlap": 1.0,
            "displacement": 10.0,
            "shift_x": 10.0,
            "shift_y": 0.0,
        },
    )
    commands = []

    async def pulse(*args, **kwargs):
        commands.append((args, kwargs))
        return {"frame": {"image": np.zeros((1, 1), np.uint8)}}

    scanner = SimpleNamespace(
        checkpoint={},
        capabilities={
            "continuous_supported": True,
            "velocity_supported": True,
            "axes": {"pan": True},
        },
        _pulse=pulse,
    )
    result = {"frame": {"image": np.zeros((1, 1), np.uint8)}}
    for _ in range(6):
        result = asyncio.run(navigation.correct_reference(scanner, np.zeros((1, 1)), result))

    assert len(commands) == 1
    assert len(scanner.checkpoint["return_corrections"]) == 1
    assert len(scanner.checkpoint["return_correction_commands"]) == 1
    assert scanner.checkpoint["return_correction_state"] == "resume_unavailable"
    assert scanner.checkpoint["return_correction_resume"]["reason"] == (
        "return_correction_previously_rejected"
    )
    assert "return_correction_history" not in scanner.checkpoint


@pytest.mark.parametrize("field", ["overlap", "displacement", "shift_x", "shift_y"])
def test_reference_return_rejects_non_finite_matches_without_moving(monkeypatch, field):
    from toposync_ext_cameras import panorama_navigation as navigation

    measurement = {
        "verified": True,
        "overlap": 1.0,
        "displacement": 10.0,
        "shift_x": 10.0,
        "shift_y": 0.0,
    }
    measurement[field] = float("nan")
    monkeypatch.setattr(navigation, "_match", lambda *_: measurement)
    commands = []

    async def pulse(*args, **kwargs):
        commands.append((args, kwargs))
        return {"frame": {"image": np.zeros((1, 1), np.uint8)}}

    scanner = SimpleNamespace(
        checkpoint={},
        capabilities={"velocity_supported": True, "axes": {"pan": True}},
        _pulse=pulse,
    )
    asyncio.run(
        navigation.correct_reference(
            scanner, np.zeros((1, 1)), {"frame": {"image": np.zeros((1, 1))}}
        )
    )

    assert commands == []
    assert scanner.checkpoint["return_correction_state"] == "rejected"


def test_reference_return_with_a_spent_persisted_budget_never_moves(monkeypatch):
    from toposync_ext_cameras import panorama_navigation as navigation

    monkeypatch.setattr(
        navigation,
        "_match",
        lambda *_: {
            "verified": True,
            "overlap": 1.0,
            "displacement": 10.0,
            "shift_x": 10.0,
            "shift_y": 0.0,
        },
    )
    commands = []

    async def pulse(*args, **kwargs):
        commands.append((args, kwargs))
        return {"frame": {"image": np.zeros((1, 1), np.uint8)}}

    scanner = SimpleNamespace(
        checkpoint={
            "return_correction_state": "active",
            "return_corrections": [
                {"state": "planned"} for _ in range(navigation.MAXIMUM_FINE_CORRECTIONS)
            ],
        },
        capabilities={"velocity_supported": True, "axes": {"pan": True}},
        _pulse=pulse,
    )
    asyncio.run(
        navigation.correct_reference(
            scanner, np.zeros((1, 1)), {"frame": {"image": np.zeros((1, 1))}}
        )
    )

    assert commands == []
    assert len(scanner.checkpoint["return_corrections"]) == navigation.MAXIMUM_FINE_CORRECTIONS


def test_reference_return_shares_budget_with_persisted_absolute_commands(monkeypatch):
    from toposync_ext_cameras import panorama_navigation as navigation

    state = np.array([20.0, 0.0])
    monkeypatch.setattr(
        navigation,
        "_match",
        lambda *_: {
            "verified": True,
            "overlap": 1.0,
            "displacement": float(np.linalg.norm(state)),
            "shift_x": float(state[0]),
            "shift_y": float(state[1]),
        },
    )
    calls = []

    async def pulse(*args, **kwargs):
        calls.append((args, kwargs))
        state[0] -= 4.0
        return {"frame": {"image": np.zeros((1, 1), np.uint8)}}

    checkpoint = {
        "absolute_return_corrections": [
            {"kind": "probe", "state": "observed"},
            {"kind": "correction", "state": "planned"},
        ]
    }
    scanner = SimpleNamespace(
        checkpoint=checkpoint,
        capabilities={"velocity_supported": True, "axes": {"pan": True}},
        _pulse=pulse,
    )
    result = {"frame": {"image": np.zeros((1, 1), np.uint8)}}

    asyncio.run(navigation.correct_reference(scanner, np.zeros((1, 1)), result))
    asyncio.run(navigation.correct_reference(scanner, np.zeros((1, 1)), result))

    assert len(calls) == 2
    assert len(checkpoint["return_correction_commands"]) == 4
    assert [item["modality"] for item in checkpoint["return_correction_commands"]] == [
        "absolute",
        "absolute",
        "visual_continuous",
        "visual_continuous",
    ]
    assert checkpoint["return_correction_state"] == "budget_exhausted"


def test_relative_only_reference_return_records_relative_modality(monkeypatch):
    from toposync_ext_cameras import panorama_navigation as navigation

    state = np.array([10.0, 0.0])
    monkeypatch.setattr(
        navigation,
        "_match",
        lambda *_: {
            "verified": True,
            "overlap": 1.0,
            "displacement": float(np.linalg.norm(state)),
            "shift_x": float(state[0]),
            "shift_y": float(state[1]),
        },
    )

    async def pulse(*_args, **_options):
        state[0] = 2.0
        return {"frame": {"image": np.zeros((1, 1), np.uint8)}}

    scanner = SimpleNamespace(
        checkpoint={},
        capabilities={
            "relative_supported": True,
            "velocity_supported": False,
            "axes": {"pan": True},
        },
        _pulse=pulse,
    )
    asyncio.run(
        navigation.correct_reference(
            scanner,
            np.zeros((1, 1)),
            {"frame": {"image": np.zeros((1, 1), np.uint8)}},
        )
    )

    assert scanner.checkpoint["return_correction_commands"][0]["modality"] == "visual_relative"


def test_reference_return_binds_each_pulse_to_the_measured_frame(monkeypatch):
    from toposync_ext_cameras import panorama_navigation as navigation

    state = np.array([10.0, 0.0])
    monkeypatch.setattr(
        navigation,
        "_match",
        lambda *_: {
            "verified": True,
            "overlap": 1.0,
            "displacement": float(np.linalg.norm(state)),
            "shift_x": float(state[0]),
            "shift_y": float(state[1]),
        },
    )
    initial_frame = {"image": np.zeros((1, 1), np.uint8)}
    expected_frames = []

    async def pulse(*args, **kwargs):
        expected_frames.append(kwargs["expected_frame"])
        state[0] = 2.0
        return {"frame": {"image": np.zeros((1, 1), np.uint8)}}

    scanner = SimpleNamespace(
        checkpoint={},
        capabilities={"velocity_supported": True, "axes": {"pan": True}},
        _pulse=pulse,
    )
    asyncio.run(
        navigation.correct_reference(
            scanner, np.zeros((1, 1)), {"frame": initial_frame}
        )
    )

    assert len(expected_frames) == 1
    assert expected_frames[0] is initial_frame


def test_reference_return_stops_after_gain_changes_with_an_unused_axis(monkeypatch):
    from toposync_ext_cameras import panorama_navigation as navigation
    state = np.array([15., 0.])
    commands = []

    def match(reference, image):
        return {'verified': True, 'overlap': 1., 'displacement': float(np.linalg.norm(state)),
                'shift_x': float(state[0]), 'shift_y': float(state[1])}

    async def pulse(axis, sign, amount, **options):
        commands.append((axis, sign * amount))
        speed = options.get("speed", 0.1)
        if len(commands) == 3:
            state[1] += 2.5
        else:
            gain = -100 if len(commands) == 1 else -50
            state[0] += gain * sign * amount * speed / 0.1
        return {'frame': {'image': np.zeros((1, 1))}}

    monkeypatch.setattr(navigation, '_match', match)
    scanner = SimpleNamespace(checkpoint={}, capabilities={'continuous_supported': True,
        'velocity_supported': True,
        'axes': {'pan': True, 'tilt': True}}, _pulse=pulse)
    asyncio.run(navigation.correct_reference(scanner, np.zeros((1, 1)), {'frame': {'image': np.zeros((1, 1))}}))
    assert len(commands) == 3, 'An unknown tilt must not permit another pulse after pan diverges'
    assert [axis for axis, _ in commands] == ['pan'] * 3
    assert scanner.checkpoint['return_corrections'][-1]['reason'] == 'visual_error_increased'
    assert scanner.checkpoint['return_corrections'][-1]['expected_shift_delta'] is not None


def test_reference_return_records_failed_pulse_without_retry(monkeypatch):
    from toposync_ext_cameras import panorama_navigation as navigation

    monkeypatch.setattr(navigation, '_match', lambda *_: {'verified': True, 'overlap': 1.,
        'displacement': 10., 'shift_x': 10., 'shift_y': 0.})
    calls = []

    async def pulse(*args, **kwargs):
        calls.append(args)
        raise navigation.PanoramaCaptureError('motion_not_observed')

    scanner = SimpleNamespace(checkpoint={}, capabilities={'continuous_supported': True,
        'velocity_supported': True, 'axes': {'pan': True}}, _pulse=pulse)
    with pytest.raises(navigation.PanoramaCaptureError, match='motion_not_observed'):
        asyncio.run(navigation.correct_reference(scanner, np.zeros((1, 1)), {'frame': {'image': np.zeros((1, 1))}}))
    assert len(calls) == 1
    assert scanner.checkpoint['return_corrections'][-1]['reason'] == 'motion_not_observed'


@pytest.mark.parametrize('failures,reason,expected_calls', [(1, 'panorama_visual_localization_failed', 2), (4, 'panorama_visual_localization_failed', 3), (4, 'panorama_visual_localization_ambiguous', 1)])
@pytest.mark.parametrize('failure_seconds', [0., 3.])
def test_localization_recovery_observes_new_frames_without_motor_or_threshold_changes(monkeypatch, failures, reason, expected_calls, failure_seconds):
    from toposync_ext_cameras import panorama_navigation as navigation
    clock = [10.]
    monkeypatch.setattr(navigation.time, 'monotonic', lambda: clock[0])
    calls = []
    scanner = SimpleNamespace(_check=lambda: None, last_frame=None, checkpoint={})

    async def frame():
        scanner.last_frame = {'image': np.zeros((20, 20), np.uint8), 'received_monotonic': clock[0],
                              'capture_evidence': {'sequence': len(calls) + 1}}
        return scanner.last_frame

    def locate(image, evidence):
        calls.append(evidence['sequence'])
        if len(calls) <= failures:
            clock[0] += failure_seconds
        return {'status': 'unlocalized', 'reason': reason} if len(calls) <= failures else {'status': 'localized', 'rotation_matrix': np.eye(3).tolist()}

    scanner._reference_window = frame
    navigator = VisualNavigator(scanner, SimpleNamespace(locate=locate))

    async def run():
        await frame()
        if failures == 1:
            assert (await navigator.locate())['status'] == 'localized'
        else:
            with pytest.raises(PanoramaCaptureError, match=reason):
                await navigator.locate()

    asyncio.run(run())
    assert calls == list(range(1, expected_calls + 1))
    assert navigator.commands == 0


@pytest.mark.parametrize('verification', ['fresh', 'expired', 'ambiguous', 'unlocalized'])
@pytest.mark.parametrize('physical_state', ['stopped', 'unknown'])
def test_last_slow_recognition_gets_one_fresh_verification_without_using_old_pose(monkeypatch, verification, physical_state):
    from toposync_ext_cameras import panorama_navigation as navigation

    clock, calls = [10.0], []
    monkeypatch.setattr(navigation.time, 'monotonic', lambda: clock[0])
    scanner = SimpleNamespace(_check=lambda: None, last_frame=None, checkpoint={}, physical_state=physical_state)

    async def frame():
        return {'image': np.zeros((20, 20), np.uint8), 'received_monotonic': clock[0],
                'capture_evidence': {'sequence': len(calls) + 1}}

    def locate(image, evidence):
        calls.append(evidence['sequence'])
        if len(calls) <= 2 or (len(calls) == 4 and verification == 'unlocalized'):
            return {'status': 'unlocalized', 'reason': 'panorama_visual_localization_failed'}
        if len(calls) == 4 and verification == 'ambiguous':
            return {'status': 'ambiguous', 'reason': 'panorama_visual_localization_ambiguous'}
        if len(calls) == 3 or verification == 'expired':
            clock[0] += 2.0
        return {'status': 'localized', 'rotation_matrix': np.eye(3).tolist(),
                'verified_sequence': evidence['sequence']}

    scanner._reference_window = AsyncMock(side_effect=frame)
    scanner.refresh_stopped_frame = AsyncMock(side_effect=frame)
    navigator = VisualNavigator(scanner, SimpleNamespace(locate=locate))

    async def run():
        scanner.last_frame = await frame()
        if verification == 'fresh':
            result = await navigator.locate()
            assert result['verified_sequence'] == 4
            assert scanner.last_frame['received_monotonic'] == clock[0]
        else:
            reason = {'expired': 'panorama_frame_not_recent', 'ambiguous': 'panorama_visual_localization_ambiguous',
                      'unlocalized': 'panorama_visual_localization_failed'}[verification]
            with pytest.raises(PanoramaCaptureError, match=reason):
                await navigator.locate()

    asyncio.run(run())
    assert calls == [1, 2, 3, 4]
    assert navigator.commands == 0
    assert scanner.refresh_stopped_frame.await_count == (1 if physical_state == 'stopped' else 0)
    assert scanner._reference_window.await_count == (2 if physical_state == 'stopped' else 3)


def test_expired_localization_does_not_hide_endpoint_refresh_failure():
    from toposync_ext_cameras.panorama_navigation import _ExpiredQualifiedFrame

    scanner = SimpleNamespace(
        checkpoint={}, physical_state='stopped',
        refresh_stopped_frame=AsyncMock(side_effect=PanoramaCaptureError('stop_unconfirmed')),
        _reference_window=AsyncMock(),
    )
    navigator = VisualNavigator(scanner, None)
    navigator._locate_current = AsyncMock(side_effect=_ExpiredQualifiedFrame())
    with pytest.raises(PanoramaCaptureError, match='stop_unconfirmed'):
        asyncio.run(navigator.locate())
    scanner._reference_window.assert_not_awaited()
    navigator._locate_current.assert_awaited_once()
    assert navigator.commands == 0


@pytest.mark.parametrize("freshness", ["already_expired", "expires_during_lookup", "still_fresh"])
def test_cached_localization_cannot_refresh_an_expired_navigation_frame(tmp_path, monkeypatch, freshness):
    from toposync_ext_cameras import panorama_navigation as navigation

    image = np.zeros((540, 960), np.uint8)
    path = tmp_path / "reference.png"
    assert cv2.imwrite(str(path), image)
    localizer = PanoramaLocalizer(
        {"lens": {"width": 960, "height": 540, "fx": 650, "fy": 650, "cx": 479.5, "cy": 269.5},
         "captures": [{"id": "one", "rotation_matrix": np.eye(3).tolist()}]},
        [{"id": "one", "path": str(path)}],
    )
    evidence = {"capture_instance": "first", "generation": 1, "sequence": 1}
    monkeypatch.setattr(localizer, "_locate", lambda *_: {
        "status": "localized", "rotation_matrix": np.eye(3).tolist(),
    })
    localizer.locate(image, evidence)

    def unexpected_recognition(*args, **kwargs):
        pytest.fail("The repeated image should use its cached decision")

    monkeypatch.setattr(localizer, "_locate", unexpected_recognition)
    clock = [10.0]
    monkeypatch.setattr(navigation.time, "monotonic", lambda: clock[0])
    frame = {"image": image, "capture_evidence": evidence, "received_monotonic": clock[0]}
    references = []

    async def reference_window():
        references.append(True)
        return frame  # A stalled source must never make old pixels current.

    scanner = SimpleNamespace(_check=lambda: None, last_frame=frame, _reference_window=reference_window, checkpoint={})
    navigator = VisualNavigator(scanner, localizer)
    cached_lookup = localizer.locate_diagnostic

    def lookup(*args):
        if freshness == "expires_during_lookup":
            clock[0] += 2
        return cached_lookup(*args)

    monkeypatch.setattr(localizer, "locate_diagnostic", lookup)
    if freshness == "already_expired":
        clock[0] += 2
    elif freshness == "still_fresh":
        clock[0] += .7
        assert asyncio.run(navigator.locate())["status"] == "localized"
        assert not references, "A fresh cached decision must not trigger another stationary window"
        assert frame["received_monotonic"] == 10.0
        assert navigator.commands == 0
        return
    with pytest.raises(PanoramaCaptureError, match="panorama_frame_not_recent"):
        asyncio.run(navigator.locate())
    assert references
    assert frame["received_monotonic"] == 10.0
    assert navigator.commands == 0


@pytest.mark.parametrize("case", ["fresh", "old_position", "missing_position", "expired_image"])
def test_localization_keeps_raw_pose_lineage_without_authorizing_calibration(monkeypatch, case):
    from toposync_ext_cameras import panorama_navigation as navigation

    clock = [10.0]
    monkeypatch.setattr(navigation.time, "monotonic", lambda: clock[0])
    evidence = {"capture_instance": "current", "generation": 2, "sequence": 7}
    pose = {"native_pan": 905.0, "native_tilt": None,
            "observed_monotonic": 2.0 if case == "old_position" else 9.9,
            "position_provenance": {"native": {"source": "device", "units": "device_native",
                                               "started_monotonic": 9.8, "observed_monotonic": 9.9}}}
    scanner = SimpleNamespace(_check=lambda: None, checkpoint={}, physical_state="stopped",
                              last_pose=None if case == "missing_position" else pose,
                              last_frame={"image": np.zeros((32, 32), np.uint8),
                                          "received_monotonic": 9.8, "capture_evidence": evidence},
                              camera=SimpleNamespace(position=AsyncMock()), _reference_window=AsyncMock())
    rotation = np.eye(3).tolist()

    def locate(*_args):
        if case == "expired_image":
            clock[0] = 12.0
        return {"status": "localized", "rotation_matrix": rotation}

    navigator = VisualNavigator(scanner, SimpleNamespace(locate=locate))
    if case == "expired_image":
        with pytest.raises(PanoramaCaptureError, match="panorama_frame_not_recent"):
            asyncio.run(navigator._locate_current())
    else:
        assert asyncio.run(navigator._locate_current())["status"] == "localized"
    record = scanner.checkpoint["navigation_observation_timings"][-1]
    observed = record["observation"]
    assert observed["calibrated_pair"] is False
    assert observed["rotation_matrix"] == rotation
    assert observed["capture_evidence"] == evidence
    assert observed["frame_received_monotonic"] == 9.8
    assert record["final_frame_age_seconds"] == pytest.approx(clock[0] - 9.8)
    assert observed["position"] == ({} if case == "missing_position" else pose)
    # Subsequent mutation must not rewrite historical provenance.
    evidence["sequence"] = 8
    rotation[0][0] = 0
    pose["position_provenance"]["native"]["observed_monotonic"] = 20
    assert observed["capture_evidence"]["sequence"] == 7
    assert observed["rotation_matrix"][0][0] == 1
    if case != "missing_position":
        assert observed["position"]["position_provenance"]["native"]["observed_monotonic"] == 9.9
    scanner.camera.position.assert_not_awaited()
    scanner._reference_window.assert_not_awaited()
    assert navigator.commands == 0
    for _ in range(120):
        navigator._record_timing("sample", clock[0])
    assert len(scanner.checkpoint["navigation_observation_timings"]) == 96


@pytest.mark.parametrize("failure", [None, "refresh", "repeated_expiry"])
def test_expired_target_measurement_renews_stopped_observation_without_moving(failure):
    import time
    from toposync_ext_cameras.panorama_navigation import _ExpiredQualifiedFrame

    frame = {"received_monotonic": time.monotonic(), "capture_evidence": {"sequence": 2}}
    scanner = SimpleNamespace(_check=lambda: None, checkpoint={}, physical_state="stopped",
                              last_frame=frame, _persist=AsyncMock(),
                              refresh_stopped_frame=AsyncMock(return_value=frame),
                              _reference_window=AsyncMock(side_effect=AssertionError("Unnecessary full window")))
    localizer = SimpleNamespace(lens={"width": 960, "height": 540, "fx": 650, "fy": 650,
                                     "cx": 479.5, "cy": 269.5},
                                references=[{"id": "reference", "rotation_matrix": np.eye(3).tolist()}],
                                model={"overlap_links": []},
                                target_reference=lambda _: {"id": "reference"})
    navigator = VisualNavigator(scanner, localizer)
    navigator.locate = AsyncMock(return_value={"status": "localized", "reference_id": "reference",
                                              "rotation_matrix": np.eye(3).tolist()})
    navigator._pulse = AsyncMock(side_effect=AssertionError("Expiry cannot move the camera"))
    measurement = {"center_error_pixels": 1}
    navigator._target_measurement = AsyncMock(side_effect=[_ExpiredQualifiedFrame(), measurement])
    if failure == "refresh":
        scanner.refresh_stopped_frame.side_effect = PanoramaCaptureError("stop_observation_unconfirmed")
    elif failure == "repeated_expiry":
        navigator._target_measurement.side_effect = [_ExpiredQualifiedFrame() for _ in range(3)]
    if failure:
        with pytest.raises(PanoramaCaptureError, match="stop_observation_unconfirmed" if failure == "refresh" else "panorama_frame_not_recent"):
            asyncio.run(navigator.aim([1, 0, 0]))
    else:
        result = asyncio.run(navigator.aim([1, 0, 0]))
        assert result["verified"] and result["measurement"] == measurement
    assert scanner.refresh_stopped_frame.await_count == (2 if failure == "repeated_expiry" else 1)
    scanner._reference_window.assert_not_awaited()
    navigator._pulse.assert_not_awaited()
    assert navigator.commands == 0


@pytest.mark.parametrize("arrival_limit", [3, 12])
def test_live_navigation_uses_existing_fine_pulses_before_acceleration_can_overshoot(arrival_limit):
    """Replay the measured weak-to-strong gain and swallowed reversal near arrival."""
    from toposync_ext_cameras.panorama_scan import DEFAULT_CONTINUOUS_PULSE_SPEED
    import time
    from types import SimpleNamespace

    lens = {"width": 960, "height": 540, "fx": 560, "fy": 560, "cx": 479.5, "cy": 269.5}
    reference = {"id": "reference", "rotation_matrix": np.eye(3).tolist()}
    scanner = SimpleNamespace(
        capabilities={"velocity_supported": True, "axes": {"pan": True, "tilt": True}},
        checkpoint={}, last_frame={"capture_evidence": {}, "received_monotonic": time.monotonic()},
    )
    localizer = SimpleNamespace(lens=lens, references=[reference], model={"overlap_links": []},
                                target_reference=lambda _: reference)

    class Navigator(VisualNavigator):
        def __init__(self):
            super().__init__(scanner, localizer, maximum_commands=16)
            self.error = np.array([.011 if arrival_limit == 12 else 0., .067])
            self.response = {"tilt": np.array([0., .03944])}
            self.pulses = []
            self.direction = -1

        async def locate(self):
            return {"rotation_matrix": np.eye(3).tolist(), "reference_id": "reference"}

        def _error(self, *_):
            return self.error.copy()

        async def _target_measurement(self, *_):
            error = np.tan(self.error) * 560
            return {"error_pixels": error.tolist(), "center_error_pixels": float(np.linalg.norm(error)), "analysis_width": 960}

        async def _pulse(self, axis, amount, *, speed=DEFAULT_CONTINUOUS_PULSE_SPEED):
            self.commands += 1
            self.trace.append({"axis": axis, "amount": amount})
            self.pulses.append((amount, speed))
            direction = np.sign(amount)
            if direction == self.direction:
                self.error[1] += .147 * amount * speed / DEFAULT_CONTINUOUS_PULSE_SPEED
            self.direction = direction

    navigator = Navigator()
    result = asyncio.run(navigator.aim([1, 0, 0], maximum_error_pixels=arrival_limit))
    assert result["verified"] is True
    assert result["measurement"]["center_error_pixels"] <= arrival_limit
    assert 1 <= navigator.commands <= 6
    assert all(.05 <= abs(amount) <= .15 for amount, _ in navigator.pulses)


@pytest.mark.parametrize("outcome", ["corrected", "repeated", "same_direction", "outside_envelope"])
@pytest.mark.parametrize("continuous", [False, True])
def test_live_return_allows_only_one_small_observed_target_crossing(outcome, continuous):
    lens = {"width": 960, "height": 540, "fx": 560, "fy": 560, "cx": 479.5, "cy": 269.5}
    reference = {"id": "reference", "rotation_matrix": np.eye(3).tolist()}
    scanner = SimpleNamespace(capabilities={"velocity_supported": continuous, "axes": {"pan": True}},
        checkpoint={}, last_frame={"capture_evidence": {}})
    localizer = SimpleNamespace(lens=lens, references=[reference], model={"overlap_links": []},
        target_reference=lambda _: reference)

    class Navigator(VisualNavigator):
        def __init__(self):
            super().__init__(scanner, localizer)
            self.error = np.array([.093, .0016])
            self.response = {"pan": np.array([-.15, 0.])}

        async def locate(self):
            return {"rotation_matrix": np.eye(3).tolist(), "reference_id": "reference"}

        def _error(self, *_):
            return self.error.copy()

        async def _target_measurement(self, *_):
            pixels = np.tan(self.error) * 560
            return {"error_pixels": pixels.tolist(), "center_error_pixels": float(np.linalg.norm(pixels)),
                "analysis_width": 960}

        async def _pulse(self, axis, amount, *, speed=.1):
            self.commands += 1
            self.trace.append({"axis": axis, "amount": amount, "speed": speed})
            second = {"same_direction": .012, "outside_envelope": -.05}.get(outcome, -.0083)
            self.error[0] = [.00673, second, .012 if outcome == "repeated" else .001][self.commands - 1]

    navigator = Navigator()
    operation = navigator.aim([1, 0, 0], maximum_error_pixels=3)
    if continuous:
        # No lower speed was announced; the next fine pulse is not authorized.
        with pytest.raises(PanoramaCaptureError, match="visual_control_resolution_unverified"):
            asyncio.run(operation)
        assert navigator.commands == 1
        assert not any(item.get("bounded_overshoot_recovery") for item in navigator.trace)
        return
    if outcome == "corrected":
        result = asyncio.run(operation)
        assert result["measurement"]["center_error_pixels"] <= 3
        assert navigator.commands == 3
    else:
        with pytest.raises(PanoramaCaptureError, match="visual_correction_diverged"):
            asyncio.run(operation)
        assert navigator.commands == (3 if outcome == "repeated" else 2)
    assert sum(bool(item.get("bounded_overshoot_recovery")) for item in navigator.trace) == (
        1 if outcome in {"corrected", "repeated"} else 0)


@pytest.mark.parametrize("small_effect", [False, True])
def test_unqualified_small_or_lower_velocity_effect_does_not_replace_measured_gain(small_effect):
    lens = {"width": 960, "height": 540, "fx": 560, "fy": 560, "cx": 479.5, "cy": 269.5}
    reference = {"id": "reference", "rotation_matrix": np.eye(3).tolist()}
    scanner = SimpleNamespace(capabilities={"velocity_supported": True, "axes": {"pan": True}},
        checkpoint={}, last_frame={"capture_evidence": {}})
    localizer = SimpleNamespace(lens=lens, references=[reference], model={"overlap_links": []},
        target_reference=lambda _: reference)

    class Navigator(VisualNavigator):
        def __init__(self):
            super().__init__(scanner, localizer)
            self.error = np.array([.008 if small_effect else .007, 0.])
            self.response = {"pan": np.array([-.1 if small_effect else -.2, 0.])}
            self.response_rotations = {"pan": np.eye(3)}
            self.amounts = []

        async def locate(self):
            return {"rotation_matrix": np.eye(3).tolist(), "reference_id": "reference"}

        def _error(self, *_):
            return self.error.copy()

        async def _target_measurement(self, *_):
            pixels = np.tan(self.error) * 560
            return {"error_pixels": pixels.tolist(), "center_error_pixels": float(np.linalg.norm(pixels)),
                "analysis_width": 960}

        async def _pulse(self, axis, amount, *, speed=.1):
            assert (speed == .1) if small_effect else (speed < .1)
            self.commands += 1
            self.amounts.append(abs(amount))
            self.trace.append({"axis": axis, "amount": amount, "speed": speed})
            self.error = np.array([.0071 if small_effect and self.commands == 1 else .001, 0.])

    navigator = Navigator()
    if not small_effect:
        with pytest.raises(PanoramaCaptureError, match="visual_control_resolution_unverified"):
            asyncio.run(navigator.aim([1, 0, 0], maximum_error_pixels=3))
        assert not navigator.amounts
        np.testing.assert_array_equal(navigator.response["pan"], [-.2, 0.])
        return
    result = asyncio.run(navigator.aim([1, 0, 0], maximum_error_pixels=3))
    assert result["verified"] and navigator.commands == (2 if small_effect else 1)
    if small_effect:
        assert navigator.trace[0]["response_qualified"] is False
        assert navigator.amounts[1] <= navigator.amounts[0]
    else:
        np.testing.assert_array_equal(navigator.response["pan"], [-.2, 0.])
        assert not navigator.direction_responses


@pytest.mark.parametrize("change", [None, "probe", "reversal", "target", "support", "gain", "axis", "nonfinite"])
def test_fine_correction_requires_two_consistent_qualified_coarse_movements(change):
    target = np.array([1., 0., 0.])
    trace = [{"state": "observed", "kind": "correction", "axis": "pan", "amount": amount,
              "speed": .1, "next_pulse_limit": 1.2, "target_ray": target.tolist(),
              "response": response}
             for amount, response in [(.6, [-.1776, -.0168]), (.9859, [-.1678, -.0088])]]
    if change == "probe":
        trace[0]["kind"] = "probe"
    elif change == "reversal":
        trace[0]["amount"] *= -1
    elif change == "target":
        trace[0]["target_ray"] = [0., 1., 0.]
    elif change == "support":
        trace[0]["next_pulse_limit"] = .6
    elif change == "gain":
        trace[0]["response"] = [-.04, 0.]
    elif change == "axis":
        trace[0]["axis"] = "tilt"
    elif change == "nonfinite":
        trace[0]["response"] = [float("nan"), 0.]
    assert _fine_correction_has_measured_response(
        "pan", .23, np.array([.0495, .0557]), target, trace,
    ) is (change is None)
    assert not _fine_correction_has_measured_response("pan", .7, np.array([.05, .06]), target, trace)
    assert not _fine_correction_has_measured_response("pan", .23, np.array([-.05, .06]), target, trace)
    assert not _fine_correction_has_measured_response("pan", .02, np.array([.05, .06]), target, trace)


def test_live_navigation_does_not_split_consistent_measured_correction():
    import time
    from toposync_ext_cameras.panorama_scan import DEFAULT_CONTINUOUS_PULSE_SPEED

    lens = {"width": 960, "height": 540, "fx": 560, "fy": 560, "cx": 479.5, "cy": 269.5}
    reference = {"id": "reference", "rotation_matrix": np.eye(3).tolist()}
    scanner = SimpleNamespace(
        capabilities={"velocity_supported": True, "axes": {"pan": True, "tilt": True}},
        checkpoint={}, last_frame={"capture_evidence": {}, "received_monotonic": time.monotonic()},
    )
    localizer = SimpleNamespace(lens=lens, references=[reference], model={"overlap_links": []},
                                target_reference=lambda _: reference)

    class Navigator(VisualNavigator):
        def __init__(self):
            super().__init__(scanner, localizer, maximum_commands=16)
            self.error = np.array([.05, .01])
            self.response = {"pan": np.array([-.17, 0.])}
            self.trace = [{"state": "observed", "kind": "correction", "axis": "pan", "amount": amount,
                           "speed": .1, "next_pulse_limit": 1.2, "target_ray": [1, 0, 0],
                           "response": [-.17, 0.]}
                          for amount in [.6, 1.2]]
            self.pulses = []

        async def locate(self):
            return {"rotation_matrix": np.eye(3).tolist(), "reference_id": "reference"}

        def _error(self, *_):
            return self.error.copy()

        async def _target_measurement(self, *_):
            error = np.tan(self.error) * 560
            return {"error_pixels": error.tolist(), "center_error_pixels": float(np.linalg.norm(error)), "analysis_width": 960}

        async def _pulse(self, axis, amount, *, speed=DEFAULT_CONTINUOUS_PULSE_SPEED):
            self.commands += 1
            self.trace.append({"axis": axis, "amount": amount})
            self.pulses.append((amount, speed))
            self.error[0] -= .17 * amount

    navigator = Navigator()
    result = asyncio.run(navigator.aim([1, 0, 0]))
    assert result["verified"] is True
    assert result["measurement"]["center_error_pixels"] <= 12
    assert navigator.commands == 1
    amount, speed = navigator.pulses[0]
    assert .15 < amount <= MAXIMUM_NAVIGATION_PULSE_SECONDS
    assert speed == DEFAULT_CONTINUOUS_PULSE_SPEED


def test_live_navigation_prioritizes_arrival_error_over_motor_duration():
    """Replay the final two-axis choice measured in the daylight pilot."""
    import time
    from toposync_ext_cameras.panorama_scan import DEFAULT_CONTINUOUS_PULSE_SPEED

    lens = {"width": 960, "height": 540, "fx": 560, "fy": 560, "cx": 479.5, "cy": 269.5}
    reference = {"id": "reference", "rotation_matrix": np.eye(3).tolist()}
    scanner = SimpleNamespace(
        capabilities={"velocity_supported": True, "axes": {"pan": True, "tilt": True}},
        checkpoint={}, last_frame={"capture_evidence": {}, "received_monotonic": time.monotonic()},
    )
    localizer = SimpleNamespace(lens=lens, references=[reference], model={"overlap_links": []},
                                target_reference=lambda _: reference)

    class Navigator(VisualNavigator):
        def __init__(self):
            super().__init__(scanner, localizer, maximum_commands=16)
            self.error = np.array([.01751047, .02279382])
            self.response = {"pan": np.array([-.13907444, -.00215937]),
                             "tilt": np.array([-.00201988, .18715083])}
            self.pulses = []

        async def locate(self):
            return {"rotation_matrix": np.eye(3).tolist(), "reference_id": "reference"}

        def _error(self, *_):
            return self.error.copy()

        async def _target_measurement(self, *_):
            error = np.tan(self.error) * 560
            return {"error_pixels": error.tolist(), "center_error_pixels": float(np.linalg.norm(error)), "analysis_width": 960}

        async def _pulse(self, axis, amount, *, speed=DEFAULT_CONTINUOUS_PULSE_SPEED):
            self.commands += 1
            self.trace.append({"axis": axis, "amount": amount})
            self.pulses.append(axis)
            self.error += self.response[axis] * amount

    navigator = Navigator()
    result = asyncio.run(navigator.aim([1, 0, 0]))
    assert result["verified"] is True
    assert result["measurement"]["center_error_pixels"] <= 12
    assert navigator.pulses == ["tilt"]


@pytest.mark.parametrize("evidence", ["observed", "unverified", "low_overlap", "unstopped", "contradictory", "persistent", "method_disagreement", "projected"])
def test_small_observed_probe_can_identify_axis_without_learning_its_unqualified_gain(evidence):
    lens = {"width": 960, "height": 540, "fx": 560, "fy": 560, "cx": 479.5, "cy": 269.5}
    reference = {"id": "reference", "rotation_matrix": np.eye(3).tolist()}
    scanner = SimpleNamespace(capabilities={"velocity_supported": True, "axes": {"pan": True}},
        checkpoint={}, physical_state="unknown" if evidence == "unstopped" else "stopped",
        last_frame={"capture_evidence": {}})
    localizer = SimpleNamespace(lens=lens, references=[reference], model={"overlap_links": []},
        target_reference=lambda _: reference)

    class Navigator(VisualNavigator):
        def __init__(self):
            super().__init__(scanner, localizer)
            self.error = np.array([.08, 0.])
            self.pulses = []

        async def locate(self):
            return {**reference, "reference_id": "reference"}

        def _error(self, *_):
            return self.error.copy()

        async def _target_measurement(self, *_):
            pixels = np.tan(self.error) * 560
            return {"error_pixels": pixels.tolist(), "center_error_pixels": float(np.linalg.norm(pixels)), "analysis_width": 960}

        async def _pulse(self, axis, amount):
            assert axis not in self.response, "A subminimum response cannot become a motor gain"
            self.commands += 1
            self.pulses.append(amount)
            self.trace.append({"axis": axis, "amount": amount})
            self.last_pulse_match = {"verified": evidence != "unverified",
                "overlap": .7 if evidence == "low_overlap" else .99,
                "displacement": 2.581331 if evidence == "method_disagreement" else (10. if evidence == "contradictory" else 1.17)}
            if evidence == "projected":
                self.last_pulse_match.update(displacement=2.430388, support_scope="distributed_scene",
                    analysis_size=[960, 540], homography=[[.9970829756, 0, 3.2999380171],
                        [-.0016362468, 1, .7830226549], [-.00000607141687, 0, 1.0029054644]])
            self.error[0] -= .3 * amount if evidence in {"observed", "projected"} and self.commands > 1 else (1.866488 if evidence == "method_disagreement" else 1.17) / 560

    navigator = Navigator()
    if evidence in {"observed", "projected"}:
        target = (_rotation_basis(np.eye(3)) @ np.array([-117.782097 / 560, 27.950046 / 560, 1.])
                  if evidence == "projected" else [1, 0, 0])
        result = asyncio.run(navigator.aim(target))
        assert result["verified"] and result["measurement"]["center_error_pixels"] <= 12
        assert navigator.pulses == [.12, .24]
    else:
        with pytest.raises(PanoramaCaptureError, match="visual_response_unavailable"):
            asyncio.run(navigator.aim([1, 0, 0]))
        assert navigator.pulses == ([.12, .24, .48] if evidence == "persistent" else [.12])
        assert not navigator.response
    assert navigator.trace[0]["response_qualified"] is False
    first = navigator.trace[0]
    assert first["response_pixel_delta"] > 0
    assert first["observed_error_radians"][0] < .08
    assert first["response"][0] < 0
    if evidence == "method_disagreement":
        assert first["response_pixel_delta"] < 2 < first["motion_match"]["displacement"]
        assert first["motion_match"]["verified"] is True
        assert navigator.commands == 1 and not navigator.response


@pytest.mark.parametrize('stationary_verified,effective_pulse,initial_response', [
    (True, 2, False), (True, 3, False), (True, None, False), (False, None, False), (True, 2, True), (True, 2, "opposite"),
    (True, None, "opposite"), (False, None, "opposite"),
])
def test_live_probe_escalation_is_bounded_and_requires_qualified_no_effect(stationary_verified, effective_pulse, initial_response):
    from types import SimpleNamespace
    lens = {"width": 960, "height": 540, "fx": 560, "fy": 560, "cx": 479.5, "cy": 269.5}
    reference = {"id": "reference", "rotation_matrix": np.eye(3).tolist()}
    scanner = SimpleNamespace(capabilities={"velocity_supported": True, "axes": {"pan": True, "tilt": True}},
                              checkpoint={}, last_frame={"capture_evidence": {}})
    localizer = SimpleNamespace(lens=lens, references=[reference], model={"overlap_links": []}, target_reference=lambda _: reference)

    class Navigator(VisualNavigator):
        def __init__(self):
            super().__init__(scanner, localizer, maximum_commands=16)
            self.error = np.array([0., -.025])
            self.pulses = []
            if initial_response:
                self.response['tilt'] = np.array([0., .3])
                direction = -1 if initial_response == "opposite" else 1
                self.direction_responses[('tilt', direction)] = (.05, np.array([0., .015 * direction]))

        async def locate(self):
            return {"rotation_matrix": np.eye(3).tolist(), "reference_id": "reference"}

        def _error(self, *_):
            return self.error.copy()

        async def _target_measurement(self, *_):
            error = np.tan(self.error) * 560
            return {"error_pixels": error.tolist(), "center_error_pixels": float(np.linalg.norm(error)), "analysis_width": 960}

        async def _pulse(self, axis, amount):
            self.commands += 1
            self.trace.append({"axis": axis, "amount": amount})
            self.pulses.append(amount)
            self.last_pulse_stationary = stationary_verified
            if self.commands == effective_pulse:
                self.error[1] += .012
                self.last_pulse_stationary = False

    navigator = Navigator()
    if effective_pulse:
        assert asyncio.run(navigator.aim([1, 0, 0]))['measurement']['center_error_pixels'] <= 12
    else:
        code = 'visual_arrival_unconfirmed' if initial_response and not stationary_verified else 'visual_response_unavailable'
        with pytest.raises(PanoramaCaptureError, match=code):
            asyncio.run(navigator.aim([1, 0, 0]))
    expected = [.12, .24] if effective_pulse == 2 else [.12, .24, .48]
    if initial_response:
        if effective_pulse:
            assert len(navigator.pulses) == 2
        elif not stationary_verified:
            assert len(navigator.pulses) <= 6
            assert all(amount == navigator.pulses[0] for amount in navigator.pulses)
        else:
            assert navigator.pulses[-1] == .48
        if initial_response is True:
            assert navigator.pulses[0] == .05
        else:
            assert .05 < navigator.pulses[0] <= .48
        if stationary_verified:
            assert all(first < second <= .48 for first, second in zip(navigator.pulses, navigator.pulses[1:]))
    else:
        assert navigator.pulses == (expected if stationary_verified else [.12])


@pytest.mark.parametrize("initial_coverage", ["visible", "unreachable", "disconnected"])
def test_moving_destination_replaces_initial_ray_before_visual_arrival(initial_coverage):
    lens = {"width": 960, "height": 540, "fx": 560, "fy": 560, "cx": 479.5, "cy": 269.5}
    reference = {"id": "reference", "rotation_matrix": np.eye(3).tolist()}
    distant_reference = {"id": "distant", "rotation_matrix": np.eye(3).tolist()}
    scanner = SimpleNamespace(checkpoint={}, last_frame={"capture_evidence": {}})
    latest = np.array([1., .1, 0.]); latest /= np.linalg.norm(latest)
    requested_references = []
    def target_reference(ray):
        requested_references.append(np.asarray(ray))
        if np.allclose(ray, latest) or initial_coverage == "visible":
            return reference
        return None if initial_coverage == "unreachable" else distant_reference
    localizer = SimpleNamespace(lens=lens, references=[reference, distant_reference], model={"overlap_links": []},
        target_reference=target_reference)
    initial = [1, 0, 0] if initial_coverage == "visible" else [-1, 0, 0]
    current = [initial]
    class Navigator(VisualNavigator):
        async def locate(self):
            await asyncio.sleep(0)
            current[0] = latest.tolist()  # A newer observation arrived during localization.
            return {"rotation_matrix": np.eye(3).tolist(), "reference_id": "reference"}
        def _error(self, *_):
            return np.zeros(2)
        async def _target_measurement(self, target, *_):
            assert np.allclose(target, latest)
            return {"center_error_pixels": 0}
        async def _pulse(self, *args, **kwargs):
            pytest.fail("A visually centred updated target must not cause a pulse")
    result = asyncio.run(Navigator(scanner, localizer).aim(initial, target_provider=lambda: current[0]))
    assert result["verified"] and result["target_ray"] == pytest.approx(latest.tolist())
    assert requested_references and all(np.allclose(ray, latest) for ray in requested_references)


def test_live_control_measures_each_direction_and_compensates_observed_startup_delay():
    from toposync_ext_cameras.panorama_scan import DEFAULT_CONTINUOUS_PULSE_SPEED
    lens = {"width": 960, "height": 540, "fx": 560, "fy": 560, "cx": 479.5, "cy": 269.5}
    reference = {"id": "reference", "rotation_matrix": np.eye(3).tolist()}
    scanner = SimpleNamespace(capabilities={"velocity_supported": True, "axes": {"tilt": True}},
        checkpoint={}, last_frame={"capture_evidence": {}})
    localizer = SimpleNamespace(lens=lens, references=[reference], model={"overlap_links": []},
        target_reference=lambda _: reference)

    class Navigator(VisualNavigator):
        def __init__(self):
            super().__init__(scanner, localizer)
            self.error = np.array([0., -.04])
            self.pulses = []

        async def locate(self):
            return {"rotation_matrix": np.eye(3).tolist(), "reference_id": "reference"}

        def _error(self, *_):
            return self.error.copy()

        async def _target_measurement(self, *_):
            error = np.tan(self.error) * 560
            return {"error_pixels": error.tolist(), "center_error_pixels": float(np.linalg.norm(error)),
                "analysis_width": 960}

        async def _pulse(self, axis, amount, *, speed=DEFAULT_CONTINUOUS_PULSE_SPEED):
            assert speed == DEFAULT_CONTINUOUS_PULSE_SPEED
            self.commands += 1
            self.trace.append({"axis": axis, "amount": amount})
            self.pulses.append(amount)
            # Different gains by direction, both with a measured startup delay.
            travel = max(0., abs(amount) - .12) * (.55 if amount > 0 else .35)
            self.last_pulse_stationary = travel == 0
            self.error[1] += np.copysign(travel, amount)

    navigator = Navigator()
    result = asyncio.run(navigator.aim([1, 0, 0], maximum_error_pixels=3))
    assert result["measurement"]["center_error_pixels"] <= 3
    assert navigator.pulses[:4] == pytest.approx([.12, .24, -.12, -.24])
    assert any(.12 < pulse < .24 for pulse in navigator.pulses[4:])


def test_live_control_does_not_reapply_transient_takeup_after_direction_responds():
    lens = {"width": 960, "height": 540, "fx": 582, "fy": 582, "cx": 479.5, "cy": 269.5}
    reference = {"id": "reference", "rotation_matrix": np.eye(3).tolist()}
    scanner = SimpleNamespace(capabilities={"velocity_supported": True, "axes": {"tilt": True}},
        checkpoint={}, last_frame={"capture_evidence": {}}, physical_state="stopped")
    localizer = SimpleNamespace(lens=lens, references=[reference], model={"overlap_links": []},
        target_reference=lambda _: reference)

    class Navigator(VisualNavigator):
        def __init__(self):
            super().__init__(scanner, localizer)
            self.error = np.array([.00318, .03540])
            self.responded = set()

        async def locate(self):
            return {**reference, "reference_id": "reference"}

        def _error(self, *_):
            return self.error.copy()

        async def _target_measurement(self, *_):
            pixels = np.tan(self.error) * 582
            return {"error_pixels": pixels.tolist(), "center_error_pixels": float(np.linalg.norm(pixels)),
                    "analysis_width": 960}

        async def _pulse(self, axis, amount, *, speed=.1):
            assert axis == "tilt" and speed == .1
            self.commands += 1
            self.trace.append({"axis": axis, "amount": amount})
            direction = 1 if amount > 0 else -1
            # Trial42: short reversal pulses were stationary, then the same direction responded faster.
            startup = 0 if direction in self.responded else (.12 if direction > 0 else .24)
            gain = .17447 if direction in self.responded else (.28 if direction > 0 else .197)
            travel = max(0, abs(amount) - startup) * gain
            self.last_pulse_stationary = travel == 0
            self.last_pulse_match = {"verified": True, "overlap": .98, "displacement": travel * 582}
            if travel:
                self.responded.add(direction)
            self.error[1] += direction * travel

    navigator = Navigator()
    result = asyncio.run(navigator.aim([1, 0, 0], maximum_error_pixels=12))
    assert result["verified"] and result["measurement"]["center_error_pixels"] <= 12
    assert navigator.commands <= 16


@pytest.mark.parametrize("outcome", ["arrival", "total_budget", "fine_budget"])
def test_bidirectional_identification_preserves_bounded_fine_corrections(outcome):
    lens = {"width": 960, "height": 540, "fx": 560, "fy": 560,
            "cx": 479.5, "cy": 269.5}
    reference = {"id": "reference", "rotation_matrix": np.eye(3).tolist()}
    scanner = SimpleNamespace(capabilities={"velocity_supported": True, "axes": {"tilt": True}},
        checkpoint={}, last_frame={"capture_evidence": {}})
    localizer = SimpleNamespace(lens=lens, references=[reference], model={"overlap_links": []},
        target_reference=lambda _: reference)

    class Navigator(VisualNavigator):
        def __init__(self):
            super().__init__(scanner, localizer, maximum_commands=6 if outcome == "total_budget" else 16)
            self.error = np.array([0., -.031])
            self.pulses = []
            self.feedback_commands = []

        async def locate(self):
            return {**reference, "reference_id": "reference"}

        def _error(self, *_):
            return self.error.copy()

        async def _target_measurement(self, *_):
            pixels = np.tan(self.error) * 560
            return {"error_pixels": pixels.tolist(), "center_error_pixels": float(np.linalg.norm(pixels)),
                    "analysis_width": 960}

        async def _pulse(self, axis, amount):
            if self.commands >= self.maximum_commands:
                # Exercise the real transport guard before substituting the motor.
                return await super()._pulse(axis, amount)
            self.commands += 1
            self.trace.append({**scanner.checkpoint["navigation_step"], "axis": axis, "amount": amount})
            self.pulses.append(amount)
            if self.motion_feedback_target is not None:
                self.feedback_commands.append(self.commands)
            # Two stationary windows per direction, followed by opposite overshoots.
            travel = max(0., abs(amount) - .24) * .27
            self.last_pulse_stationary = travel == 0
            if outcome == "fine_budget" and self.commands > 6:
                self.last_pulse_stationary = False
                travel = 0
            self.error[1] += np.copysign(travel, amount)

    navigator = Navigator()
    if outcome == "arrival":
        result = asyncio.run(navigator.aim([1, 0, 0]))
        assert result["verified"] and result["measurement"]["center_error_pixels"] <= 12
        # A short conservative correction confirms that startup repeats after the first response.
        assert navigator.commands == 8
        assert navigator.feedback_commands == [7, 8]
    else:
        code = "visual_navigation_budget_exhausted" if outcome == "total_budget" else "visual_arrival_unconfirmed"
        with pytest.raises(PanoramaCaptureError, match=code):
            asyncio.run(navigator.aim([1, 0, 0]))
        assert navigator.commands == (6 if outcome == "total_budget" else 12)
        assert navigator.feedback_commands == ([] if outcome == "total_budget" else list(range(7, 13)))
    assert navigator.pulses[:6] == pytest.approx([.12, .24, .48, -.12, -.24, -.48])
    assert all(step["kind"] == "probe" for step in navigator.trace[:6])
    assert all(step["kind"] == "correction" for step in navigator.trace[6:])


@pytest.mark.parametrize("expiry_stage", ["measurement", "pulse"])
@pytest.mark.parametrize("recovers", [False, True])
def test_expired_measurement_after_no_effect_renews_without_an_extra_pulse(expiry_stage, recovers):
    from toposync_ext_cameras.panorama_navigation import _ExpiredQualifiedFrame
    lens = {"width": 960, "height": 540, "fx": 560, "fy": 560, "cx": 479.5, "cy": 269.5}
    reference = {"id": "reference", "rotation_matrix": np.eye(3).tolist()}
    scanner = SimpleNamespace(checkpoint={}, last_frame={"capture_evidence": {}},
        capabilities={"velocity_supported": True, "axes": {"pan": True}})
    localizer = SimpleNamespace(lens=lens, references=[reference], model={"overlap_links": []},
        target_reference=lambda _: reference)
    class Navigator(VisualNavigator):
        renewed = False
        renewals = 0
        async def locate(self):
            return {"rotation_matrix": np.eye(3).tolist(), "reference_id": "reference"}
        def _error(self, *_):
            return np.array([.2, 0])
        async def _target_measurement(self, *_):
            if expiry_stage == "measurement" and self.commands and not self.renewed:
                raise _ExpiredQualifiedFrame()
            return {"center_error_pixels": 0 if self.renewed else 100}
        async def _renew_localization_frame(self, error):
            assert self.commands == 1
            self.renewals += 1
            self.renewed = recovers
            return {"capture_evidence": {"sequence": 2}}
        async def _pulse(self, axis, amount):
            if expiry_stage == "pulse" and self.commands and not self.renewed:
                raise _ExpiredQualifiedFrame()
            self.commands += 1
            self.last_pulse_stationary = True
            self.trace.append({"axis": axis})
    navigator = Navigator(scanner, localizer)
    if recovers:
        result = asyncio.run(navigator.aim([1, 0, 0]))
        assert result["verified"] and navigator.renewed
    else:
        with pytest.raises(_ExpiredQualifiedFrame):
            asyncio.run(navigator.aim([1, 0, 0]))
    assert navigator.renewals == (2 if expiry_stage == "pulse" and not recovers else 1)
    assert navigator.commands == 1


@pytest.mark.parametrize("expires_during_persist", [False, True])
def test_expired_pulse_is_rejected_before_transport(monkeypatch, expires_during_persist):
    import toposync_ext_cameras.panorama_navigation as navigation
    clock = [100. if expires_during_persist else 102.]
    monkeypatch.setattr(navigation.time, "monotonic", lambda: clock[0])
    async def persist():
        clock[0] = 102.
    scanner = SimpleNamespace(last_frame={"received_monotonic": 99.5}, checkpoint={},
        _check=lambda: None, _persist=persist, _pulse=AsyncMock(),
        capabilities={"velocity_supported": True}, physical_state="stopped")
    navigator = VisualNavigator(scanner, None)
    with pytest.raises(navigation._ExpiredQualifiedFrame):
        asyncio.run(navigator._pulse("pan", .12))
    scanner._pulse.assert_not_awaited()
    assert navigator.commands == int(expires_during_persist)
    if expires_during_persist:
        assert navigator.trace[-1]["state"] == "rejected_before_transport"


@pytest.mark.parametrize("diverges", [False, True])
def test_navigation_compares_changed_intermediate_against_its_own_departure(monkeypatch, diverges):
    import toposync_ext_cameras.panorama_navigation as navigation
    rotation = cv2.Rodrigues(np.array([0., .8, 0.]))[0]
    references = [{"id": name, "rotation_matrix": matrix.tolist()} for name, matrix in
                  [("start", np.eye(3)), ("middle", rotation), ("end", np.eye(3))]]
    middle = _rotation_basis(rotation)[:, 2]
    target = np.array([0., 1., 0.])
    scanner = SimpleNamespace(capabilities={"relative_supported": True, "axes": {"pan": True}},
                              checkpoint={}, last_frame={"capture_evidence": {}})
    localizer = SimpleNamespace(lens={"width": 960, "height": 540, "fx": 560, "fy": 560},
        references=references, model={"overlap_links": [["start", "middle"], ["middle", "end"]]},
        target_reference=lambda _: references[-1])

    class Navigator(VisualNavigator):
        async def locate(self):
            return {"rotation_matrix": np.eye(3).tolist(), "reference_id": "start"}

        def _error(self, ray, *_):
            if np.array_equal(ray, middle):
                return np.array([.4 if not self.commands else .2, 0.])
            return np.array([.7 if self.commands == 1 else .95 if diverges else .5, 0.])

        async def _target_measurement(self, ray, *_):
            assert np.array_equal(ray, target) and self.commands == 2
            return {"error_pixels": [0., 0.], "center_error_pixels": 0., "analysis_width": 960}

        async def _pulse(self, axis, amount):
            self.commands += 1
            self.trace.append({"axis": axis, "amount": amount})

    navigator = Navigator(scanner, localizer)
    navigator.response = {"pan": np.array([-.5, 0.])}
    monkeypatch.setattr(navigation, "ray_to_image_pixel", lambda ray, *_args, **_kwargs:
        None if (np.array_equal(ray, target) and navigator.commands < 2
                 or np.array_equal(ray, middle) and navigator.commands == 1) else (480, 270))
    if diverges:
        with pytest.raises(PanoramaCaptureError, match="visual_correction_diverged"):
            asyncio.run(navigator.aim(target))
    else:
        assert asyncio.run(navigator.aim(target))["verified"]
    assert navigator.commands == 2


def test_navigation_leaves_overlap_route_as_soon_as_requested_target_is_visible(monkeypatch):
    import toposync_ext_cameras.panorama_navigation as navigation
    from types import SimpleNamespace
    references = [{"id": name, "rotation_matrix": np.eye(3).tolist()} for name in ['start', 'middle', 'end']]
    scanner = SimpleNamespace(capabilities={"relative_supported": True, "axes": {"pan": True}},
                              checkpoint={}, last_frame={"capture_evidence": {}})
    localizer = SimpleNamespace(lens={"width": 960, "height": 540, "fx": 560, "fy": 560}, references=references,
                                model={"overlap_links": [['start', 'middle'], ['middle', 'end']]},
                                target_reference=lambda _: references[-1])
    target = np.array([0., 1., 0.])

    class Navigator(VisualNavigator):
        async def locate(self):
            return {"rotation_matrix": np.eye(3).tolist(), "reference_id": 'start' if not self.commands else 'middle'}

        def _error(self, *_):
            return np.array([.2 - .03 * self.commands, 0.])

        async def _target_measurement(self, measured_target, *_):
            assert np.array_equal(measured_target, target)
            return {"error_pixels": [0., 0.], "center_error_pixels": 0., "analysis_width": 960}

        async def _pulse(self, axis, amount):
            assert self.commands == 0, 'No further intermediate target may execute after acquiring the real target'
            self.commands += 1
            self.trace.append({"axis": axis, "amount": amount})

    navigator = Navigator(scanner, localizer)
    monkeypatch.setattr(navigation, 'ray_to_image_pixel', lambda ray, *_args, **_kwargs:
                        None if np.array_equal(ray, target) and not navigator.commands else (480, 270))
    result = asyncio.run(navigator.aim(target))
    assert result['verified'] and result['commands'] == 1


@pytest.mark.parametrize('initial_error,first_axis', [([-.6, .12], 'pan'), ([.02, .6], 'tilt')])
def test_navigation_defers_unknown_axis_while_known_response_makes_progress(initial_error, first_axis):
    """A stale tilt gain must not force repeated tilt probes during a long pan."""
    lens = {'width': 960, 'height': 540, 'fx': 560, 'fy': 560, 'cx': 479.5, 'cy': 269.5}
    reference = {'id': 'reference', 'rotation_matrix': np.eye(3).tolist()}
    scanner = SimpleNamespace(capabilities={'relative_supported': True, 'axes': {'pan': True, 'tilt': True}},
                              checkpoint={}, last_frame={'capture_evidence': {}})
    localizer = SimpleNamespace(lens=lens, references=[reference], model={'overlap_links': []},
                                target_reference=lambda _: reference)

    class Navigator(VisualNavigator):
        def __init__(self):
            super().__init__(scanner, localizer, maximum_commands=16)
            self.error = np.array(initial_error)
            self.response = {'pan': np.array([-.2, 0.])}

        async def locate(self):
            return {'rotation_matrix': np.eye(3).tolist(), 'reference_id': 'reference'}

        def _error(self, *_):
            return self.error.copy()

        async def _target_measurement(self, *_):
            pixels = np.tan(self.error) * 560
            return {'error_pixels': pixels.tolist(), 'center_error_pixels': float(np.linalg.norm(pixels)), 'analysis_width': 960}

        async def _pulse(self, axis, amount):
            assert self.commands < self.maximum_commands
            planning = scanner.checkpoint["navigation_step"]
            assert planning["planning_error_radians"] == pytest.approx(self.error)
            assert planning["planning_response"] == (self.response[axis].tolist() if axis in self.response else None)
            assert planning["fine_control"] is False
            self.commands += 1
            self.trace.append({'axis': axis, 'amount': amount})
            self.error += np.array([-.2, 0.] if axis == 'pan' else [0., .24]) * amount

    navigator = Navigator()
    result = asyncio.run(navigator.aim([1., 0., 0.]))
    assert navigator.trace[0]['axis'] == first_axis
    assert any(entry['axis'] == 'tilt' for entry in navigator.trace)
    assert result['verified'] and result['measurement']['center_error_pixels'] <= 12


def _reference_probe_fixture():
    rotations = [cv2.Rodrigues(np.array([-angle, 0., 0.]))[0].tolist() for angle in (0., .04, .08)]
    photos = [{"id": str(i), "capture_instance": "original", "generation": 1, "sequence": 10+i*10,
               "region_command_id": f"region-{i}" if i else None,
               "control_command_id": f"control-{i}" if i else None} for i in range(3)]
    commands = [{"id": f"region-{i}", "state": "observed", "returning": False, "outcome": "capture_stable",
                 "baseline": {"capture_instance": "original", "generation": 1, "sequence": 5+i*10}}
                for i in (1, 2)]
    attempts = [{"outcome": "capture_stable", "requested_velocity": {"pan": 0., "tilt": -.1},
                 "command_receipt": {"command_id": f"control-{i}", "command_kind": "continuous_move", "accepted": True, "stale_after_execution": False},
                 "correction_precondition": {"verified": True, "overlap": .99, "displacement": .1}}
                for i in (1, 2)]
    model = {"captures": [{"id": str(i), "rotation_matrix": rotation} for i, rotation in enumerate(rotations)]}
    return model, photos, commands, attempts


@pytest.mark.parametrize("invalid", [None, "precondition", "receipt", "generation", "intervening", "two_axes", "duplicate", "disagreement", "nonfinite"])
def test_reference_probe_direction_requires_two_causal_nearby_commands(invalid):
    from toposync_ext_cameras.panorama_navigation import reference_probe_observations, reference_probe_direction
    model, photos, commands, attempts = _reference_probe_fixture()
    if invalid == "precondition":
        attempts[0]["correction_precondition"]["verified"] = False
    elif invalid == "receipt":
        attempts[0]["command_receipt"]["stale_after_execution"] = True
    elif invalid == "generation":
        photos[0]["generation"] = 2
    elif invalid == "intervening":
        commands.insert(0, {"id": "unobserved"})
    elif invalid == "two_axes":
        attempts[0]["requested_velocity"]["pan"] = .1
    elif invalid == "duplicate":
        photos[2]["control_command_id"] = "control-1"
        attempts[1]["command_receipt"]["command_id"] = "control-1"
    elif invalid == "disagreement":
        model["captures"][2]["rotation_matrix"] = cv2.Rodrigues(np.array([.08, 0., 0.]))[0].tolist()
    elif invalid == "nonfinite":
        attempts[0]["correction_precondition"]["overlap"] = float("nan")
    observations = reference_probe_observations(model, photos, commands, attempts)
    from toposync_ext_cameras.processing.panorama_mapping import _rotation_basis
    basis = _rotation_basis(np.eye(3))
    target = basis @ np.array([0., .05, 1.])
    assert reference_probe_direction("tilt", target, np.eye(3), observations) == (-1 if invalid is None else None)
    if invalid is None:
        assert reference_probe_direction("tilt", basis @ np.array([0., -.05, 1.]), np.eye(3), observations) == 1
        far = cv2.Rodrigues(np.array([0., .5, 0.]))[0]
        assert reference_probe_direction("tilt", _rotation_basis(far) @ np.array([0., .05, 1.]), far, observations) is None
        assert reference_probe_direction("pan", target, np.eye(3), observations) is None
        assert reference_probe_direction("tilt", basis @ np.array([.05, 0., 1.]), np.eye(3), observations) is None


def test_reference_direction_only_selects_short_probe_and_arrival_is_measured():
    from toposync_ext_cameras.panorama_navigation import reference_probe_observations
    lens = {"width": 960, "height": 540, "fx": 560, "fy": 560, "cx": 479.5, "cy": 269.5}
    reference = {"id": "reference", "rotation_matrix": np.eye(3).tolist()}
    scanner = SimpleNamespace(capabilities={"velocity_supported": True, "axes": {"tilt": True}},
                              checkpoint={}, last_frame={"capture_evidence": {}})
    localizer = SimpleNamespace(lens=lens, references=[reference], model={"overlap_links": []},
                                target_reference=lambda _: reference,
                                probe_observations=reference_probe_observations(*_reference_probe_fixture()))

    class Navigator(VisualNavigator):
        def __init__(self):
            super().__init__(scanner, localizer)
            self.rotation = np.eye(3)
            self.pulses = []

        async def locate(self):
            return {"rotation_matrix": self.rotation.tolist(), "reference_id": "reference"}

        async def _target_measurement(self, target, located):
            error = np.tan(self._error(target, located)) * 560
            return {"error_pixels": error.tolist(), "center_error_pixels": float(np.linalg.norm(error)), "analysis_width": 960}

        async def _pulse(self, axis, amount):
            assert not self.response, 'Historical direction must not install an old motor gain'
            self.commands += 1
            self.trace.append({"axis": axis, "amount": amount})
            self.pulses.append((axis, amount))
            self.rotation = self.rotation @ cv2.Rodrigues(np.array([amount*.2, 0., 0.]))[0]

    navigator = Navigator()
    from toposync_ext_cameras.processing.panorama_mapping import _rotation_basis
    result = asyncio.run(navigator.aim(_rotation_basis(np.eye(3)) @ np.array([0., .03, 1.])))
    assert navigator.pulses == [("tilt", -.12)]
    assert result["verified"] and result["measurement"]["center_error_pixels"] <= 12
    assert scanner.checkpoint["navigation_step"]["reference_probe_direction"] == -1
    assert scanner.checkpoint["navigation_step"]["response_before"]["rotation_matrix"] == np.eye(3).tolist()
    assert navigator.trace[-1]["response_after"]["rotation_matrix"] == navigator.rotation.tolist()
    navigator.rotation[:] = 0
    assert navigator.trace[-1]["response_after"]["rotation_matrix"] != navigator.rotation.tolist()


@pytest.mark.parametrize("recovers", [True, False])
def test_expiring_target_measurement_reobserves_before_arrival_without_motion(monkeypatch, recovers):
    from toposync_ext_cameras import panorama_navigation as navigation
    clock = [10.0]
    monkeypatch.setattr(navigation.time, "monotonic", lambda: clock[0])
    lens = {"width": 960, "height": 540, "fx": 560, "fy": 560, "cx": 479.5, "cy": 269.5}
    reference = {"id": "reference", "rotation_matrix": np.eye(3).tolist()}
    calls, windows = [], []

    def frame():
        return {"image": np.zeros((2, 2), np.uint8), "received_monotonic": clock[0],
                "capture_evidence": {"sequence": len(windows) + 1}}

    async def observe():
        windows.append(clock[0])
        return frame()

    def measure(*_):
        calls.append(clock[0])
        if not recovers or len(calls) == 1:
            clock[0] += 1.1
        return {"center_error_pixels": 0, "error_pixels": [0, 0], "analysis_width": 960}

    scanner = SimpleNamespace(checkpoint={}, last_frame=frame(), _reference_window=observe)
    localizer = SimpleNamespace(lens=lens, references=[reference], model={"overlap_links": []},
                                target_reference=lambda _: reference, measure_target=measure)

    class Navigator(VisualNavigator):
        async def locate(self):
            return {"rotation_matrix": np.eye(3).tolist(), "reference_id": "reference"}

        async def _pulse(self, *_args, **_kwargs):
            pytest.fail("An expired measurement must not dispatch a movement")

    navigator = Navigator(scanner, localizer)
    if recovers:
        result = asyncio.run(navigator.aim([1, 0, 0]))
        assert result["verified"] and result["capture_evidence"]["sequence"] == 2
        assert len(windows) == 1
    else:
        with pytest.raises(PanoramaCaptureError, match="panorama_frame_not_recent"):
            asyncio.run(navigator.aim([1, 0, 0]))
        assert len(windows) == 2
    assert navigator.commands == 0


def test_outbound_inverse_probe_rejects_overshoot_at_dispatched_duration():
    from toposync_ext_cameras import panorama_navigation as navigation

    checkpoint = {"return_outbound_seed": {
        "return_epoch": "current", "axis": "pan", "direction": 1,
        "duration_seconds": 0.3, "overlap": 0.97, "displacement": 30.0,
        "observed_shift": [-30.0, 0.0],
    }}
    # A 50 ms prediction improves this residual; the actual 80 ms probe
    # overshoots it. Reject before dispatch instead of relying on Stop later.
    error = np.array([-3.0, -1.0])
    assert np.linalg.norm(error + [5.0, 0.0]) < np.linalg.norm(error)
    assert np.linalg.norm(error + [8.0, 0.0]) > np.linalg.norm(error)
    decision = navigation._outbound_inverse_probe(
        checkpoint, error, return_epoch="current", missing_axes=["pan"]
    )
    assert decision is not None and decision[1] == 0
    # Native recall can also cross the reference; use the observed forward
    # direction when that is the candidate which reduces the residual.
    forward = navigation._outbound_inverse_probe(
        checkpoint, np.array([10.0, 0.0]),
        return_epoch="current", missing_axes=["pan"],
    )
    assert forward is not None and forward[1] == 0.08


def test_reference_return_never_falls_back_to_blind_probe_after_seed_overshoot(monkeypatch):
    from toposync_ext_cameras import panorama_navigation as navigation

    monkeypatch.setattr(navigation, "_match", lambda *_: {
        "verified": True, "overlap": 0.97, "displacement": 4.02,
        "shift_x": 2.79, "shift_y": -1.58,
    })

    async def pulse(*_args, **_kwargs):
        pytest.fail("Both observed-direction candidates overshoot; no command is justified")

    scanner = SimpleNamespace(
        checkpoint={"return_epoch": "current", "return_outbound_seed": {
            "return_epoch": "current", "axis": "pan", "direction": 1,
            "duration_seconds": 0.3, "overlap": 0.96, "displacement": 32.98,
            "observed_shift": [-26.07, -0.58],
        }},
        capabilities={"velocity_supported": True, "axes": {"pan": True, "tilt": True}},
        _pulse=pulse,
    )
    from unittest.mock import AsyncMock
    from toposync_ext_cameras.panorama_scan import _Scan
    scanner._last_return_replay = SimpleNamespace(value={"return_failure_replay_id": "reserved"})
    scanner.take_return_replay = _Scan.take_return_replay.__get__(scanner)
    scanner._preserve_replay = AsyncMock()
    asyncio.run(navigation.correct_reference(
        scanner, np.zeros((1, 1), np.uint8),
        {"frame": {"image": np.zeros((1, 1), np.uint8)}},
    ))
    scanner._preserve_replay.assert_awaited_once()
    assert scanner.checkpoint["return_failure_replay"] == "reserved"
    assert scanner.take_return_replay() is None
    assert scanner.checkpoint["return_correction_state"] == "rejected"
    assert scanner.checkpoint["return_corrections"][-1]["reason"] == "visual_control_resolution_unverified"


@pytest.mark.parametrize("repetition", range(3))
@pytest.mark.parametrize("status", ["candidate", "qualified"])
@pytest.mark.parametrize("gain", [.3, .15])
def test_automatic_approach_requires_qualification_and_current_visual_arrival(repetition, status, gain):
    from toposync_ext_cameras.panorama_approach import build_approach
    from test_camera_panorama_approach import fixture
    from toposync_ext_cameras.processing.panorama_mapping import _rotation_basis
    reference = {"id": "reference", "rotation_matrix": np.eye(3).tolist()}
    scanner = SimpleNamespace(capabilities={"axes": {"pan": True}}, checkpoint={},
                              last_frame={"capture_evidence": {}})
    localizer = SimpleNamespace(lens={"width": 960, "height": 540, "fx": 560, "fy": 560,
                                      "cx": 479.5, "cy": 269.5}, references=[reference],
                                model={"overlap_links": []}, target_reference=lambda _: reference,
                                approach={**build_approach(*fixture(), "identity"), "status": status})

    class Navigator(VisualNavigator):
        def __init__(self):
            super().__init__(scanner, localizer, maximum_commands=12)
            self.rotation = np.eye(3)
            self.pulses = []
            self.measurements = 0

        async def locate(self):
            return {"rotation_matrix": self.rotation.tolist(), "reference_id": "reference"}

        async def _target_measurement(self, target, located):
            self.measurements += 1
            error = np.tan(self._error(target, located)) * 560
            return {"error_pixels": error.tolist(), "center_error_pixels": float(np.linalg.norm(error)), "analysis_width": 960}

        async def _pulse(self, axis, amount):
            assert self.commands < self.maximum_commands
            assert axis == "pan" and abs(amount) <= .6
            self.commands += 1
            self.pulses.append(amount)
            self.trace.append({"axis": axis, "amount": amount})
            self.rotation = self.rotation @ cv2.Rodrigues(np.array([0., amount * gain, 0.]))[0]

    navigator = Navigator()
    result = asyncio.run(navigator.aim(_rotation_basis(np.eye(3)) @ np.array([.25, 0., 1.])))
    assert result["verified"] and result["measurement"]["center_error_pixels"] <= 12
    assert navigator.measurements > 1
    assert navigator.pulses[0] == (.5 if status == "qualified" else .12)


@pytest.mark.parametrize("changed_during", ["correction_measurement", "arrival_measurement", "stationary_arrival", "continuous_updates"])
def test_target_change_during_measurement_replans_without_old_pulse_or_arrival(changed_during):
    lens = {"width": 960, "height": 540, "fx": 560, "fy": 560, "cx": 479.5, "cy": 269.5}
    reference = {"id": "reference", "rotation_matrix": np.eye(3).tolist()}
    scanner = SimpleNamespace(capabilities={"axes": {"pan": True}}, checkpoint={}, last_frame={"capture_evidence": {}})
    localizer = SimpleNamespace(lens=lens, references=[reference], model={"overlap_links": []},
        target_reference=lambda _: reference)
    first = np.array([1., .1, 0.]); first /= np.linalg.norm(first)
    latest = np.array([1., -.1, 0.]); latest /= np.linalg.norm(latest)
    observed = [first]
    measurements = []

    class Navigator(VisualNavigator):
        async def locate(self):
            if changed_during == "continuous_updates" and len(measurements) >= 12:
                raise PanoramaCaptureError("capture_budget_exceeded")
            return {"rotation_matrix": np.eye(3).tolist(), "reference_id": "reference"}

        def _error(self, *_):
            return np.array([.025 if changed_during == "continuous_updates" else .1, 0.])

        async def _target_measurement(self, target, *_):
            measurements.append(np.asarray(target).copy())
            if changed_during == "continuous_updates":
                observed[0] = latest if np.allclose(target, first) else first
                return {"center_error_pixels": 14, "error_pixels": [14, 0], "analysis_width": 960}
            if changed_during != "stationary_arrival" or self.commands:
                observed[0] = latest  # New detection arrives while image matching yields.
            error = 0 if np.allclose(target, latest) or changed_during == "arrival_measurement" or self.commands else 56
            return {"center_error_pixels": error, "error_pixels": [error, 0], "analysis_width": 960}

        async def _pulse(self, *args, **kwargs):
            if changed_during != "stationary_arrival" or self.commands:
                pytest.fail("The old direction must not dispatch a pulse")
            self.commands += 1
            self.last_pulse_stationary = True
            self.trace.append({})

    navigator = Navigator(scanner, localizer)
    if changed_during == "continuous_updates":
        with pytest.raises(PanoramaCaptureError, match="capture_budget_exceeded"):
            asyncio.run(navigator.aim(first, target_provider=lambda: observed[0].tolist()))
        assert len(measurements) == 12 and navigator.commands == 0 and not navigator.trace
        assert scanner.checkpoint["navigation_target_replans"] == 12
        return
    result = asyncio.run(navigator.aim(first, target_provider=lambda: observed[0].tolist()))
    assert result["target_ray"] == pytest.approx(latest)
    pulses = int(changed_during == "stationary_arrival")
    assert len(measurements) == 2 + pulses and np.allclose(measurements[-1], latest)
    assert navigator.commands == pulses and len(navigator.trace) == pulses
    assert scanner.checkpoint["navigation_target_replans"] == 1


@pytest.mark.parametrize("velocity", [-.08, .02, .08])
def test_fresh_qualified_pose_retargets_a_moving_subject_without_waiting_for_a_quiet_frame(velocity):
    import math
    import time

    class FreshCommand(Exception):
        pass

    lens = {"width": 960, "height": 540, "fx": 560, "fy": 560, "cx": 479.5, "cy": 269.5}
    reference = {"id": "reference", "rotation_matrix": np.eye(3).tolist()}
    scanner = SimpleNamespace(capabilities={"axes": {"pan": True}}, checkpoint={}, physical_state="stopped",
        last_frame={"capture_evidence": {"capture_instance": "decoder", "generation": 1, "sequence": 1},
            "received_monotonic": time.monotonic()})
    localizer = SimpleNamespace(lens=lens, references=[reference], model={"overlap_links": []},
        target_reference=lambda _: reference)
    angle = [.15]
    direction = lambda: [math.cos(angle[0]), math.sin(angle[0]), 0.]

    class Navigator(VisualNavigator):
        def __init__(self):
            super().__init__(scanner, localizer)
            self.measurements = 0
            self.response = {"pan": np.array([-.5, 0.])}

        async def locate(self):
            if self.measurements > 4:
                pytest.fail("Repeated analysis starved a continuously updating target")
            return {**reference, "reference_id": "reference", "analysis_width": 960,
                "validation_matches": 24, "validation_p95_pixels": 1., "inlier_fraction": .8}

        async def _target_measurement(self, target, located):
            self.measurements += 1
            measured = localized_axis_measurement(target, lens, located)
            angle[0] += velocity  # Independent subject motion while matching the frame.
            return measured

        async def _pulse(self, axis, amount, **kwargs):
            assert axis == "pan"
            assert scanner.checkpoint["navigation_step"]["target_ray"] == pytest.approx(direction())
            assert amount == pytest.approx(min(.6, angle[0] / .5 * .8), rel=.002)
            assert self.measurements == 1
            raise FreshCommand()

    navigator = Navigator()
    with pytest.raises(FreshCommand):
        asyncio.run(navigator.aim(direction(), target_provider=direction))
    assert scanner.checkpoint["navigation_target_rebases"] == 1


@pytest.mark.parametrize("velocity,trajectory,maneuver_at", [(-.06, "constant", None), (.03, "constant", None), (.12, "constant", None),
    (.12, "stop", .62), (.12, "reverse", .62), (.12, "variable_delay", None), (.12, "dispatch_delay", None),
    (.12, "dispatch_expired", None), (.12, "dispatch_small_change", None),
    (.12, "stop", .3), (.12, "stop", .9), (.12, "reverse", .3), (.12, "reverse", .9)])
@pytest.mark.parametrize("prediction_enabled,prediction_support", [(False, "none"), (True, "valid"),
    (True, "no_coverage"), (True, "velocity_disagreement")])
def test_moving_subject_replay_exposes_speed_limit_without_relaxing_arrival(monkeypatch, record_property, velocity, trajectory, maneuver_at, prediction_enabled, prediction_support):
    """Ideal synthetic pan plant; no device, decoder or physical timing qualification."""
    import math
    import json
    from toposync_ext_cameras import panorama_navigation as navigation

    elapsed, camera_angle = [0.], [0.]
    monkeypatch.setattr(navigation.time, "monotonic", lambda: 100. + elapsed[0])
    lens = {"width": 960, "height": 540, "fx": 560, "fy": 560, "cx": 479.5, "cy": 269.5}
    reference = {"id": "reference", "rotation_matrix": np.eye(3).tolist()}
    scanner = SimpleNamespace(capabilities={"axes": {"pan": True}}, checkpoint={}, physical_state="stopped", last_frame={})
    localizer = SimpleNamespace(lens=lens, references=[reference], model={"overlap_links": []},
        target_reference=lambda _: reference, coverage_mask=np.ones((40, 80), dtype=np.uint8))
    if prediction_support == "no_coverage":
        localizer.coverage_mask[:] = 0
    if prediction_support == "velocity_disagreement":
        original_predict = navigation.TargetMotion.predict
        def uncertain_predict(self, *args):
            candidate = original_predict(self, *args)
            if candidate:
                angle = math.atan2(candidate["ray"][1], candidate["ray"][0]) + .2
                candidate["comparison_ray"] = [math.cos(angle), math.sin(angle), 0.]
            return candidate
        monkeypatch.setattr(navigation.TargetMotion, "predict", uncertain_predict)

    def target_angle():
        if trajectory in ("stop", "reverse"):
            return .18 + velocity * min(elapsed[0], maneuver_at) - (velocity * max(0., elapsed[0] - maneuver_at) if trajectory == "reverse" else 0.)
        return .18 + velocity * elapsed[0]

    def direction():
        return [math.cos(target_angle()), math.sin(target_angle()), 0.]

    observation_sequence, observation_time = [0], [None]
    def observation():
        if observation_time[0] != elapsed[0]:
            observation_sequence[0] += 1
            observation_time[0] = elapsed[0]
        return {"scope": ["camera", "source", "job", 1, "artifact", "geometry"],
            "capture_instance": "target-replay", "generation": 1, "sequence": observation_sequence[0],
            "observed_monotonic": 100. + elapsed[0]}

    class ReplayDeadline(Exception):
        pass

    class Navigator(VisualNavigator):
        def __init__(self):
            super().__init__(scanner, localizer)
            self.response = {"pan": np.array([-.5, 0.])}
            self.frames = 0
            self.command_samples = []
            self.dispatch_delayed = False
            self.measurement_seconds = 0.
            self.dispatch_rejections = []

        async def locate(self):
            if elapsed[0] >= 8:
                raise ReplayDeadline("Tracking did not arrive within the eight-second replay window")
            self.frames += 1
            scanner.last_frame = {"received_monotonic": 100. + elapsed[0],
                "capture_evidence": {"capture_instance": "replay", "generation": 1, "sequence": self.frames}}
            c, s = math.cos(camera_angle[0]), math.sin(camera_angle[0])
            return {"rotation_matrix": [[c, 0, s], [0, 1, 0], [-s, 0, c]], "reference_id": "reference",
                "analysis_width": 960, "validation_matches": 24, "validation_p95_pixels": 1., "inlier_fraction": .8}

        async def _target_measurement(self, target, located):
            # Independent image-space oracle for this ideal camera and world angle.
            error = 560 * math.tan(math.atan2(target[1], target[0]) - camera_angle[0])
            self.measurement_seconds = [.04, .18, .06, .12][self.commands % 4] if trajectory == "variable_delay" else .08
            elapsed[0] += self.measurement_seconds
            return {"center_error_pixels": abs(error), "error_pixels": [error, 0], "analysis_width": 960}

        async def _pulse(self, axis, amount, **kwargs):
            cycle_started = elapsed[0]
            if trajectory.startswith("dispatch_") and not self.dispatch_delayed:
                self.dispatch_delayed = True
                elapsed[0] += {"dispatch_delay": .2, "dispatch_expired": 1.01, "dispatch_small_change": .02}[trajectory]
            try:
                self.dispatch_guard()
            except navigation._TargetDispatchChanged as error:
                self.dispatch_rejections.append(error.details)
                raise
            assert axis == "pan" and abs(amount) <= .6
            assert self.commands < self.maximum_commands
            planned = scanner.checkpoint["navigation_step"]["observed_target_ray"]
            if trajectory == "dispatch_small_change":
                assert abs(560 * (math.tan(target_angle() - camera_angle[0]) -
                    math.tan(math.atan2(planned[1], planned[0]) - camera_angle[0]))) <= 6
            else:
                assert planned == pytest.approx(direction())
            prediction = scanner.checkpoint["navigation_step"]["prediction"]
            if prediction:
                if self.command_samples:
                    previous = self.command_samples[-1]
                    assert prediction["cycle_seconds"] == pytest.approx(
                        previous["time_after"] - previous["time"] + self.measurement_seconds)
                else:
                    # A rejected dispatch can leave measured subject history
                    # before the first physical command, without a motor cycle.
                    assert self.dispatch_rejections and prediction["motion_cycle_seconds"] == 0
                    assert 0 < prediction["cycle_seconds"] <= .1
                    assert prediction["horizon_seconds"] <= 1
            self.command_samples.append({"time": cycle_started, "observed_angle": target_angle(),
                "camera_angle_before": camera_angle[0], "amount": amount,
                "measurement_seconds": self.measurement_seconds, "prediction": prediction})
            camera_angle[0] += .5 * amount
            # The subject keeps moving through actuation and settling.
            elapsed[0] += abs(amount) + ([.1, .45, .05, .2][self.commands % 4] if trajectory == "variable_delay" else .1)
            self.command_samples[-1].update(time_after=elapsed[0], camera_angle_after=camera_angle[0],
                subject_angle_after=target_angle(),
                error_after_pixels=560 * math.tan(target_angle() - camera_angle[0]))
            self.commands += 1
            self.trace.append({"axis": axis, "amount": amount})
            self.last_pulse_stationary = False

    navigator = Navigator()
    options = {"target_observation_provider": observation} if prediction_enabled else {}
    if trajectory == "variable_delay" and prediction_support != "valid":
        with pytest.raises(ReplayDeadline):
            asyncio.run(navigator.aim(direction(), target_provider=direction, **options))
        assert abs(560 * math.tan(target_angle() - camera_angle[0])) > 12
        assert scanner.checkpoint.get("navigation_target_predictions", 0) == 0
        outcome = "rejected_replay_deadline"
    elif velocity == .12 and (trajectory == "constant" or trajectory.startswith("dispatch_")) and prediction_support != "valid":
        # This replay remains a known tracking failure; rejecting it is not mobile acceptance.
        with pytest.raises(PanoramaCaptureError, match="visual_arrival_unconfirmed"):
            asyncio.run(navigator.aim(direction(), target_provider=direction, **options))
        assert abs(560 * math.tan(target_angle() - camera_angle[0])) > 12
        assert scanner.checkpoint["navigation_target_rebases"] > 1
        assert scanner.checkpoint.get("navigation_target_predictions", 0) == 0
        outcome = "rejected_visual_arrival_unconfirmed"
    else:
        result = asyncio.run(navigator.aim(direction(), target_provider=direction, **options))
        assert result["verified"] and result["target_ray"] == pytest.approx(direction())
        assert abs(560 * math.tan(target_angle() - camera_angle[0])) <= 12
        assert 0 < navigator.commands <= 12
        outcome = "synthetic_arrival"
        if velocity == .12 and (trajectory == "constant" or trajectory.startswith("dispatch_")):
            assert scanner.checkpoint.get("navigation_target_predictions", 0) > 0
        if trajectory in ("stop", "reverse"):
            assert elapsed[0] > maneuver_at, "The replay must include the change, not finish before it"
        if trajectory == "reverse" and prediction_support == "valid":
            after_reversal = [sample for sample in navigator.command_samples if sample["time"] > maneuver_at]
            if maneuver_at == .62:
                assert after_reversal, "Preserve the original reversal recovery scenario"
            if after_reversal:
                assert after_reversal[0]["prediction"] is None
            for sample in after_reversal:
                if sample["prediction"]:
                    ray = sample["prediction"]["ray"]
                    assert math.atan2(ray[1], ray[0]) < sample["observed_angle"], "A new forecast must follow the reversed direction"
    assert scanner.checkpoint["navigation_target_rebases"] >= 1
    if trajectory in ("dispatch_delay", "dispatch_expired"):
        assert scanner.checkpoint["navigation_target_replans"] == 1
        rejection, = navigator.dispatch_rejections
        if trajectory == "dispatch_expired":
            assert rejection["reason"] == "frame_expired"
            assert rejection["frame_age_seconds"] > 1
            assert rejection["target_shift_pixels"] is None
        else:
            assert rejection["reason"] == "target_shifted"
            assert 0 <= rejection["frame_age_seconds"] <= 1
            assert rejection["target_shift_pixels"] > 6
        assert navigator.command_samples[0]["time"] > .28, "Reject the first delayed command before dispatch"
    if trajectory == "dispatch_small_change":
        assert scanner.checkpoint.get("navigation_target_replans", 0) == 0
    record_property("tracking_replay", json.dumps({"velocity_radians_per_second": velocity, "trajectory": trajectory,
        "maneuver_at_seconds": maneuver_at,
        "elapsed_seconds": elapsed[0], "commands": navigator.commands,
        "final_error_pixels": abs(560 * math.tan(target_angle() - camera_angle[0])),
        "rebases": scanner.checkpoint["navigation_target_rebases"], "outcome": outcome,
        "prediction_enabled": prediction_enabled, "predictions": scanner.checkpoint.get("navigation_target_predictions", 0),
        "prediction_support": prediction_support,
        "command_samples": navigator.command_samples,
        "physical_tracking_verified": False}))


@pytest.mark.parametrize("invalid", ["pose_quality", "moving", "frame_replaced", "capture_changed", "expired"])
def test_retarget_does_not_reuse_unqualified_or_changed_camera_observation(invalid):
    import time

    class NeedsObservation(Exception):
        pass

    lens = {"width": 960, "height": 540, "fx": 560, "fy": 560, "cx": 479.5, "cy": 269.5}
    reference = {"id": "reference", "rotation_matrix": np.eye(3).tolist()}
    scanner = SimpleNamespace(capabilities={"axes": {"pan": True}}, checkpoint={}, physical_state="stopped",
        last_frame={"capture_evidence": {"capture_instance": "decoder", "generation": 1, "sequence": 1},
            "received_monotonic": time.monotonic()})
    localizer = SimpleNamespace(lens=lens, references=[reference], model={"overlap_links": []}, target_reference=lambda _: reference)
    observed = [[1., 0, 0]]

    class Navigator(VisualNavigator):
        measured = False

        async def locate(self):
            if self.measured:
                raise NeedsObservation()
            return {**reference, "reference_id": "reference", "analysis_width": 960,
                "validation_matches": 2 if invalid == "pose_quality" else 24,
                "validation_p95_pixels": 1., "inlier_fraction": .8}

        async def _target_measurement(self, *args):
            self.measured = True
            observed[0] = [.8, .6, 0]
            if invalid == "moving":
                scanner.physical_state = "moving"
            elif invalid == "frame_replaced":
                scanner.last_frame = dict(scanner.last_frame)
            elif invalid == "capture_changed":
                scanner.last_frame["capture_evidence"]["sequence"] = 2
            elif invalid == "expired":
                scanner.last_frame["received_monotonic"] -= 2
            return {"center_error_pixels": 0}

        async def _renew_localization_frame(self, *args):
            raise NeedsObservation()

        async def _pulse(self, *args, **kwargs):
            pytest.fail("Unqualified camera observation must not drive retargeting")

    navigator = Navigator(scanner, localizer)
    with pytest.raises(NeedsObservation):
        asyncio.run(navigator.aim(observed[0], target_provider=lambda: observed[0]))
    assert scanner.checkpoint.get("navigation_target_rebases", 0) == 0 and navigator.commands == 0


@pytest.mark.parametrize('resume', [False, True])
@pytest.mark.parametrize('outcome', ['stronger', 'weak_again', 'view_changed', 'not_stopped', 'uncertain'])
def test_return_small_observed_probe_has_one_equal_retry_with_shared_budget(monkeypatch, resume, outcome):
    from toposync_ext_cameras import panorama_navigation as navigation
    state = np.array([.2, -26.86])
    entry = {'kind': 'probe', 'axis': 'tilt', 'amount': .08, 'velocity': .1,
        'before_pixels': 30.77, 'after_pixels': 27.48,
        'before_shift': [.2, -26.86], 'after_shift': [.3, -25.51],
        'before_overlap': .945, 'after_overlap': .945, 'before_match_verified': True,
        'verified': True, 'match_verified': True, 'state': 'observed',
        'response_qualified': False, 'reason': 'visual_response_unavailable',
        'modality': 'visual_continuous', 'return_epoch': 'final', 'correction_command_index': 1}
    checkpoint = {}
    if resume:
        state[:] = entry['after_shift']
        checkpoint = {'return_correction_state': 'rejected',
            'return_corrections': [entry], 'return_correction_commands': [entry]}
        if outcome == 'view_changed':
            state[1] -= 5
        if outcome == 'uncertain':
            entry['state'] = 'planned'
    pulses = []
    frame = {'image': np.zeros((1, 1), np.uint8)}

    def match(*args):
        # Match the recorded difference between p95 displacement and median shift.
        pixels = float(np.linalg.norm(state)) + (3.91 if len(pulses) == 0 and not resume else 1.97)
        return {'verified': True, 'overlap': .95, 'displacement': pixels,
                'shift_x': float(state[0]), 'shift_y': float(state[1])}

    async def pulse(axis, direction, amount, **kwargs):
        pulses.append((axis, direction, amount))
        small = (len(pulses) == 1 and not resume) or outcome == 'weak_again'
        state[1] += 1.35 if small else 10
        return {'frame': frame}

    monkeypatch.setattr(navigation, '_match', match)
    scanner = SimpleNamespace(checkpoint=checkpoint, physical_state='unknown' if outcome == 'not_stopped' else 'stopped',
        capabilities={'velocity_supported': True, 'axes': {'tilt': True}}, _pulse=pulse)
    asyncio.run(navigation.correct_reference(scanner, frame['image'], {'frame': frame}))
    if resume and outcome in {'view_changed', 'not_stopped', 'uncertain'}:
        assert not pulses
    elif not resume and outcome == 'not_stopped':
        assert len(pulses) == 1
    elif outcome == 'weak_again':
        assert len(pulses) == (1 if resume else 2)
        assert checkpoint['return_correction_state'] == 'rejected'
        assert all(not row['response_qualified'] for row in checkpoint['return_corrections'])
    else:
        assert pulses[:1 if resume else 2] == [('tilt', 1, .08)] * (1 if resume else 2)
    assert len(checkpoint['return_correction_commands']) <= navigation.MAXIMUM_FINE_CORRECTIONS
    if resume:
        assert checkpoint['return_correction_commands'][0] is entry


@pytest.mark.parametrize('change', [
    {'before_match_verified': False}, {'match_verified': False}, {'state': 'failed'},
    {'velocity': .05}, {'amount': .16}, {'after_overlap': .84}, {'return_epoch': 'other'},
    {'before_shift': [0, -25.5]}, {'after_shift': [0, -30]}, {'after_pixels': 31},
    {'after_shift': [float('nan'), 1]}, {'modality': 'visual_relative'},
])
def test_small_return_probe_rejects_unqualified_or_non_improving_evidence(change):
    from toposync_ext_cameras.panorama_navigation import _small_return_probe
    entry = {'kind': 'probe', 'axis': 'tilt', 'amount': .08, 'velocity': .1,
        'before_pixels': 30.77, 'after_pixels': 27.48,
        'before_shift': [.2, -26.86], 'after_shift': [.3, -25.51],
        'before_overlap': .945, 'after_overlap': .945, 'before_match_verified': True,
        'verified': True, 'match_verified': True, 'state': 'observed',
        'response_qualified': False, 'reason': 'visual_response_unavailable',
        'modality': 'visual_continuous', 'return_epoch': 'final'}
    assert _small_return_probe(entry, 'final')
    assert not _small_return_probe({**entry, **change}, 'final')

@pytest.mark.parametrize('limit', [.6, .9])
@pytest.mark.parametrize('samples', [0, 1, 2])
def test_measured_direction_with_startup_delay_uses_existing_coarse_limit(limit, samples):
    from types import SimpleNamespace
    lens = {'width': 960, 'height': 540, 'fx': 560, 'fy': 560, 'cx': 479.5, 'cy': 269.5}
    reference = {'id': 'reference', 'rotation_matrix': np.eye(3).tolist()}
    scanner = SimpleNamespace(capabilities={'velocity_supported': True, 'axes': {'tilt': True}},
        checkpoint={}, last_frame={'capture_evidence': {}}, physical_state='stopped')
    localizer = SimpleNamespace(lens=lens, references=[reference], model={'overlap_links': []}, target_reference=lambda _: reference)

    class Navigator(VisualNavigator):
        def __init__(self):
            super().__init__(scanner, localizer)
            self.error = np.array([0., -.4])
            self.response['tilt'] = np.array([0., .225])
            self.direction_responses[('tilt', 1)] = (.48, np.array([0., .108]))
            self.stationary_durations[('tilt', 1)] = .12
            self.direction_response_samples[('tilt', 1)] = samples
            self.pulse_limits['tilt'] = limit
            self.pulses = []

        async def locate(self):
            return {'rotation_matrix': np.eye(3).tolist(), 'reference_id': 'reference'}

        def _error(self, *_):
            return self.error.copy()

        async def _target_measurement(self, *_):
            error = np.tan(self.error) * 560
            return {'error_pixels': error.tolist(), 'center_error_pixels': float(np.linalg.norm(error)), 'analysis_width': 960}

        async def _pulse(self, axis, amount):
            self.commands += 1
            self.trace.append({'axis': axis, 'amount': amount})
            self.pulses.append(amount)
            self.error[1] += .3 * max(0, amount - .12)
            self.last_pulse_stationary = False

    navigator = Navigator()
    result = asyncio.run(navigator.aim([1, 0, 0]))
    assert result['measurement']['center_error_pixels'] <= 12
    assert navigator.pulses[0] == (.48 if samples < 2 else limit)
    assert all(0 < amount <= limit for amount in navigator.pulses)
    assert navigator.pulses[-1] <= .48


@pytest.mark.parametrize('stage', ['target_measurement', 'localization_reference_refresh'])
def test_cancelled_navigation_observation_preserves_timing(monkeypatch, stage):
    from toposync_ext_cameras import panorama_navigation as navigation

    async def cancelled(*args, **kwargs):
        raise asyncio.CancelledError()

    scanner = SimpleNamespace(checkpoint={}, _check=lambda: None,
        last_frame={'image': np.zeros((2, 2)), 'received_monotonic': -100},
        _reference_window=cancelled)
    navigator = VisualNavigator(scanner, SimpleNamespace(measure_target=lambda *_: None))
    if stage == 'target_measurement':
        monkeypatch.setattr(navigation.asyncio, 'to_thread', cancelled)
        operation = navigator._target_measurement(np.array([1., 0., 0.]), {})
    else:
        operation = navigator._locate_current()
    with pytest.raises(asyncio.CancelledError):
        asyncio.run(operation)
    record, = scanner.checkpoint['navigation_observation_timings']
    assert record['stage'] == stage
    assert record['completed'] is False
    assert record['elapsed_seconds'] >= 0
    assert record['commands'] == 0


@pytest.mark.parametrize('learned', [False, True])
@pytest.mark.parametrize('change', ['same_probe', 'reverse', 'axis', 'duration', 'near', 'expired', 'coverage', 'unqualified_direction'])
def test_coarse_command_replans_current_target_without_dispatching_changed_command(monkeypatch, change, learned):
    from toposync_ext_cameras import panorama_navigation as navigation

    clock = [100.]
    monkeypatch.setattr(navigation.time, 'monotonic', lambda: clock[0])
    lens = {'width': 960, 'height': 540, 'fx': 560, 'fy': 560, 'cx': 479.5, 'cy': 269.5}
    reference = {'id': 'reference', 'rotation_matrix': np.eye(3).tolist()}
    scanner = SimpleNamespace(capabilities={'axes': {'pan': True, 'tilt': True}, 'velocity_supported': True},
        checkpoint={}, physical_state='stopped', last_frame={'received_monotonic': 100., 'capture_evidence': {'sequence': 1}})
    changed = [False]
    localizer = SimpleNamespace(lens=lens, references=[reference], model={'overlap_links': []},
        target_reference=lambda _: None if changed[0] and change == 'coverage' else reference)
    first = np.array([1., .3, .1]); first /= np.linalg.norm(first)
    latest = np.array({'reverse': [1., -.6, .1], 'axis': [1., .02, .6], 'duration': [1., .15, .1], 'near': [1., .01, .01]}.get(change, [1., .6, .1]))
    latest /= np.linalg.norm(latest)
    target = [first]
    monkeypatch.setattr(navigation, 'reference_probe_direction',
        lambda axis, ray, rotation, observations, **kwargs: None if change == 'unqualified_direction'
        else (1 if ray[1 if axis == 'pan' else 2] > 0 else -1))

    class Dispatched(Exception):
        pass

    class Rejected(Exception):
        pass

    class Navigator(VisualNavigator):
        async def locate(self):
            if changed[0]:
                raise Rejected()
            return {**reference, 'reference_id': 'reference', 'analysis_width': 960,
                'validation_matches': 24, 'validation_p95_pixels': 1., 'inlier_fraction': .8}

        async def _target_measurement(self, ray, located):
            return navigation.localized_axis_measurement(ray, lens, located)

        async def _pulse(self, axis, amount, **options):
            changed[0] = True
            target[0] = latest
            clock[0] += 1.01 if change == 'expired' else .2
            self.dispatch_guard()
            assert axis == 'pan' and amount == (.6 if learned else navigation.DEFAULT_NAVIGATION_PROBE_SECONDS)
            raise Dispatched()

    navigator = Navigator(scanner, localizer)
    if learned:
        navigator.response = {'pan': np.array([-.2, 0.]), 'tilt': np.array([0., -.2])}
    equivalent = change == 'same_probe' or (learned and change == 'unqualified_direction') or (not learned and change == 'duration')
    with pytest.raises(Dispatched if equivalent else Rejected):
        asyncio.run(navigator.aim(first, target_provider=lambda: target[0]))
    if equivalent:
        replan = scanner.checkpoint['navigation_step']['dispatch_replan']
        assert replan['same_command'] and replan['target_shift_pixels'] > 6
        assert replan['target_ray'] == pytest.approx(latest)
        assert scanner.checkpoint.get('navigation_target_replans', 0) == 0
    else:
        assert scanner.checkpoint['navigation_target_replans'] == 1
        assert 'dispatch_replan' not in scanner.checkpoint['navigation_step']


def test_feedback_shortened_pulse_remeasures_latest_target_without_learning_full_pulse_gain():
    import time
    lens = {"width": 960, "height": 540, "fx": 560, "fy": 560, "cx": 479.5, "cy": 269.5}
    reference = {"id": "reference", "rotation_matrix": np.eye(3).tolist()}
    scanner = SimpleNamespace(capabilities={"axes": {"pan": True}}, checkpoint={}, physical_state="stopped",
        last_frame={"received_monotonic": time.monotonic(), "capture_evidence": {}})
    localizer = SimpleNamespace(lens=lens, references=[reference], model={"overlap_links": []},
        target_reference=lambda _: reference)
    current = [np.array([np.cos(.2), np.sin(.2), 0.])]
    samples = []
    class Navigator(VisualNavigator):
        async def locate(self):
            return {**reference, "reference_id": "reference", "analysis_width": 960,
                "validation_matches": 24, "validation_p95_pixels": 1., "inlier_fraction": .8}
        async def _target_measurement(self, target, located):
            samples.append(np.asarray(target).copy())
            return localized_axis_measurement(target, lens, located)
        async def _pulse(self, axis, amount, **kwargs):
            assert self.motion_feedback_target is not None
            assert self.commands == 0
            self.commands += 1
            self.trace.append({})
            current[0] = np.array([1., 0., 0.])
            self.last_pulse_feedback_stop = "visual_feedback_target_reached"
            self.last_pulse_stationary = True  # Must not become an actuator boundary.
    navigator = Navigator(scanner, localizer)
    original_response = np.array([-.5, 0.])
    navigator.response["pan"] = original_response.copy()
    result = asyncio.run(navigator.aim(current[0], target_provider=lambda: current[0]))
    assert result["verified"] and result["target_ray"] == pytest.approx(current[0])
    assert len(samples) == 2 and not np.allclose(samples[0], samples[1])
    assert navigator.response["pan"] == pytest.approx(original_response)
    assert navigator.direction_responses == navigator.stationary_durations == {}
    assert navigator.trace[0]["response_qualified"] is False
    assert navigator.trace[0]["stationary_verified"] is False
    assert navigator.motion_feedback_target is None and navigator.dispatch_guard is None


@pytest.mark.parametrize("case", ["prepared", "missing_reverse", "expired_capacity", "stationary_target", "no_velocity", "expired_at_dispatch",
    "long_static_plan", "uncertain_once", "uncertain_persistent"])
@pytest.mark.parametrize("near", [False, True])
def test_short_moving_acquisition_uses_only_qualified_following_capacity(monkeypatch, case, near):
    import toposync_ext_cameras.panorama_navigation as navigation
    monkeypatch.setattr(navigation.time, "monotonic", lambda: 10.)
    lens = {"width": 960, "height": 540, "fx": 560., "fy": 560., "cx": 479.5, "cy": 269.5}
    reference = {"id": "reference", "rotation_matrix": np.eye(3).tolist()}
    scanner = SimpleNamespace(capabilities={"axes": {"pan": True}, "velocity_supported": case != "no_velocity"},
        checkpoint={}, physical_state="stopped", last_frame={"received_monotonic": 10., "capture_evidence": {}})
    refreshes = []
    async def refresh_stopped_frame():
        assert scanner.physical_state == "stopped" and not refreshes
        refreshes.append(True)
        return scanner.last_frame
    scanner.refresh_stopped_frame = refresh_stopped_frame
    localizer = SimpleNamespace(lens=lens, references=[reference], model={"overlap_links": []},
        target_reference=lambda _: reference, coverage_mask=np.ones((20, 40)))
    motion = navigation.TargetMotion()
    for index in range(3):
        timestamp, angle = 9.2 + index * .4, .18 if case == "stationary_target" else .14 + index * .02
        if case == "long_static_plan": angle += .14
        if near: angle -= .12
        observation = {"scope": ["camera", "source", "job", 1, "artifact", "geometry"],
            "capture_instance": "capture", "generation": 1, "sequence": index + 1, "observed_monotonic": timestamp}
        target = np.array([np.cos(angle), np.sin(angle), 0.])
        motion.observe(observation, target, timestamp)
    class Planned(Exception):
        pass
    class Navigator(VisualNavigator):
        def _predict_target(self, *args):
            if case in {"uncertain_once", "uncertain_persistent"} and (not refreshes or case == "uncertain_persistent"):
                self.target_prediction_uncertain = True
                return None
            return super()._predict_target(*args)
        async def locate(self):
            return {**reference, "reference_id": "reference", "analysis_width": 960,
                "validation_matches": 24, "validation_p95_pixels": 1., "inlier_fraction": .9}
        async def _target_measurement(self, ray, located):
            return localized_axis_measurement(ray, lens, located)
        async def _pulse(self, axis, amount, **options):
            extended = case in {"prepared", "expired_at_dispatch", "long_static_plan", "uncertain_once"}
            assert scanner.checkpoint["navigation_step"]["following_acquisition"] is extended
            assert (amount == pytest.approx(1.2)) if extended else amount < 1
            if extended:
                step = scanner.checkpoint["navigation_step"]
                _, planned = self._correction_plan([axis], np.asarray(step["planning_error_radians"]), False)
                initial_speed = options.get("speed", .1)
                assert 0 < initial_speed <= .1
                if step["fine_control"]:
                    assert near and abs(amount) * initial_speed <= min(abs(planned), 1.2) * .1
                else:
                    assert abs(amount) * initial_speed == pytest.approx(min(abs(planned), 1.2) * .1)
                if initial_speed < .1:
                    assert options["maximum_following_speed"] == .1
            assert self.following_seconds == (6. if extended else None)
            if case == "expired_at_dispatch":
                self.pulse_capacity["pan"]["observed_monotonic"] = -300.
                with pytest.raises(PanoramaCaptureError, match="visual_response_unavailable"):
                    self.dispatch_guard()
            else:
                self.dispatch_guard()
            raise Planned()
    navigator = Navigator(scanner, localizer)
    navigator.response["pan"] = np.array([-.2, 0.])
    navigator.direction_responses = {("pan", 1): (.6, np.array([-.12, 0.])),
        ("pan", -1): (.6, np.array([.12, 0.]))}
    navigator.pulse_limits["pan"] = 1.2
    navigator.pulse_capacity["pan"] = {"limit_seconds": 1.2, "observed_monotonic": -300. if case == "expired_capacity" else 9.,
        "rotation_matrix": np.eye(3), "response": navigator.response["pan"].copy(),
        "pixel_budget": navigator._response_pixel_delta(np.zeros(2), navigator.response["pan"] * 1.2)}
    if case == "missing_reverse": navigator.direction_responses.pop(("pan", -1))
    with pytest.raises(Planned):
        asyncio.run(navigator.aim(target, target_provider=lambda: target,
            target_observation_provider=lambda: observation, target_motion=motion))

    assert len(refreshes) == (1 if case in {"uncertain_once", "uncertain_persistent"} else 0)


@pytest.mark.parametrize("support", ["qualified", "expired", "no_coverage", "insufficient_history"])
def test_prepared_target_age_can_change_initial_acquisition_direction(monkeypatch, support):
    import toposync_ext_cameras.panorama_navigation as navigation
    monkeypatch.setattr(navigation.time, "monotonic", lambda: 10.)
    lens = {"width": 960, "height": 540, "fx": 560., "fy": 560., "cx": 479.5, "cy": 269.5}
    reference = {"id": "reference", "rotation_matrix": np.eye(3).tolist()}
    scanner = SimpleNamespace(capabilities={"axes": {"pan": True}, "velocity_supported": True},
        checkpoint={}, physical_state="stopped", last_frame={"received_monotonic": 10., "capture_evidence": {}})
    localizer = SimpleNamespace(lens=lens, references=[reference], model={"overlap_links": []},
        target_reference=lambda _: reference, coverage_mask=np.ones((20, 40)))
    if support == "no_coverage":
        localizer.coverage_mask[:] = 0
    motion = navigation.TargetMotion()
    for index in range(3):
        timestamp, angle = 8.7 + index * .4, -.11 + index * .04
        observation = {"scope": ["camera", "source", "job", 1, "artifact", "geometry"],
            "capture_instance": "capture", "generation": 1, "sequence": index + 1,
            "observed_monotonic": timestamp}
        target = np.array([np.cos(angle), np.sin(angle), 0.])
        if support != "insufficient_history" or index == 2:
            motion.observe(observation, target, timestamp)
    if support == "expired":
        monkeypatch.setattr(navigation.time, "monotonic", lambda: 10.4)
    class Planned(Exception):
        pass
    class Navigator(VisualNavigator):
        async def locate(self):
            return {**reference, "reference_id": "reference", "analysis_width": 960,
                "validation_matches": 24, "validation_p95_pixels": 1., "inlier_fraction": .9}
        async def _target_measurement(self, ray, located):
            return localized_axis_measurement(ray, lens, located)
        async def _pulse(self, axis, amount, **options):
            prediction = scanner.checkpoint["navigation_step"]["prediction"]
            assert axis == "pan"
            if support == "qualified":
                assert amount > 0, "The observed target has already crossed the old direction"
                assert prediction["observation_age_seconds"] == pytest.approx(.5)
                assert prediction["horizon_seconds"] <= .8
            else:
                assert prediction is None and amount < 0
            raise Planned()
    navigator = Navigator(scanner, localizer)
    navigator.response["pan"] = np.array([-.2, 0.])
    with pytest.raises(Planned):
        asyncio.run(navigator.aim(target, target_provider=lambda: target,
            target_observation_provider=lambda: observation, target_motion=motion))


def test_unqualified_probe_keeps_live_target_guard_until_observation_finishes():
    import time
    lens = {"width": 960, "height": 540, "fx": 560, "fy": 560, "cx": 479.5, "cy": 269.5}
    reference = {"id": "reference", "rotation_matrix": np.eye(3).tolist()}
    scanner = SimpleNamespace(capabilities={"axes": {"pan": True}}, checkpoint={}, physical_state="stopped",
        last_frame={"received_monotonic": time.monotonic(), "capture_evidence": {}})
    localizer = SimpleNamespace(lens=lens, references=[reference], model={"overlap_links": []},
        target_reference=lambda _: reference)
    expired = False
    target = np.array([np.cos(.2), np.sin(.2), 0.])
    def provider():
        if expired:
            raise PanoramaCaptureError("following_observation_expired")
        return target
    class Navigator(VisualNavigator):
        async def locate(self):
            return {**reference, "reference_id": "reference", "analysis_width": 960,
                "validation_matches": 24, "validation_p95_pixels": 1., "inlier_fraction": .8}
        async def _target_measurement(self, ray, located):
            return localized_axis_measurement(ray, lens, located)
        async def _pulse(self, axis, amount, **kwargs):
            nonlocal expired
            assert self.motion_feedback_target is None, "No response exists yet for a probe"
            assert self.observation_guard is not None
            self.observation_guard()
            expired = True
            self.observation_guard()
    navigator = Navigator(scanner, localizer)
    with pytest.raises(PanoramaCaptureError, match="following_observation_expired"):
        asyncio.run(navigator.aim(target, target_provider=provider))
    assert navigator.observation_guard is None and navigator.dispatch_guard is None


@pytest.mark.parametrize("case", ["following", "static", "relative", "probe", "short_pulse", "unknown_direction", "prepared_history"])
def test_following_window_requires_an_existing_overlap_qualified_coarse_correction(case):
    import time
    lens = {"width": 960, "height": 540, "fx": 560, "fy": 560, "cx": 479.5, "cy": 269.5}
    reference = {"id": "reference", "rotation_matrix": np.eye(3).tolist()}
    scanner = SimpleNamespace(capabilities={"axes": {"pan": True}, "velocity_supported": case != "relative"},
        checkpoint={}, physical_state="stopped", last_frame={"received_monotonic": time.monotonic(), "capture_evidence": {}})
    localizer = SimpleNamespace(lens=lens, references=[reference], model={"overlap_links": []}, target_reference=lambda _: reference)
    target = np.array([np.cos(.6), np.sin(.6), 0.])
    target_options = {}
    if case == "prepared_history":
        from toposync_ext_cameras.panorama_target_motion import TargetMotion
        motion = TargetMotion()
        now = time.monotonic()
        for index in range(3):
            timestamp, angle = now - .2 + index * .1, .58 + index * .01
            observation = {"scope": ["camera", "source", "job", 1, "artifact", "geometry"],
                "capture_instance": "capture", "generation": 1, "sequence": index + 1,
                "observed_monotonic": timestamp}
            motion.observe(observation, [np.cos(angle), np.sin(angle), 0.], now)
        localizer.coverage_mask = np.ones((20, 40))
        target_options = {"target_motion": motion, "target_observation_provider": lambda: observation}
    class ReachedPulse(Exception):
        pass
    class Navigator(VisualNavigator):
        async def locate(self):
            return {**reference, "reference_id": "reference", "analysis_width": 960,
                "validation_matches": 24, "validation_p95_pixels": 1., "inlier_fraction": .8}
        async def _target_measurement(self, ray, located):
            return localized_axis_measurement(ray, lens, located)
        async def _pulse(self, axis, amount, **options):
            assert self.following_seconds == (6. if case in {"following", "prepared_history"} else None)
            if case in {"following", "prepared_history"}:
                assert amount == 1.2 and self.motion_prediction is not None
            if case == "prepared_history":
                prediction = self.motion_prediction(await self.locate(), None)
                assert prediction is not None and prediction[0]["sequence"] == 3
                assert len(motion.samples) == 3
            raise ReachedPulse()
    navigator = Navigator(scanner, localizer)
    if case != "probe":
        navigator.response["pan"] = np.array([-.2, 0.])
        navigator.pulse_limits["pan"] = .6 if case == "short_pulse" else 1.2
        if case != "unknown_direction": navigator.direction_responses[("pan", 1)] = (.6, np.array([-.12, 0.]))
    with pytest.raises(ReachedPulse):
        asyncio.run(navigator.aim(target, **({"target_provider": lambda: target} if case != "static" else {}),
                                 **target_options))
    assert navigator.following_seconds is None and navigator.motion_prediction is None


def test_short_home_corrections_preserve_bounded_coarse_capacity():
    """Reproduce a .6 s probe followed by the observed short return corrections."""
    navigator = VisualNavigator(SimpleNamespace(), SimpleNamespace(lens={"fx": 573., "fy": 572., "width": 960}))
    navigator.last_pulse_match = {"verified": True, "support_scope": "distributed_scene", "inliers": 405,
        "overlap": .91, "source_features": 600, "target_features": 590,
        "analysis_size": [960, 540], "displacement": 77.875}
    located = {"rotation_matrix": np.eye(3).tolist()}
    initial = np.array([-.16983251534855937, .002932089205352469])
    navigator._remember_axis_response("pan", .6, initial, located, initial * .6)
    assert navigator.pulse_limits["pan"] == 1.2
    assert navigator.direction_response_samples == {("pan", 1): 1}
    for duration, response, displacement in [
        (-.5557976724075718, [-.13956320588577967, .004338722846112336], 45.),
        (-.15, [-.1565893424897448, .002125883455891403], 15.003625679016114),
    ]:
        navigator.last_pulse_match.update(displacement=displacement, overlap=.97)
        vector = np.array(response)
        navigator._remember_axis_response("pan", duration, vector, located, vector * duration)
        assert 1 <= navigator.pulse_limits["pan"] <= 1.2
        assert navigator._response_pixel_delta(np.zeros(2), vector * navigator.pulse_limits["pan"]) <= (
            navigator._response_pixel_delta(np.zeros(2), initial * 1.2) + 1e-6)
    assert navigator.direction_response_samples == {("pan", 1): 1, ("pan", -1): 2}


@pytest.mark.parametrize("case", ["short_only", "expired", "future", "rotated", "direction",
    "unsupported", "weak_full", "faster", "too_fast", "nan_budget", "nan_response", "compatible"])
def test_coarse_capacity_keeps_its_original_time_view_and_displacement(monkeypatch, case):
    import toposync_ext_cameras.panorama_navigation as module
    clock = [10.]
    monkeypatch.setattr(module.time, "monotonic", lambda: clock[0])
    navigator = VisualNavigator(SimpleNamespace(), SimpleNamespace(lens={"fx": 573., "fy": 572., "width": 960}))
    navigator.last_pulse_match = {"verified": True, "support_scope": "distributed_scene", "inliers": 405,
        "overlap": .91, "source_features": 600, "target_features": 590,
        "analysis_size": [960, 540], "displacement": 60.}
    located = {"rotation_matrix": np.eye(3)}
    response = np.array([-.15, 0.])
    if case != "short_only":
        navigator._remember_axis_response("pan", .6, response, located, response * .6)
        assert navigator.pulse_limits["pan"] == 1.2
    clock[0] = 311. if case == "expired" else 9. if case == "future" else 20.
    if case == "rotated":
        # Small successive corrections must not walk the origin past its 15 degree bound.
        for degrees in (8, 16):
            angle = np.radians(degrees)
            located["rotation_matrix"] = np.array([[np.cos(angle), 0, np.sin(angle)], [0, 1, 0], [-np.sin(angle), 0, np.cos(angle)]])
            navigator._remember_axis_response("pan", -.15, response, located, response * -.15)
    if case == "direction": response = np.array([0., -.15])
    if case == "faster": response *= 1.5
    if case == "too_fast": response *= 3
    if case == "nan_response": response[0] = float("nan")
    if case in {"unsupported", "weak_full"}: navigator.last_pulse_match["support_scope"] = "banded_command_transition"
    if case == "nan_budget": navigator.pulse_capacity["pan"]["pixel_budget"] = float("nan")
    navigator.last_pulse_match["displacement"] = 15.
    navigator.trace.append({})
    duration = .6 if case == "weak_full" else -.15
    navigator._remember_axis_response("pan", duration, response, located, response * duration)
    if case in {"compatible", "faster"}:
        assert navigator.pulse_capacity["pan"]["observed_monotonic"] == 10.
        assert navigator.pulse_capacity["pan"]["rotation_matrix"] == pytest.approx(np.eye(3))
        expected = .8 if case == "faster" else 1.2
        assert navigator.pulse_limits["pan"] == pytest.approx(expected, abs=2e-5)
        assert navigator.trace[-1]["pulse_capacity"]["origin_age_seconds"] == 10.
    else:
        assert navigator.pulse_limits["pan"] == .6
        assert "pan" not in navigator.pulse_capacity
        assert navigator.trace[-1]["pulse_capacity"] is None


@pytest.mark.parametrize("accelerated", [False, True])
def test_extended_history_forecast_requires_agreement_with_recent_velocity(monkeypatch, accelerated):
    import toposync_ext_cameras.panorama_navigation as navigation
    from test_camera_panorama_target_motion import observation, direction
    monkeypatch.setattr(navigation.time, "monotonic", lambda: 101.5)
    motion = navigation.TargetMotion()
    angles = [0., .002, .004, .006, .046, .086] if accelerated else [index * .013 for index in range(6)]
    for index, angle in enumerate(angles):
        motion.observe(observation(index + 1, 100 + index * .2), direction(angle), 100 + index * .2)
    lens = {"width": 960, "height": 540, "fx": 560., "fy": 560., "cx": 479.5, "cy": 269.5}
    reference = {"id": "reference", "rotation_matrix": np.eye(3).tolist()}
    scanner = SimpleNamespace(capabilities={}, checkpoint={})
    localizer = SimpleNamespace(lens=lens, references=[reference], model={"overlap_links": []},
        coverage_mask=np.ones((20, 40)), target_reference=lambda _: reference)
    navigator = navigation.VisualNavigator(scanner, localizer)
    assert motion.predict_rate(101.5) is not None, "Recent derivatives agree even after earlier acceleration"
    located = {**reference, "analysis_width": 960, "validation_p95_pixels": 1.,
        "validation_matches": 24, "inlier_fraction": .9}
    result = navigator._predict_target(motion, located, 12., None)
    assert (result is None) is accelerated
    attempt = scanner.checkpoint["navigation_prediction_attempts"][-1]
    assert attempt["outcome"] == ("velocity_disagreement" if accelerated else "accepted")
    assert (attempt["velocity_disagreement_pixels"] > 6.) is accelerated


@pytest.mark.parametrize('capacity', [.849335, .9627502441406248, 1.2])
@pytest.mark.parametrize('failure', [None, 'expired', 'view_changed', 'one_direction', 'over_budget', 'not_stopped', 'no_capacity'])
def test_longer_response_probe_spends_only_current_bidirectional_capacity(capacity, failure):
    import time
    now = time.monotonic()
    calls = []
    lens = {'width': 960, 'height': 540, 'fx': 560, 'fy': 560, 'cx': 479.5, 'cy': 269.5}
    match = {'verified': True, 'support_scope': 'distributed_scene', 'overlap': .9,
        'analysis_size': [960, 540], 'homography': [[1., 0, -80.], [0, 1., 0], [0, 0, 1.]],
        'inliers': 120, 'source_features': 140, 'target_features': 140, 'displacement': 80.}
    baseline = {'received_monotonic': now}
    async def pulse(axis, sign, duration, **options):
        calls.append((axis, sign, duration, options))
        return {'frame': {'received_monotonic': time.monotonic(), 'capture_evidence': {'sequence': 2}},
            'stable': True, 'match': match}
    scanner = SimpleNamespace(last_frame=baseline, checkpoint={}, _check=lambda: None,
        _persist=AsyncMock(), _pulse=pulse, capabilities={'velocity_supported': True},
        physical_state='moving' if failure == 'not_stopped' else 'stopped')
    navigator = VisualNavigator(scanner, SimpleNamespace(lens=lens))
    navigator.response['pan'] = np.array([-.2, 0.])
    navigator.response_rotations['pan'] = np.eye(3)
    navigator.direction_responses[('pan', 1)] = (.6, np.array([-.12, 0.]))
    if failure != 'one_direction':
        navigator.direction_responses[('pan', -1)] = (.14, np.array([.028, 0.]))
    navigator.pulse_capacity['pan'] = {'limit_seconds': capacity,
        'observed_monotonic': now - (301 if failure == 'expired' else 0),
        'rotation_matrix': np.eye(3), 'response': navigator.response['pan'].copy(),
        'pixel_budget': navigator._response_pixel_delta(np.zeros(2), navigator.response['pan'] * capacity)}
    if failure == 'no_capacity':
        navigator.pulse_capacity.clear()
    rotation = np.diag([-1., 1., -1.]) if failure == 'view_changed' else np.eye(3)
    navigator.locate = AsyncMock(return_value={'rotation_matrix': rotation})
    navigator._error = lambda *_: np.array([-.14, 0.]) if calls else np.zeros(2)
    duration = capacity + .01 if failure == 'over_budget' else capacity
    if failure:
        with pytest.raises(PanoramaCaptureError):
            asyncio.run(navigator.qualify_velocity('pan', 1, .1, duration))
        assert not calls
    else:
        result = asyncio.run(navigator.qualify_velocity('pan', 1, .1, duration))
        assert len(calls) == 1 and calls[0][:3] == ('pan', 1, duration)
        assert calls[0][3]['expected_frame'] is baseline
        assert result['response_qualified'] is True
        assert result['duration_seconds'] == capacity
        assert result['following_pulse_limit_seconds'] == 1.2
        assert navigator.trace[0]['qualified_duration_limit_seconds'] == pytest.approx(capacity)


@pytest.mark.parametrize("sample_count,age,cycle", [(2, 0., None), (6, .2, None), (6, 1.1, None), (6, .2, 1.)])
def test_prediction_diagnostic_replays_original_inputs_and_stays_bounded(monkeypatch, sample_count, age, cycle):
    import json
    import toposync_ext_cameras.panorama_navigation as navigation
    from test_camera_panorama_target_motion import observation, direction
    motion = navigation.TargetMotion()
    for index in range(sample_count):
        timestamp = 100 + index * .2
        motion.observe(observation(index + 1, timestamp), direction(index * .013), timestamp)
    now = timestamp + age
    monkeypatch.setattr(navigation.time, "monotonic", lambda: now)
    scanner = SimpleNamespace(checkpoint={})
    # Prediction is captured before optical checks; this localizer deliberately has no coverage.
    navigator = navigation.VisualNavigator(scanner, SimpleNamespace())
    for _ in range(20):
        assert navigator._predict_target(motion, {}, 12., cycle) is None
    records = scanner.checkpoint["navigation_prediction_attempts"]
    assert len(records) == 16
    saved = json.loads(json.dumps(records[-1], allow_nan=False))
    reconstructed = navigation.TargetMotion()
    scope, capture, generation = saved["identity"]
    for sequence, received, ray in saved["samples"]:
        reconstructed.observe({"scope": scope, "capture_instance": capture, "generation": generation,
            "sequence": sequence, "observed_monotonic": received}, ray, received)
    replay = (reconstructed.predict_rate(saved["observed_monotonic"]) if cycle is None
        else reconstructed.predict(saved["observed_monotonic"], saved["requested_cycle_seconds"]))
    assert replay == saved["candidate"]
    assert saved["outcome"] == ("coverage_unavailable" if replay else "motion_prediction_unavailable")
    motion.samples[-1][2][:] = 0
    motion.observe(None, None, now)
    assert json.loads(json.dumps(records[-1], allow_nan=False)) == saved


@pytest.mark.parametrize("failure", [None, "cancel", "unconfirmed", "precondition"])
@pytest.mark.parametrize("step", [{}, {"kind": "velocity_qualification"}, {"command": 99}])
def test_navigation_attempt_keeps_only_its_own_movement_receipt(failure, step):
    import time
    def previous_guard():
        return None
    camera = SimpleNamespace(dispatch_guard=previous_guard)
    evidence = {"command_outcome": "unconfirmed" if failure == "unconfirmed" else "accepted",
                "command_receipt": {"command_id": "current"}, "stop_command_accepted": True}
    async def pulse(*args, **options):
        if failure == "precondition":
            raise PanoramaCaptureError("correction_precondition_changed")
        scanner.last_movement_observation = evidence
        if failure == "cancel":
            raise asyncio.CancelledError()
        if failure == "unconfirmed":
            raise PanoramaCaptureError("movement_unconfirmed")
        return {"frame": {"received_monotonic": time.monotonic()}, "stable": True}
    scanner = SimpleNamespace(camera=camera, last_frame={"received_monotonic": time.monotonic()},
        checkpoint={"navigation_step": step}, _check=lambda: None, _persist=AsyncMock(), _pulse=pulse,
        last_movement_observation={"command_receipt": {"command_id": "previous"}},
        capabilities={"velocity_supported": True}, physical_state="stopped")
    navigator = VisualNavigator(scanner, None)
    navigator.commands = 7
    navigator.dispatch_guard = lambda: None
    if failure:
        with pytest.raises(asyncio.CancelledError if failure == "cancel" else PanoramaCaptureError):
            asyncio.run(navigator._pulse("pan", .12))
    else:
        asyncio.run(navigator._pulse("pan", .12))
    assert camera.dispatch_guard is previous_guard
    record = navigator.trace[-1]
    assert record["command"] == navigator.commands == 8
    assert scanner.checkpoint["navigation_commands"][-1]["command"] == 8
    if failure == "precondition":
        assert "movement_observation" not in record
    else:
        assert record["movement_observation"] == evidence
        evidence["command_receipt"]["command_id"] = "mutated"
        assert record["movement_observation"]["command_receipt"]["command_id"] == "current"
    assert "response_after" not in record
    assert record.get("response_qualified") is not True


@pytest.mark.parametrize("axis,sign", [("pan", 1), ("pan", -1), ("tilt", 1), ("tilt", -1)])
def test_fine_navigation_does_not_triple_a_weak_first_response_after_reversal(axis, sign):
    """Trial72: 50 ms moved 2.76 px; the following 150 ms moved 51.67 px."""
    lens = {"width": 960, "height": 540, "fx": 2179.218432536224 / 3,
            "fy": 2148.327463441486 / 3, "cx": 479.5, "cy": 269.5}
    reference = {"id": "reference", "rotation_matrix": np.eye(3).tolist()}
    scanner = SimpleNamespace(capabilities={"velocity_supported": True, "axes": {axis: True}},
        checkpoint={}, last_frame={"capture_evidence": {}})
    localizer = SimpleNamespace(lens=lens, references=[reference], model={"overlap_links": []},
        target_reference=lambda _: reference)
    error = np.array([.029436362497857454, .00015106761033025138]) * sign
    weak_response = np.array([-.06162258681521225, -.04486083220707698])
    following_response = np.array([-.4739751557019525, -.005067587597648854])
    if axis == "tilt":
        error, weak_response, following_response = error[::-1], weak_response[::-1], following_response[::-1]

    class Navigator(VisualNavigator):
        async def locate(self):
            return {**reference, "reference_id": "reference"}

        def _error(self, *_):
            return self.error.copy()

        async def _target_measurement(self, *_):
            pixels = np.tan(self.error) * [lens["fx"], lens["fy"]]
            return {"error_pixels": pixels.tolist(), "center_error_pixels": float(np.linalg.norm(pixels)), "analysis_width": 960}

        async def _pulse(self, selected_axis, amount, *, speed=.1):
            assert selected_axis == axis and speed == .1
            assert amount == pytest.approx(sign * .05), "One weak response must not authorize a longer fine pulse"
            self.commands += 1
            self.trace.append({**scanner.checkpoint["navigation_step"], "state": "observed"})
            self.error += following_response * amount

    navigator = Navigator(scanner, localizer)
    navigator.error = error
    navigator.response[axis] = weak_response
    navigator.direction_responses[(axis, sign)] = (.05, weak_response * sign * .05)
    navigator.direction_response_samples[(axis, sign)] = 1
    result = asyncio.run(navigator.aim([1, 0, 0]))
    assert result["verified"] and result["measurement"]["center_error_pixels"] <= 12
    assert navigator.commands == 1


@pytest.mark.parametrize("axis,sign", [("pan", 1), ("pan", -1), ("tilt", 1), ("tilt", -1)])
def test_navigation_does_not_extrapolate_first_response_after_stationary_reversal(axis, sign):
    lens = {"width": 960, "height": 540, "fx": 560, "fy": 560, "cx": 479.5, "cy": 269.5}
    reference = {"id": "reference", "rotation_matrix": np.eye(3).tolist()}
    scanner = SimpleNamespace(capabilities={"velocity_supported": True, "axes": {axis: True}},
        checkpoint={}, last_frame={"capture_evidence": {}})
    localizer = SimpleNamespace(lens=lens, references=[reference], model={"overlap_links": []},
        target_reference=lambda _: reference)
    error = np.array([.005959300638498024, .0247567454258917])
    delta = np.array([-.000039765915191275, -.00735432896481806])
    if axis == "pan":
        error, delta = error[::-1], delta[::-1]
    class Planned(Exception):
        pass
    class Navigator(VisualNavigator):
        async def locate(self):
            return {**reference, "reference_id": "reference"}
        def _error(self, *_):
            return error.copy()
        async def _target_measurement(self, *_):
            pixels = np.tan(error) * 560
            return {"error_pixels": pixels.tolist(), "center_error_pixels": float(np.linalg.norm(pixels)),
                "analysis_width": 960}
        async def _pulse(self, selected_axis, amount, **kwargs):
            assert selected_axis == axis
            assert amount == pytest.approx(sign * .3)
            raise Planned()
    navigator = Navigator(scanner, localizer)
    navigator.response[axis] = delta / (sign * .3)
    navigator.direction_responses[(axis, sign)] = (.3, delta)
    navigator.stationary_durations[(axis, sign)] = .15
    with pytest.raises(Planned):
        asyncio.run(navigator.aim([1, 0, 0]))


@pytest.mark.parametrize("case", ["ready", "deferred", "expired", "view_changed", "one_direction", "insufficient", "moving", "failed_probe", "moving_target"])
def test_return_aim_probes_once_at_current_capacity_then_reobserves_arrival(monkeypatch, case):
    import toposync_ext_cameras.panorama_navigation as navigation
    monkeypatch.setattr(navigation.time, "monotonic", lambda: 10.)
    lens = {"width": 960, "height": 540, "fx": 560., "fy": 560., "cx": 479.5, "cy": 269.5}
    reference = {"id": "reference", "rotation_matrix": np.eye(3).tolist()}
    scanner = SimpleNamespace(capabilities={"velocity_supported": True, "axes": {"pan": True}},
        checkpoint={}, last_frame={"capture_evidence": {}}, physical_state="moving" if case == "moving" else "stopped")
    localizer = SimpleNamespace(lens=lens, references=[reference], model={"overlap_links": []}, target_reference=lambda _: reference)
    pulses, probes, measurements = [], [], []
    probe = {"axis": "pan", "direction": 1, "speed": .1, "duration_seconds": 1.}

    class Navigator(VisualNavigator):
        async def locate(self):
            return {**reference, "reference_id": "reference"}

        def _error(self, *_):
            return self.error.copy()

        async def _target_measurement(self, *_):
            measurements.append((len(probes), self.error.copy()))
            pixels = np.tan(self.error) * 560
            return {"error_pixels": pixels.tolist(), "center_error_pixels": float(np.linalg.norm(pixels)), "analysis_width": 960}

        async def _pulse(self, axis, amount, **kwargs):
            assert scanner.physical_state == "stopped"
            self.commands += 1
            assert self.commands <= self.maximum_commands
            self.trace.append({"axis": axis, "amount": amount})
            pulses.append((len(probes), amount))
            self.error += np.array([-.2, 0.]) * amount
            self.last_pulse_stationary = False
            self.last_pulse_match = {"verified": True, "support_scope": "distributed_scene", "inliers": 405,
                "overlap": .98, "source_features": 600, "target_features": 590,
                "analysis_size": [960, 540], "displacement": max(3., abs(amount) * 112)}

        async def qualify_velocity(self, **values):
            assert values == probe and not probes
            assert scanner.physical_state == "stopped"
            assert self._bidirectional_response_qualified("pan")
            assert self._retained_pulse_limit("pan", await self.locate()) >= 1.
            probes.append(self.commands)
            if case == "failed_probe":
                raise PanoramaCaptureError("visual_response_unavailable")
            self.commands += 1
            # A successful probe is not arrival: the original destination must be reacquired.
            self.error = np.array([-.08, 0.])
            return {**probe, "response_qualified": True}

    navigator = Navigator(scanner, localizer, maximum_commands=8)
    navigator.error = np.array([-.1 if case == "deferred" else 0., 0.])
    navigator.response["pan"] = np.array([-.2, 0.])
    navigator.direction_responses = {("pan", 1): (.6, np.array([-.12, 0.])), ("pan", -1): (.6, np.array([.12, 0.]))}
    if case in {"deferred", "one_direction"}:
        navigator.direction_responses.pop(("pan", -1))
    navigator.pulse_capacity["pan"] = {"limit_seconds": .8 if case == "insufficient" else 1.2,
        "observed_monotonic": -301. if case == "expired" else 9.,
        "rotation_matrix": np.diag([-1., 1., -1.]) if case == "view_changed" else np.eye(3),
        "response": navigator.response["pan"].copy(), "pixel_budget": 150.}
    navigator.pulse_limits["pan"] = 1.2
    options = {"target_provider": lambda: [1, 0, 0]} if case == "moving_target" else {}
    if case in {"ready", "deferred"}:
        result = asyncio.run(navigator.aim([1, 0, 0], velocity_probe=probe, **options))
        assert len(probes) == 1 and probes[0] == (1 if case == "deferred" else 0)
        assert pulses[-1][0] == 1 and measurements[-1][0] == 1
        assert result["measurement"]["center_error_pixels"] <= 12
        assert result["velocity_probe"] == {**probe, "response_qualified": True}
        assert result["commands"] == len(pulses) + 1
    else:
        with pytest.raises(PanoramaCaptureError):
            asyncio.run(navigator.aim([1, 0, 0], velocity_probe=probe, **options))
        assert not pulses
        assert len(probes) == (1 if case == "failed_probe" else 0)


@pytest.mark.parametrize("failure", ["expires_before_probe", "budget"])
def test_probe_during_aim_rechecks_capacity_and_spends_same_command_budget(monkeypatch, failure):
    import toposync_ext_cameras.panorama_navigation as navigation
    clock = [10.]
    monkeypatch.setattr(navigation.time, "monotonic", lambda: clock[0])
    lens = {"width": 960, "height": 540, "fx": 560., "fy": 560., "cx": 479.5, "cy": 269.5}
    reference = {"id": "reference", "rotation_matrix": np.eye(3).tolist()}
    scanner = SimpleNamespace(checkpoint={}, last_frame={"received_monotonic": 10.}, physical_state="stopped", _pulse=AsyncMock())
    navigator = VisualNavigator(scanner, SimpleNamespace(lens=lens, references=[reference], model={"overlap_links": []}, target_reference=lambda _: reference))
    navigator.response["pan"] = np.array([-.2, 0.])
    navigator.direction_responses = {("pan", 1): (.6, np.array([-.12, 0.])), ("pan", -1): (.6, np.array([.12, 0.]))}
    navigator.pulse_capacity["pan"] = {"limit_seconds": 1.2, "observed_monotonic": 10.,
        "rotation_matrix": np.eye(3), "response": navigator.response["pan"].copy(), "pixel_budget": 150.}
    async def locate():
        if failure == "expires_before_probe" and navigator.locate.await_count == 3:
            clock[0] += 301.
        return {**reference, "reference_id": "reference"}
    navigator.locate = AsyncMock(side_effect=locate)
    if failure == "budget":
        navigator.commands = navigator.maximum_commands
    expected = "visual_response_unavailable" if failure == "expires_before_probe" else "visual_navigation_budget_exhausted"
    with pytest.raises(PanoramaCaptureError, match=expected):
        asyncio.run(navigator.aim([1, 0, 0], velocity_probe={"axis": "pan", "direction": 1, "speed": .1, "duration_seconds": 1.}))
    scanner._pulse.assert_not_awaited()
    assert not navigator.trace


@pytest.mark.parametrize("failure", [False, True])
def test_campaign_reservation_precedes_navigation_transport_and_cannot_be_refunded(failure):
    import time
    remaining = [1]
    calls = []
    frame = {"received_monotonic": time.monotonic()}
    def reserve():
        if remaining[0] == 0:
            return None
        remaining[0] -= 1
        calls.append("reserved")
        return {"command": 1}
    async def pulse(*args, **kwargs):
        calls.append("transport")
        if failure:
            raise RuntimeError("uncertain transport")
        return {"frame": frame, "stable": True, "match": {}}
    scanner = SimpleNamespace(last_frame=frame, checkpoint={}, _check=lambda: None,
        _persist=AsyncMock(), _pulse=pulse, capabilities={"velocity_supported": True}, physical_state="stopped")
    navigator = VisualNavigator(scanner, None)
    navigator.command_reservation = reserve
    if failure:
        with pytest.raises(RuntimeError, match="uncertain transport"):
            asyncio.run(navigator._pulse("pan", .1))
    else:
        asyncio.run(navigator._pulse("pan", .1))
    assert calls == ["reserved", "transport"]
    assert navigator.trace[0]["campaign_budget"] == {"command": 1}
    second = VisualNavigator(scanner, None)
    second.command_reservation = reserve
    with pytest.raises(PanoramaCaptureError, match="visual_navigation_budget_exhausted"):
        asyncio.run(second._pulse("pan", .1))
    assert calls == ["reserved", "transport"] and second.commands == 0


def _initial_fine_return_plant(monkeypatch, initial=(4., 0.), behavior="proportional"):
    from toposync_ext_cameras import panorama_navigation as navigation
    state, calls = np.array(initial, dtype=float), []
    frame = {"image": np.zeros((1, 1), np.uint8)}
    scanner = SimpleNamespace(checkpoint={}, physical_state="stopped", capabilities={
        "velocity_supported": True, "axes": {"pan": True, "tilt": True},
        "defaults": {"continuous": "normalized"}, "spaces": {"continuous": [{
            "uri": "normalized", "normalized": True,
            "x": {"min": -1., "max": 1.}, "y": {"min": -1., "max": 1.},
        }]},
    })

    def match(*_):
        if behavior == "ambiguous_before" or behavior == "ambiguous_after" and calls:
            return {"verified": False, "code": "correspondences_not_distributed"}
        return {"verified": True, "overlap": .99, "displacement": float(np.linalg.norm(state)),
                "shift_x": state[0], "shift_y": state[1]}

    async def pulse(axis, direction, duration, **options):
        speed = options.get("speed", .1)
        entry = scanner.checkpoint["return_correction_commands"][-1]
        assert entry["state"] == "planned"
        calls.append((axis, direction, duration, speed))
        before = state.copy()
        if behavior != "startup_delay":
            effective_speed = .1 if behavior == "quantized" else speed
            gain = 40 if behavior == "weak" else -160 if behavior == "reversed" else 160
            state[0 if axis == "pan" else 1] -= gain * direction * duration * effective_speed / .1
        if behavior == "stop_unknown":
            scanner.physical_state = "unknown"
        return {"frame": frame, "stationary": bool(np.array_equal(state, before)),
                "match": {"verified": True, "overlap": .99,
                          "displacement": float(np.linalg.norm(state - before)),
                          "shift_x": state[0] - before[0], "shift_y": state[1] - before[1]}}

    scanner._pulse = pulse
    monkeypatch.setattr(navigation, "_match", match)
    return scanner, frame, state, calls


@pytest.mark.parametrize("behavior, initial", [("proportional", (4., 0.)), ("weak", (3.7, 0.))])
def test_first_small_return_probe_observes_arrival_without_promoting_lower_velocity_gain(monkeypatch, behavior, initial):
    from toposync_ext_cameras import panorama_navigation as navigation
    scanner, frame, state, calls = _initial_fine_return_plant(monkeypatch, initial, behavior)
    asyncio.run(navigation.correct_reference(scanner, frame["image"], {"frame": frame}))
    assert calls == [("pan", 1, .08, .025)]
    assert np.linalg.norm(state) <= 3
    entry = scanner.checkpoint["return_corrections"][0]
    assert entry["initial_fine_probe"] is True and entry["arrival_verified"] is True
    assert entry["response_qualified"] is False and "response_vector" not in entry
    assert entry["expected_shift_delta"] is None
    assert scanner.checkpoint["return_correction_state"] == "complete"


@pytest.mark.parametrize("behavior, reason", [
    ("quantized", "visual_error_increased"),
    ("reversed", "visual_error_increased"),
    ("startup_delay", "visual_response_unavailable"),
    ("ambiguous_after", "correspondences_not_distributed"),
    ("stop_unknown", "stop_unconfirmed"),
])
def test_first_small_return_probe_rejects_unqualified_plant_and_cannot_repeat(monkeypatch, behavior, reason):
    from toposync_ext_cameras import panorama_navigation as navigation
    from copy import deepcopy
    scanner, frame, _, calls = _initial_fine_return_plant(monkeypatch, behavior=behavior)
    asyncio.run(navigation.correct_reference(scanner, frame["image"], {"frame": frame}))
    assert calls == [("pan", 1, .08, .025)]
    entry = scanner.checkpoint["return_corrections"][0]
    assert entry["reason"] == reason and entry["response_qualified"] is False
    assert "next_probe_seconds" not in entry and "response_vector" not in entry
    assert scanner.checkpoint["return_correction_state"] == "rejected"
    ledger = deepcopy(scanner.checkpoint["return_correction_commands"])
    scanner.checkpoint = deepcopy(scanner.checkpoint)
    asyncio.run(navigation.correct_reference(scanner, frame["image"], {"frame": frame}))
    assert len(calls) == 1
    assert scanner.checkpoint["return_correction_commands"] == ledger
    assert scanner.checkpoint["return_correction_state"] != "complete"


def test_first_small_return_probe_does_not_reuse_a_lower_velocity_model_for_remaining_axis(monkeypatch):
    from toposync_ext_cameras import panorama_navigation as navigation
    scanner, frame, state, calls = _initial_fine_return_plant(monkeypatch, (3.5, 3.5))
    asyncio.run(navigation.correct_reference(scanner, frame["image"], {"frame": frame}))
    assert calls == [("pan", 1, .08, .025)]
    assert 3 < np.linalg.norm(state) < np.linalg.norm([3.5, 3.5])
    entry = scanner.checkpoint["return_corrections"][0]
    assert entry["reason"] == "visual_control_resolution_unverified"
    assert entry["response_qualified"] is False and "response_vector" not in entry


@pytest.mark.parametrize("space_case, expected_speed", [
    ("missing", .1), ("wrong_default", .1), ("not_normalized", .1),
    ("ambiguous", .1), ("out_of_bounds", .1), ("only_middle_speed", .05),
])
def test_first_small_return_probe_uses_only_an_exact_advertised_velocity(monkeypatch, space_case, expected_speed):
    from toposync_ext_cameras import panorama_navigation as navigation
    scanner, frame, _, calls = _initial_fine_return_plant(monkeypatch)
    spaces = scanner.capabilities["spaces"]["continuous"]
    if space_case == "missing":
        scanner.capabilities.pop("spaces")
    elif space_case == "wrong_default":
        scanner.capabilities["defaults"]["continuous"] = "other"
    elif space_case == "not_normalized":
        spaces[0]["normalized"] = False
    elif space_case == "ambiguous":
        spaces.append(dict(spaces[0]))
    else:
        spaces[0]["x"]["min"] = .075 if space_case == "out_of_bounds" else .04
    asyncio.run(navigation.correct_reference(scanner, frame["image"], {"frame": frame}))
    assert calls[0] == ("pan", 1, .08, expected_speed)
    assert all(duration >= .05 for _, _, duration, _ in calls)


@pytest.mark.parametrize("initial, behavior, expected_speed", [
    ((3., 0.), "proportional", None), ((4., 0.), "ambiguous_before", None),
    ((6., 0.), "proportional", .025), ((8.62, 0.), "proportional", .025),
    ((0., -8.62), "reversed", .025), ((12., 0.), "proportional", .025),
    ((12.01, 0.), "proportional", .1),
])
def test_first_return_probe_preserves_useful_framing_and_distant_policy(monkeypatch, initial, behavior, expected_speed):
    from toposync_ext_cameras import panorama_navigation as navigation
    scanner, frame, state, calls = _initial_fine_return_plant(monkeypatch, initial, behavior)
    asyncio.run(navigation.correct_reference(scanner, frame["image"], {"frame": frame}))
    if expected_speed is None:
        assert calls == []
    else:
        assert calls[0][3] == expected_speed
        if expected_speed == .025:
            assert np.linalg.norm(state) < np.linalg.norm(initial)
            assert scanner.checkpoint["return_corrections"][0]["expected_shift_delta"] is None
    assert len(calls) <= navigation.MAXIMUM_FINE_CORRECTIONS


@pytest.mark.parametrize("fine_velocity", [True, False])
def test_return_does_not_trust_one_weak_response_after_reversal(monkeypatch, fine_velocity):
    from toposync_ext_cameras import panorama_navigation as navigation
    state = [31.]
    calls = []
    frame = {"image": np.zeros((1, 1), np.uint8)}

    def match(*_):
        return {"verified": True, "overlap": 1., "displacement": abs(state[0]),
                "shift_x": state[0], "shift_y": 0.}

    async def pulse(axis, direction, duration, **options):
        speed = options.get("speed", .1)
        calls.append((direction, duration, speed))
        # The first reversed pulse loses travel; following pulses recover the normal gain.
        gain = 62.5 if len(calls) == 2 else 80 if speed == .025 else 500
        state[0] -= direction * duration * gain
        return {"frame": frame}

    capabilities = {"velocity_supported": True, "axes": {"pan": True}}
    if fine_velocity:
        capabilities.update(defaults={"continuous": "normalized"}, spaces={"continuous": [
            {"uri": "normalized", "normalized": True, "x": {"min": -1., "max": 1.}, "y": {"min": -1., "max": 1.}},
        ]})
    scanner = SimpleNamespace(checkpoint={}, physical_state="stopped", capabilities=capabilities, _pulse=pulse)
    monkeypatch.setattr(navigation, "_match", match)
    asyncio.run(navigation.correct_reference(scanner, frame["image"], {"frame": frame}))
    assert calls[:2] == [(1, .08, .1), (-1, .08, .1)]
    if fine_velocity:
        assert calls[2:] == [(-1, .05, .025)]
        assert abs(state[0]) <= 3
        assert scanner.checkpoint["return_correction_state"] == "complete"
        assert scanner.checkpoint["return_corrections"][-1]["expected_shift_delta"] is None
    else:
        assert len(calls) == 2
        assert scanner.checkpoint["return_corrections"][-1]["reason"] == "visual_control_resolution_unverified"


def test_return_reuses_only_the_measured_gain_at_the_new_velocity(monkeypatch):
    from toposync_ext_cameras import panorama_navigation as navigation
    state = [31.]
    calls = []
    frame = {"image": np.zeros((1, 1), np.uint8)}
    def match(*_):
        return {"verified": True, "overlap": 1., "displacement": abs(state[0]),
                "shift_x": state[0], "shift_y": 0.}
    async def pulse(axis, sign, duration, **options):
        speed = options.get("speed", .1)
        calls.append((speed, duration))
        # The measured fine gain is deliberately not one quarter of the default gain.
        state[0] -= sign * duration * (325 if speed == .1 else 45)
        return {"frame": frame}
    monkeypatch.setattr(navigation, "_match", match)
    scanner = SimpleNamespace(checkpoint={}, physical_state="stopped", _pulse=pulse, capabilities={
        "velocity_supported": True, "axes": {"pan": True},
        "defaults": {"continuous": "normalized"},
        "spaces": {"continuous": [{"uri": "normalized", "normalized": True,
            "x": {"min": -1., "max": 1.}, "y": {"min": -1., "max": 1.}}]},
    })
    asyncio.run(navigation.correct_reference(scanner, frame["image"], {"frame": frame}, maximum_error_pixels=1))
    assert calls == [(.1, .08), (.025, .05), (.025, .05)]
    assert abs(state[0]) <= 1
    trace = scanner.checkpoint["return_corrections"]
    assert trace[1]["expected_shift_delta"] is None
    assert trace[1]["response_vector"] == pytest.approx([-45., 0.])
    assert trace[2]["expected_shift_delta"] == pytest.approx([-2.25, 0.])
    assert trace[2]["prediction_basis"] == "measured_velocity"
    assert trace[2]["qualified_response_samples"] == 1
    assert navigation._qualified_response_counts(trace, return_epoch="final")["pan"] == 2


@pytest.mark.parametrize("stationary_probes,failure", [
    (0, None), (1, None), (2, None), (3, "exhausted"),
    (0, "weak"), (0, "unknown_stop"), (0, "transport"), (0, "cancelled"), (0, "no_probe"),
])
def test_aim_identifies_fine_speed_before_using_its_independent_gain(stationary_probes, failure):
    lens = {"width": 960, "height": 540, "fx": 560, "fy": 560, "cx": 479.5, "cy": 269.5}
    reference = {"id": "reference", "rotation_matrix": np.eye(3).tolist()}
    scanner = SimpleNamespace(checkpoint={}, physical_state="stopped", last_frame={"capture_evidence": {}}, capabilities={
        "velocity_supported": True, "axes": {"pan": True},
        "defaults": {"continuous": "normalized"},
        "spaces": {"continuous": [{"uri": "normalized", "normalized": True,
            "x": {"min": -1., "max": 1.}, "y": {"min": -1., "max": 1.}}]},
    })
    localizer = SimpleNamespace(lens=lens, references=[reference], model={"overlap_links": []}, target_reference=lambda _: reference)
    class Navigator(VisualNavigator):
        def __init__(self):
            super().__init__(scanner, localizer)
            self.error = np.array([.02, 0.])
            self.response = {"pan": np.array([-.6, 0.])}
            self.actions = []
            self.durations = []
            if failure == "no_probe":
                self.trace.append({"stationary_verified": True, "failure_code": "visual_response_unavailable"})
        async def locate(self):
            return {**reference, "reference_id": "reference"}
        def _error(self, *_):
            return self.error.copy()
        async def _target_measurement(self, *_):
            pixels = np.tan(self.error) * 560
            return {"error_pixels": pixels.tolist(), "center_error_pixels": float(np.linalg.norm(pixels)), "analysis_width": 960}
        async def qualify_velocity(self, axis, direction, speed, duration_seconds):
            self.actions.append("measure")
            self.durations.append(duration_seconds)
            assert (axis, direction, speed) == ("pan", 1, .025)
            self.commands += 1
            if failure == "no_probe":
                raise PanoramaCaptureError("visual_response_unavailable")
            self.trace.append({"kind": "velocity_qualification", "stationary_verified": failure != "weak",
                               "failure_code": "visual_response_unavailable"})
            if failure == "cancelled":
                raise asyncio.CancelledError()
            if failure == "unknown_stop":
                scanner.physical_state = "stop_unconfirmed"
            if len(self.durations) <= stationary_probes or failure:
                raise PanoramaCaptureError("camera_request_failed" if failure == "transport" else "visual_response_unavailable")
            self.error[0] -= .08 * .08
            return {"response": [-.08, 0.]}
        async def _pulse(self, axis, amount, *, speed=.1):
            assert self.actions == ["measure"] * (stationary_probes + 1)
            self.actions.append("correct")
            assert speed == .025
            self.commands += 1
            self.trace.append({"axis": axis, "amount": amount, "speed": speed})
            self.error[0] -= .08 * amount
    navigator = Navigator()
    if failure:
        with pytest.raises(asyncio.CancelledError if failure == "cancelled" else PanoramaCaptureError):
            asyncio.run(navigator.aim([1, 0, 0], maximum_error_pixels=3))
        assert navigator.durations == ([.12, .24, .48] if failure == "exhausted" else [.12])
        assert "correct" not in navigator.actions
        return
    result = asyncio.run(navigator.aim([1, 0, 0], maximum_error_pixels=3))
    assert result["verified"] and result["measurement"]["center_error_pixels"] <= 3
    assert navigator.actions == ["measure"] * (stationary_probes + 1) + ["correct"]
    assert navigator.durations == [.12, .24, .48][:stationary_probes + 1]
    np.testing.assert_array_equal(navigator.response["pan"], [-.6, 0.])
    assert navigator.trace[-1]["response_ratio"] == pytest.approx(1.)


@pytest.mark.parametrize("persistent_expiry", [False, True])
def test_velocity_qualification_renews_expired_pretransport_frame_without_double_dispatch(monkeypatch, persistent_expiry):
    import toposync_ext_cameras.panorama_navigation as navigation
    clock = [100.]
    monkeypatch.setattr(navigation.time, "monotonic", lambda: clock[0])
    lens = {"width": 960, "height": 540, "fx": 560, "fy": 560, "cx": 479.5, "cy": 269.5, "distortion": []}
    baseline = {"received_monotonic": 99.3, "capture_evidence": {"sequence": 1}}
    refreshed = {"received_monotonic": 102., "capture_evidence": {"sequence": 2}}
    observed = {"received_monotonic": 102., "capture_evidence": {"sequence": 3}}
    match = {"verified": True, "support_scope": "distributed_scene", "overlap": .9,
        "analysis_size": [960, 540], "homography": [[1., 0, 4.], [0, 1., 0], [0, 0, 1.]]}
    async def persist():
        clock[0] += 2 if persistent_expiry or scanner.last_frame is baseline else 0
    scanner = SimpleNamespace(last_frame=baseline, checkpoint={}, _check=lambda: None,
        _persist=persist, _pulse=AsyncMock(return_value={"frame": observed, "stable": True, "stationary": False, "match": match}),
        capabilities={"velocity_supported": True}, physical_state="stopped")
    navigator = VisualNavigator(scanner, SimpleNamespace(lens=lens))
    navigator.locate = AsyncMock(return_value={"rotation_matrix": np.eye(3)})
    navigator._renew_localization_frame = AsyncMock(return_value=refreshed)
    navigator._error = lambda *_: np.array([.008 if scanner._pulse.await_count else 0., 0.])
    if persistent_expiry:
        with pytest.raises(navigation._ExpiredQualifiedFrame):
            asyncio.run(navigator.qualify_velocity("pan", 1, .05))
        scanner._pulse.assert_not_awaited()
    else:
        result = asyncio.run(navigator.qualify_velocity("pan", 1, .05))
        assert result["response_qualified"]
        scanner._pulse.assert_awaited_once()
        assert navigator.trace[-1]["response_before"]["capture_evidence"] == {"sequence": 2}
        assert navigator.trace[-1]["response_after"]["capture_evidence"] == {"sequence": 3}
    navigator._renew_localization_frame.assert_awaited_once()
    assert navigator.commands == 2
    assert navigator.trace[0]["state"] == "rejected_before_transport"


@pytest.mark.parametrize('change', [
    'none', 'different_frame', 'command', 'receipt', 'unknown', 'unqualified',
    'stale_before', 'stale_after', 'refresh_failure', 'expired_refresh', 'cancelled', 'cancelled_before_control', 'cancelled_after_control',
])
def test_repeated_qualified_localization_renews_only_the_same_stopped_epoch(monkeypatch, change):
    from toposync_ext_cameras import panorama_navigation as navigation
    from toposync_ext_cameras.panorama_scan import _Stopped

    clock, calls = [10.0], []
    monkeypatch.setattr(navigation, 'time', SimpleNamespace(monotonic=lambda: clock[0]))

    def frame(sequence):
        return {'image': np.zeros((20, 20), np.uint8), 'received_monotonic': clock[0],
                'capture_evidence': {'capture_instance': 'camera', 'generation': 1, 'sequence': sequence}}

    original = frame(1)
    receipt = {'command_kind': 'stop', 'command_id': 'stop-1', 'motion_epoch': 7,
               'accepted': True, 'stale_after_execution': False}
    scanner = SimpleNamespace(_check=lambda: None, last_frame=original, checkpoint={}, physical_state='stopped',
                              last_stop_receipt=receipt, camera=SimpleNamespace(stop_receipt_is_current=AsyncMock(return_value=True)))

    async def refresh():
        if change == 'refresh_failure':
            raise PanoramaCaptureError('stop_observation_unconfirmed')
        clock[0] += .15
        renewed = frame(2)
        if change == 'expired_refresh':
            renewed['received_monotonic'] -= 2
        if change == 'cancelled':
            scanner._check = lambda: (_ for _ in ()).throw(_Stopped())
        return renewed

    fallback = change in {'different_frame', 'command', 'receipt', 'unknown', 'unqualified'}
    scanner.refresh_stopped_frame = AsyncMock(side_effect=refresh)
    scanner._reference_window = AsyncMock(side_effect=(lambda: frame(3)) if fallback else AssertionError('Redundant full window'))

    def locate(image, evidence):
        calls.append(evidence['sequence'])
        if len(calls) == 1:
            clock[0] += .995
        return {'status': 'localized', 'rotation_matrix': np.eye(3).tolist(), 'sequence': evidence['sequence']}

    navigator = VisualNavigator(scanner, SimpleNamespace(locate=locate))

    async def run():
        nonlocal navigator
        assert (await navigator._locate_current())['sequence'] == 1
        clock[0] += .015
        if change == 'different_frame':
            scanner.last_frame = copy.deepcopy(original)
        if change == 'command':
            navigator.commands += 1
        if change == 'receipt':
            scanner.last_stop_receipt = {**receipt, 'motion_epoch': 8}
        if change == 'unknown':
            scanner.physical_state = 'unknown'
        if change == 'unqualified':
            navigator = VisualNavigator(scanner, SimpleNamespace(locate=locate))
        if change in {'cancelled_before_control', 'cancelled_after_control'}:
            async def control_current(_receipt):
                expected = 1 if change == 'cancelled_before_control' else 2
                if scanner.camera.stop_receipt_is_current.await_count == expected:
                    scanner._check = lambda: (_ for _ in ()).throw(_Stopped())
                return True
            scanner.camera.stop_receipt_is_current.side_effect = control_current
        if change == 'stale_before':
            scanner.camera.stop_receipt_is_current.return_value = False
        if change == 'stale_after':
            scanner.camera.stop_receipt_is_current.side_effect = [True, False]
        errors = {'stale_before': 'stop_unconfirmed', 'stale_after': 'stop_unconfirmed',
                  'refresh_failure': 'stop_observation_unconfirmed', 'expired_refresh': 'panorama_frame_not_recent'}
        if change in {'cancelled', 'cancelled_before_control', 'cancelled_after_control'}:
            with pytest.raises(_Stopped):
                await navigator._locate_current()
        elif change in errors:
            with pytest.raises(PanoramaCaptureError, match=errors[change]):
                await navigator._locate_current()
        else:
            result = await navigator._locate_current()
            assert result['sequence'] == (3 if fallback else 2)
            assert scanner.last_frame['received_monotonic'] > original['received_monotonic']

    asyncio.run(run())
    assert original['received_monotonic'] == 10.0
    assert scanner._reference_window.await_count == int(fallback)
    assert scanner.refresh_stopped_frame.await_count == int(not fallback and change not in {'stale_before', 'cancelled_before_control'})
    if change == 'none':
        assert scanner.camera.stop_receipt_is_current.await_count == 2
        assert calls == [1, 2]
    elif change in {'stale_before', 'stale_after', 'refresh_failure', 'cancelled', 'cancelled_before_control', 'cancelled_after_control'}:
        assert calls == [1]
    assert navigator.commands == int(change == 'command')

@pytest.mark.parametrize('target_degrees,preset_degrees,expected', [
    (3, 1.8, True), (3, .8, True), (3, .01, False), (3, -1, False), (.2, .19, False),
])
def test_native_selection_prefers_closer_preset_without_large_gain_threshold(target_degrees, preset_degrees, expected):
    def rotation(degrees):
        angle = np.radians(degrees)
        return np.array([[np.cos(angle), 0, np.sin(angle)], [0, 1, 0], [-np.sin(angle), 0, np.cos(angle)]])
    localizer = SimpleNamespace(lens={'width': 960, 'height': 540, 'fx': 1000, 'fy': 1000,
        'cx': 479.5, 'cy': 269.5, 'distortion': []}, target_reference=lambda ray: {'id': 'reference'})
    record = {'ray': _rotation_basis(rotation(preset_degrees))[:, 2].tolist(), 'rotation_matrix': rotation(preset_degrees).tolist()}
    target = _rotation_basis(rotation(target_degrees))[:, 2]
    selected = select_native_reference(localizer, {'rotation_matrix': rotation(0)}, target, [record])
    assert (selected is record) == expected
    if expected:
        worse = {'ray': _rotation_basis(rotation(-2))[:, 2].tolist(), 'rotation_matrix': rotation(-2).tolist()}
        assert select_native_reference(localizer, {'rotation_matrix': rotation(0)}, target, [record, worse]) is record
        assert select_native_reference(localizer, {'rotation_matrix': rotation(0)}, target, [worse, record]) is record


@pytest.mark.parametrize("direction", [-1, 1])
def test_correction_plan_uses_gain_measured_in_requested_direction(direction):
    navigator = VisualNavigator.__new__(VisualNavigator)
    navigator.scanner = SimpleNamespace(capabilities={"velocity_supported": True})
    navigator.pulse_limits = {"pan": 1.2}
    navigator.response = {"pan": np.array([-.75, 0.])}
    navigator.direction_responses = {("pan", direction): (.12, np.array([-.15, 0.]) * direction * .12)}
    error = np.array([.11 * direction, .0])
    axis, amount = navigator._correction_plan(["pan"], error, False)
    expected = correction_step(np.array([[-.15], [0.]]), error, maximum=1.2, minimum=.05)[0]
    assert axis == "pan"
    assert amount == pytest.approx(expected)
    assert amount * direction > 0
    assert navigator.response["pan"] == pytest.approx([-.15, 0.])


def test_correction_plan_rejects_direction_with_inconsistent_sign():
    navigator = VisualNavigator.__new__(VisualNavigator)
    navigator.scanner = SimpleNamespace(capabilities={"velocity_supported": True})
    navigator.pulse_limits = {"pan": 1.2}
    navigator.response = {"pan": np.array([-.75, 0.])}
    navigator.direction_responses = {("pan", 1): (.12, np.array([.03, 0.]))}
    with pytest.raises(PanoramaCaptureError, match="visual_control_resolution_unverified"):
        navigator._correction_plan(["pan"], np.array([.11, 0.]), False)


@pytest.mark.parametrize("direction", [-1, 1])
def test_regional_return_uses_fine_speed_on_near_reversal(monkeypatch, direction):
    from toposync_ext_cameras import panorama_navigation as navigation

    scanner, frame, state, calls = _initial_fine_return_plant(monkeypatch, (direction * 23.9, 0.))
    scanner.checkpoint["acquisition_policy"] = {"version": 4}
    original = scanner._pulse

    async def overshoot(*args, **kwargs):
        result = await original(*args, **kwargs)
        if len(calls) == 1:
            state[0] = -direction * 3.8
        return result

    async def probe_direction(*_):
        return direction

    scanner._pulse = overshoot
    asyncio.run(navigation.correct_reference(scanner, frame["image"], {"frame": frame},
                                              direction_provider=probe_direction))
    assert calls == [("pan", direction, .08, .1), ("pan", -direction, .08, .025)]
    assert scanner.checkpoint["return_correction_state"] == "complete"
    assert scanner.checkpoint["return_corrections"][-1]["response_qualified"] is False
    assert np.linalg.norm(state) <= 3


def _observed_absolute_return(scanner, **changes):
    scanner.checkpoint.update(
        acquisition_policy={"version": 4},
        return_coarse_recall={
            "epoch": "final", "kind": "absolute", "state": "observed",
            "after_match_verified": True, "after_overlap": .98,
            "after_shift": [0., 7.5], **changes,
        },
    )


@pytest.mark.parametrize("direction", [-1, 1])
def test_regional_return_limits_first_fine_pulse_after_absolute_recall(monkeypatch, direction):
    from toposync_ext_cameras import panorama_navigation as navigation

    scanner, frame, state, calls = _initial_fine_return_plant(monkeypatch, (0., direction * 7.63), "quantized")
    _observed_absolute_return(scanner, after_shift=[0., direction * 7.5])

    async def probe_direction(*_):
        return direction

    asyncio.run(navigation.correct_reference(scanner, frame["image"], {"frame": frame},
                                             direction_provider=probe_direction))
    assert calls == [("tilt", direction, .05, .025)]
    entry, = scanner.checkpoint["return_correction_commands"]
    assert entry["amount"] == direction * .05 and entry["requested_amount"] == direction * .08
    assert entry["pulse_seconds"] == .05 and entry["response_qualified"] is False
    assert entry["arrival_verified"] is True and np.linalg.norm(state) <= 3


@pytest.mark.parametrize("changes", [
    {"kind": "preset"}, {"epoch": "previous"}, {"state": "observation_failed"},
    {"after_match_verified": False}, {"after_overlap": .84}, {"after_shift": [0., -7.5]},
    {"after_shift": None},
])
def test_first_fine_pulse_keeps_original_policy_without_matching_absolute_recall(monkeypatch, changes):
    from toposync_ext_cameras import panorama_navigation as navigation

    scanner, frame, _, calls = _initial_fine_return_plant(monkeypatch, (0., 7.63))
    _observed_absolute_return(scanner, **changes)
    asyncio.run(navigation.correct_reference(scanner, frame["image"], {"frame": frame}))
    assert calls == [("tilt", 1, .08, .025)]


def test_regional_return_stops_if_even_the_shortest_pulse_overshoots(monkeypatch):
    from toposync_ext_cameras import panorama_navigation as navigation

    scanner, frame, state, calls = _initial_fine_return_plant(monkeypatch, (0., 7.63))
    _observed_absolute_return(scanner)
    original = scanner._pulse

    async def fixed_step(*args, **kwargs):
        result = await original(*args, **kwargs)
        state[1] = -6.09
        result["match"].update(shift_y=-13.72, displacement=13.72)
        return result

    scanner._pulse = fixed_step
    for _ in range(2):
        asyncio.run(navigation.correct_reference(scanner, frame["image"], {"frame": frame}))
    assert calls == [("tilt", 1, .05, .025)]
    entry, = scanner.checkpoint["return_corrections"]
    assert entry["reason"] == "visual_control_resolution_unverified"
    assert entry["response_qualified"] is False and "arrival_verified" not in entry
    assert scanner.checkpoint["return_correction_state"] != "complete"


@pytest.mark.parametrize("kind,offset,expected", [("preset", 8, False), ("preset", 14, True), ("absolute", 8, True)])
def test_native_shortcut_avoids_recalling_a_preset_inside_current_arrival_tolerance(kind, offset, expected):
    lens = dict(width=960, height=540, fx=960, fy=960, cx=479.5, cy=269.5, distortion=[])
    localizer = SimpleNamespace(lens=lens, target_reference=lambda ray: {"id": "reference"})

    def rotation(pixels):
        angle = np.arctan(pixels / 960)
        return np.array([[np.cos(angle), 0, np.sin(angle)], [0, 1, 0],
                         [-np.sin(angle), 0, np.cos(angle)]])

    departure = {"rotation_matrix": rotation(0)}
    record = dict(ray=_rotation_basis(rotation(offset))[:, 2], rotation_matrix=rotation(offset),
                  destination=dict(kind=kind, preserve_zoom=True))
    target = _rotation_basis(rotation(18))[:, 2]
    assert select_direct_native_reference(localizer, target, [record]) is record
    assert (select_direct_native_reference(localizer, target, [record], departure) is record) == expected
    diagnostic = {}
    selected = select_native_reference(localizer, departure, target, [record], diagnostics=diagnostic)
    assert (selected is record) == expected
    assert diagnostic.get("preset_already_in_view", 0) == int(not expected)


@pytest.mark.parametrize("direction", [-1, 1])
@pytest.mark.parametrize("scale", [1., .001])
def test_startup_minimum_does_not_jump_over_the_residual(direction, scale):
    from toposync_ext_cameras.panorama_navigation import _startup_pulse_seconds

    # A 50 ms pulse moved the image by 31.8 px for a 12.84 px residual.
    # Equivalent angular measurements must reach the same decision.
    error = direction * scale * np.array([12.84, .51])
    delta = direction * scale * np.array([-31.8, .34])
    with pytest.raises(PanoramaCaptureError, match="visual_control_resolution_unverified"):
        _startup_pulse_seconds(error, delta, .05, 0., .48)
    assert _startup_pulse_seconds(error, .38 * delta, .05, 0., .48) == pytest.approx(.05)
    # A measured delay changes the active duration of a minimum pulse.
    assert _startup_pulse_seconds(error, delta, .1, .03, .48) == pytest.approx(.05260, abs=.0001)
