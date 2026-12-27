"""Bounded visual PTZ navigation using the existing scanner and fenced camera.

No durations are treated as angles. Axis response is measured locally after
Stop and new video. A missing observation never permits a blind next pulse.
"""

from __future__ import annotations

import asyncio
import time
from collections import Counter, deque
from copy import deepcopy
from typing import Any, Awaitable, Callable, Literal

import numpy as np

from .panorama_motion_session import optical_generation
from .panorama_capture import PanoramaCaptureError, _return_optics_match
from .panorama_scan import (
    CORRECTION_PRECONDITION_PIXELS,
    DEFAULT_CONTINUOUS_PULSE_SPEED,
    FULL_PULSE_VISUAL_SUPPORT_INLIERS,
    MAX_CORRECTION_FRAME_AGE_SECONDS,
    MAXIMUM_RETURN_CORRECTIONS,
    MAXIMUM_FOLLOWING_WINDOW_SECONDS,
    MINIMUM_CONTINUOUS_PULSE_SECONDS,
    _Scan,
    _Stopped,
    _exact_velocity_supported,
    _append_return_correction_command,
    _match,
    _return_confirmed,
    _return_match,
    _finite,
    _next_continuous_seek_duration,
    _return_correction_commands,
)
from .processing.panorama_mapping import _rotation_basis, image_pixel_to_ray, ray_to_image_pixel, ray_to_panorama_pixel
from .panorama_target_motion import TargetMotion
from .processing.panorama_localization import (
    ANALYSIS_WIDTH,
    frame_identity,
    MAXIMUM_ERROR_PIXELS as MAXIMUM_LOCALIZATION_ERROR_PIXELS,
)
from .processing.panorama_localization_replay import LocalizationReplay

# Keep half the existing frame budget for baseline matching, lease and
# transport checks. The dispatch guard still evaluates the original timestamp.
FIXED_POINT_PLANNING_SECONDS = MAX_CORRECTION_FRAME_AGE_SECONDS / 2
MAXIMUM_NAVIGATION_COMMANDS = 64
MAXIMUM_FINE_CORRECTIONS = MAXIMUM_RETURN_CORRECTIONS
MAXIMUM_LIVE_FINE_CORRECTIONS = 6
MAXIMUM_LIVE_CENTER_ERROR_PIXELS = 12.0
MAXIMUM_NAVIGATION_PULSE_SECONDS = 0.6
DEFAULT_NAVIGATION_PROBE_SECONDS = 0.12
FINE_CONTINUOUS_SPEEDS = (0.025, 0.05, DEFAULT_CONTINUOUS_PULSE_SPEED)
MINIMUM_QUALIFIED_RESPONSE_PIXELS = 2.0
MINIMUM_RESPONSE_RATIO = .4
MAXIMUM_RESPONSE_RATIO = 2.5
MAXIMUM_PROBE_ERROR_GROWTH_RATIO = 1.2
MAXIMUM_RESPONSE_VIEW_CHANGE_DEGREES = 15.0


async def acquire_navigation_control(scanner: _Scan, camera: Any, *, with_capabilities: bool = False) -> None:
    """Acquire a manual lease or verify the fence of an already borrowed one."""
    if with_capabilities:
        scanner.capabilities = await camera.acquire_with_capabilities()
    else:
        await camera.acquire()
    scanner.acquired = True


async def observe_stopped_reference(
    scanner: _Scan, *, read_position=None, observation_guard=None, prepared=None, stable_frame=None,
) -> None:
    """Observe a stopped head after an accepted Stop or a stable fenced snapshot."""
    position = asyncio.create_task(read_position()) if read_position is not None else None
    try:
        options = {"observation_guard": observation_guard} if observation_guard is not None else {}
        frame = await stable_frame() if stable_frame else None
        scanner.last_frame = frame if frame is not None else await scanner._reference_window(**options)
        if prepared is not None:
            prepared("reference")
        if position is not None:
            scanner.last_pose = await position
            if prepared is not None:
                prepared("position")
    finally:
        if position is not None:
            if not position.done():
                position.cancel()
            await asyncio.gather(position, return_exceptions=True)
    scanner.physical_state = "stopped"


async def aim_fixed_point(
    navigator: VisualNavigator, ray: Any, *, prepared: Callable[[], Awaitable[None]] | None = None,
    maximum_error_pixels: float | None = None,
) -> dict:
    """Use the same bounded point planner for a click and a pinned optical visit."""
    await navigator.prepare_stopped_view()
    if prepared is not None:
        await prepared()
    options = {"maximum_error_pixels": maximum_error_pixels} if maximum_error_pixels is not None else {}
    return await navigator.aim(ray, **options)


def _matched_target_displacement(matching: dict, target: Any, lens: dict, located: dict) -> float | None:
    """Compare the same target position instead of a scene-wide displacement percentile."""
    if matching.get("verified") is not True or matching.get("support_scope") != "distributed_scene":
        return None
    try:
        size = np.asarray(matching["analysis_size"], dtype=float)
        source_size = np.asarray([lens["width"], lens["height"]], dtype=float)
        matrix = np.asarray(matching["homography"], dtype=float)
        if (size.shape != (2,) or matrix.shape != (3, 3)
                or not np.isfinite(np.r_[size, source_size, matrix.ravel()]).all()
                or np.any(size <= 0) or np.any(source_size <= 0)
                or abs(np.linalg.det(matrix)) < 1e-12):
            return None
        pixel = ray_to_image_pixel(target, lens, rotation_matrix=located["rotation_matrix"])
        if pixel is None:
            return None
        point = np.asarray(pixel) * size / source_size
        projected = matrix @ np.r_[point, 1.]
        if not np.isfinite(projected).all() or abs(projected[2]) < 1e-9:
            return None
        endpoint = projected[:2] / projected[2]
        if np.any(point < 0) or np.any(point >= size) or np.any(endpoint < 0) or np.any(endpoint >= size):
            return None
        return float(np.linalg.norm(endpoint - point) * ANALYSIS_WIDTH / size[0])
    except (KeyError, TypeError, ValueError, np.linalg.LinAlgError):
        return None


async def _arrival_stop_is_current(
    scanner: Any, camera: Any, result: Any, *, maximum_error_pixels: float = MAXIMUM_LIVE_CENTER_ERROR_PIXELS,
) -> bool:
    """Reuse fresh visual arrival only while its accepted Stop still owns control."""
    frame = scanner.last_frame or {}
    evidence = frame.get("capture_evidence") or {}
    receipt = getattr(scanner, "last_stop_receipt", None)
    accepted = getattr(scanner, "last_stop_accepted_monotonic", None)
    received = frame.get("received_monotonic")
    if (not isinstance(result, dict) or result.get("verified") is not True
            or result.get("kind") != "visual_aim_verified"
            or scanner.physical_state != "stopped"
            or not evidence.get("capture_instance")
            or type(evidence.get("generation")) is not int
            or type(evidence.get("sequence")) is not int
            or result.get("capture_evidence") != evidence
            or type(accepted) not in (float, int) or type(received) not in (float, int)
            or not accepted <= received <= time.monotonic()
            or not 0 <= time.monotonic() - received <= 1.0
            or type(maximum_error_pixels) not in (float, int)
            or not 0 < maximum_error_pixels <= MAXIMUM_LIVE_CENTER_ERROR_PIXELS):
        return False
    error = (result.get("measurement") or {}).get("center_error_pixels")
    if type(error) not in (float, int) or not 0 <= error <= maximum_error_pixels:
        return False
    try:
        current = await camera.stop_receipt_is_current(receipt)
    except Exception:
        return False
    # The control lookup can wait; never renew the image's freshness with it.
    return current is True and 0 <= time.monotonic() - received <= 1.0


def _response_frame_observation(located: dict, frame: dict | None) -> dict:
    """Keep the exact image identity used for the response, without certifying a causal pair."""
    frame = frame or {}
    return {
        "rotation_matrix": np.asarray(located["rotation_matrix"]).tolist(),
        "capture_evidence": deepcopy(frame.get("capture_evidence", {})),
        "frame_received_monotonic": frame.get("received_monotonic"),
        "recorded_monotonic": time.monotonic(),
    }


def _response_motion_match(matching: dict) -> dict:
    return {key: matching.get(key)
        for key in ("verified", "displacement", "overlap", "analysis_size", "homography", "support_scope")}


def _probe_rotation_pair(before, after):
    first, last = _rotation_basis(before), _rotation_basis(after)
    angle = np.arccos(np.clip((np.trace(first.T @ last) - 1) / 2, -1, 1))
    if np.radians(.25) <= angle <= np.radians(MAXIMUM_RESPONSE_VIEW_CHANGE_DEGREES):
        return first, last
    return None


def reference_probe_observations(model: dict, photographs: list, commands: list, attempts: list) -> list:
    """Recover command direction, never motor gain, from causal reference pairs."""
    if not isinstance(commands, list) or not isinstance(attempts, list):
        return []
    rotations = {item["id"]: item["rotation_matrix"] for item in model.get("captures", [])}
    indexed = {item.get("id"): (index, item) for index, item in enumerate(commands) if isinstance(item, dict)}
    recorded = {item["command_receipt"].get("command_id"): item for item in attempts
                if isinstance(item, dict) and isinstance(item.get("command_receipt"), dict)}
    observations = []
    for before, after in zip(photographs, photographs[1:]):
        entry = indexed.get(after.get("region_command_id"))
        previous = indexed.get(before.get("region_command_id"))
        if entry is None or entry[0] != (previous[0] + 1 if previous else 0):
            continue
        command = entry[1]
        attempt = recorded.get(after.get("control_command_id"), {})
        receipt = attempt.get("command_receipt", {})
        precondition = attempt.get("correction_precondition") or {}
        baseline = command.get("baseline") or {}
        velocity = attempt.get("requested_velocity", {}) or {}
        try:
            axes = [axis for axis in ("pan", "tilt") if velocity.get(axis, 0) != 0]
            if (len(axes) != 1 or velocity.get("zoom", 0) != 0
                    or abs(velocity[axes[0]]) != DEFAULT_CONTINUOUS_PULSE_SPEED
                    or command.get("state") != "observed" or command.get("returning") is not False
                    or command.get("outcome") != "capture_stable" or attempt.get("outcome") != "capture_stable"
                    or receipt.get("command_kind") != "continuous_move"
                    or receipt.get("accepted") is not True or receipt.get("stale_after_execution") is not False
                    or precondition.get("verified") is not True or not .85 <= precondition.get("overlap", 0) <= 1
                    or not 0 <= precondition.get("displacement", float("inf")) <= CORRECTION_PRECONDITION_PIXELS
                    or not before["capture_instance"] == baseline["capture_instance"] == after["capture_instance"]
                    or not before["generation"] == baseline["generation"] == after["generation"]
                    or not before["sequence"] <= baseline["sequence"] < after["sequence"]):
                continue
            pair = _probe_rotation_pair(rotations[before["id"]], rotations[after["id"]])
            if pair is None:
                continue
            first, last = pair
            observations.append({"axis": axes[0], "direction": int(np.sign(velocity[axes[0]])),
                "command_id": receipt["command_id"], "before_rotation": first.tolist(),
                "after_rotation": last.tolist(), "velocity": velocity[axes[0]],
                "before_capture_id": before["id"], "after_capture_id": after["id"],
                "capture_instance": before["capture_instance"], "generation": before["generation"],
                "before_sequence": before["sequence"], "after_sequence": after["sequence"]})
        except (AttributeError, KeyError, TypeError, ValueError):
            continue
    return observations


def navigation_probe_observations(commands: list, *, now: float) -> list:
    """Accept direction-only evidence from this navigator's fenced, stopped commands."""
    return navigation_response_observations(commands, now=now, command_kind="continuous_move")


def navigation_response_observations(commands: list, *, now: float, command_kind: str) -> list:
    """Qualify the capture sequence, movement and Stop for one known transport."""
    if (command_kind not in {"continuous_move", "absolute_move", "relative_move"}
            or not isinstance(commands, list) or _finite(now) is None):
        return []
    observations, seen, duplicates = [], set(), set()
    for command in commands:
        try:
            movement = command["movement_observation"]
            receipt = movement["command_receipt"]
            identifier = receipt["command_id"]
            if not isinstance(identifier, str) or not identifier:
                continue
            if identifier in seen:
                duplicates.add(identifier)
                continue
            seen.add(identifier)
            stop = movement["stop_receipt"]
            before, after = command["response_before"], command["response_after"]
            baseline = movement["baseline"]
            first_id, last_id = frame_identity(before["capture_evidence"]), frame_identity(after["capture_evidence"])
            baseline_id = frame_identity(baseline)
            amount = _finite(command.get("amount"))
            match = command["motion_match"]
            axis = command.get("axis")
            if axis not in ("pan", "tilt") or amount is None or amount == 0:
                continue
            if command_kind == "continuous_move":
                velocity = movement["requested_velocity"]
                if (set(velocity) - {"pan", "tilt", "zoom"} or velocity.get("zoom", 0) != 0
                        or any(velocity.get(name, 0) != 0 for name in ("pan", "tilt") if name != axis)
                        or _finite(velocity[axis]) is None or abs(velocity[axis]) != DEFAULT_CONTINUOUS_PULSE_SPEED
                        or amount * velocity[axis] <= 0):
                    continue
            if (command.get("state") != "observed" or command.get("response_qualified") is not True
                    or command.get("stationary_verified") is not False
                    or command.get("motion_feedback_stop") or command.get("velocity_updates")
                    or command.get("speed") != DEFAULT_CONTINUOUS_PULSE_SPEED
                    or receipt.get("command_kind") != command_kind or receipt.get("accepted") is not True
                    or receipt.get("stale_after_execution") is not False
                    or movement.get("command_outcome") != "accepted" or movement.get("outcome") != "capture_stable"
                    or movement.get("physical_state") != "stopped" or movement.get("stop_command_accepted") is not True
                    or not isinstance(stop.get("command_id"), str) or not stop["command_id"] or stop["command_id"] == identifier
                    or match.get("verified") is not True or match.get("support_scope") != "distributed_scene"
                    or not .85 <= (_finite(match.get("overlap")) or -1) <= 1
                    or first_id is None or last_id is None or baseline_id is None
                    or not first_id[:2] == baseline_id[:2] == last_id[:2]
                    or not first_id[2] <= baseline_id[2] < last_id[2]):
                continue
            times = [_finite(value) for value in (
                before.get("frame_received_monotonic"), before.get("recorded_monotonic"), baseline.get("received_monotonic"),
                receipt.get("command_started_monotonic"), receipt.get("command_finished_monotonic"),
                stop.get("command_started_monotonic"), stop.get("command_finished_monotonic"),
                after.get("frame_received_monotonic"), after.get("recorded_monotonic"),
            )]
            if any(value is None for value in times):
                continue
            first_time, first_recorded, baseline_time, start, finish, stop_start, stopped, last_time, last_recorded = times
            if (not first_time <= first_recorded <= start or not first_time <= baseline_time <= start
                    or not start <= finish <= stop_start <= stopped <= last_time <= last_recorded <= now
                    or not 0 <= start - first_time <= 1 or not 0 <= last_recorded - last_time <= 1
                    or not 0 <= now - last_recorded <= 300):
                continue
            if first_id == baseline_id:
                if first_time != baseline_time:
                    continue
            else:
                precondition = movement.get("correction_precondition") or {}
                displacement = _finite(precondition.get("displacement"))
                if (frame_identity(movement.get("precondition_reference")) != first_id
                        or precondition.get("verified") is not True
                        or not .85 <= (_finite(precondition.get("overlap")) or -1) <= 1
                        or displacement is None or not 0 <= displacement <= CORRECTION_PRECONDITION_PIXELS):
                    continue
            pair = _probe_rotation_pair(before["rotation_matrix"], after["rotation_matrix"])
            if pair is None:
                continue
            first, last = pair
            observations.append({"axis": axis, "direction": int(np.sign(amount)),
                "command_id": identifier, "before_rotation": first.tolist(), "after_rotation": last.tolist(),
                **({"velocity": velocity[axis]} if command_kind == "continuous_move" else {}),
                "capture_instance": first_id[0], "generation": first_id[1],
                "before_sequence": first_id[2], "after_sequence": last_id[2], "observed_monotonic": last_recorded})
        except (AttributeError, KeyError, TypeError, ValueError):
            continue
    return [item for item in observations if item["command_id"] not in duplicates]


def reference_probe_direction(axis: str, target: np.ndarray, rotation: np.ndarray, observations: list,
                              *, diagnostics: dict | None = None) -> int | None:
    """Two nearby observed commands may choose a probe sign, not its duration."""
    diagnostic = diagnostics if diagnostics is not None else {}
    diagnostic.update(reason="insufficient_observations", axis=axis, candidates=0, distant=0, ambiguous=0, votes=0)
    rotation = _rotation_basis(rotation)
    local = rotation.T @ target
    if local.shape != (3,) or not np.isfinite(local).all() or local[2] <= .1:
        diagnostic["reason"] = "target_not_locally_visible"
        return None
    error = np.arctan2(local[:2], local[2])
    votes = {}
    for item in observations:
        if item.get("axis") != axis:
            continue
        diagnostic["candidates"] += 1
        first, last = np.asarray(item["before_rotation"]), np.asarray(item["after_rotation"])
        if any(np.arccos(np.clip((np.trace(reference.T @ rotation) - 1) / 2, -1, 1)) > np.radians(MAXIMUM_RESPONSE_VIEW_CHANGE_DEGREES)
               for reference in (first, last)):
            diagnostic["distant"] += 1
            continue
        change = first.T @ last
        vector = np.array([change[2, 1] - change[1, 2], change[0, 2] - change[2, 0], change[1, 0] - change[0, 1]])
        norm = np.linalg.norm(vector)
        if not np.isfinite(norm) or norm < 1e-6:
            diagnostic["ambiguous"] += 1
            continue
        derivative = -np.cross(vector / norm * item["direction"], local)
        angular = (local[2] * derivative[:2] - local[:2] * derivative[2]) / (local[:2] ** 2 + local[2] ** 2)
        dot = float(error @ angular)
        # An almost perpendicular response cannot reliably select a direction.
        if abs(dot) <= .2 * np.linalg.norm(error) * np.linalg.norm(angular) or abs(dot) < 1e-6:
            diagnostic["ambiguous"] += 1
            continue
        votes[item["command_id"]] = -1 if dot > 0 else 1
    direction = next(iter(votes.values())) if len(votes) >= 2 and len(set(votes.values())) == 1 else None
    diagnostic.update(votes=len(votes), reason="qualified_direction" if direction is not None
        else "contradictory_observations" if len(set(votes.values())) > 1
        else "view_changed" if diagnostic["distant"] and not votes
        else "ambiguous_response" if diagnostic["ambiguous"] and not votes else "insufficient_observations")
    return direction


def _supported_navigation_pulse_limit(amount: float, matching: dict[str, Any]) -> float | None:
    """Apply the scanner's distributed visual support and overlap bounds."""
    if (
        matching.get("verified") is not True
        or matching.get("support_scope") != "distributed_scene"
        or matching.get("inliers", 0) < FULL_PULSE_VISUAL_SUPPORT_INLIERS
        or matching.get("overlap", 0) < .75
        or not isinstance(matching.get("source_features"), int)
        or not isinstance(matching.get("target_features"), int)
        or matching["source_features"] <= 0
    ):
        return None
    size = matching.get("analysis_size", [])
    if len(size) != 2 or min(size) <= 0:
        return None
    # Use total image displacement and the smaller dimension: diagonal motion
    # must not earn a larger pulse by hiding its cross-axis component.
    shift = matching.get("displacement", 0)
    if not np.isfinite(shift) or shift <= 2:
        return None
    duration, reason = _next_continuous_seek_duration(
        abs(amount), image_extent=min(size), image_shift=shift, connection=matching,
    )
    return duration if reason is None else None


def _qualified_navigation_pulse_limit(amount: float, matching: dict[str, Any]) -> float:
    """Reuse the scanner's overlap adaptation only after a full coarse pulse."""
    if abs(amount) < MAXIMUM_NAVIGATION_PULSE_SECONDS:
        return MAXIMUM_NAVIGATION_PULSE_SECONDS
    return _supported_navigation_pulse_limit(amount, matching) or MAXIMUM_NAVIGATION_PULSE_SECONDS


def _visual_measurement(value: dict) -> tuple[float, float, float, float] | None:
    """Return finite overlap, displacement and shift values from a verified match."""
    if value.get("verified") is not True:
        return None
    try:
        measurements = tuple(
            float(value[name]) for name in ("overlap", "displacement", "shift_x", "shift_y")
        )
    except (KeyError, TypeError, ValueError):
        return None
    return measurements if np.isfinite(measurements).all() else None


def localized_axis_measurement(
    ray: Any, lens: dict[str, Any], located: dict[str, Any]
) -> dict[str, Any] | None:
    """Measure optical-axis error from a qualified fresh-frame localization.

    This fallback remains in image space: the target ray is projected with the
    panorama model and compared with the calibrated optical centre.  It never
    treats a reconstructed angle as a motor unit.  Held-out, distributed image
    correspondences must independently qualify the frame before it can confirm
    arrival.
    """
    try:
        analysis_width = float(located["analysis_width"])
        validation_p95 = float(located["validation_p95_pixels"])
        validation_matches = int(located["validation_matches"])
        inlier_fraction = float(located["inlier_fraction"])
        width = float(lens["width"])
        centre = np.asarray([lens["cx"], lens["cy"]], dtype=np.float64)
        pixel = ray_to_image_pixel(ray, lens, rotation_matrix=located["rotation_matrix"])
    except (KeyError, TypeError, ValueError, np.linalg.LinAlgError):
        return None
    if (
        pixel is None
        or not np.isfinite(
            [analysis_width, validation_p95, inlier_fraction, width, *centre, *pixel]
        ).all()
        or analysis_width <= 0
        or width <= 0
        or not 0.55 <= inlier_fraction <= 1
        or validation_matches < 12
        or not 0 <= validation_p95 <= MAXIMUM_LOCALIZATION_ERROR_PIXELS
    ):
        return None
    scale = analysis_width / width
    error = (np.asarray(pixel, dtype=np.float64) - centre) * scale
    return {
        "method": "localized_optical_axis",
        "evidence": "held_out_feature_localization",
        "error_pixels": error.tolist(),
        "center_error_pixels": float(np.linalg.norm(error)),
        "analysis_width": analysis_width,
        "validation_matches": validation_matches,
        "validation_p95_pixels": validation_p95,
        "inlier_fraction": inlier_fraction,
        "reference_id": located.get("reference_id"),
    }


def arrival_frame_geometry(frame: dict, located: dict, lens: dict, ray: Any) -> dict | None:
    """Snapshot qualified image geometry; the caller supplies Stop/arrival proof."""
    capture = frame.get("capture_evidence") or {}
    image = frame.get("image")
    if (not isinstance(capture.get("capture_instance"), str) or not capture["capture_instance"]
            or type(capture.get("generation")) is not int or capture["generation"] < 0
            or type(capture.get("sequence")) is not int or capture["sequence"] < 1
            or image is None or image.shape[:2] != (lens.get("height"), lens.get("width"))
            or not 0 <= time.monotonic() - frame.get("received_monotonic", 0) <= 1
            or localized_axis_measurement(ray, lens, located) is None):
        return None
    return deepcopy({"capture_evidence": capture, "lens": lens,
        **{key: located.get(key) for key in ("rotation_matrix", "analysis_width", "validation_matches",
            "validation_p95_pixels", "inlier_fraction", "reference_id")}})


def validate_reference_optical_policy(destination: dict, localizer: Any) -> dict | None:
    """Validate the server-bound optical contract before native dispatch."""
    if destination.get("preserve_zoom") is not True:
        raise PanoramaCaptureError("return_optical_policy_unverified")
    if "optical_validation" not in destination:
        return None
    policy = destination["optical_validation"]
    digest = policy.get("model_sha256") if isinstance(policy, dict) else None
    if ("optical_state" in destination or not isinstance(policy, dict) or policy.get("mode") != "visual_model"
            or not isinstance(digest, str) or len(digest) != 64
            or any(character not in "0123456789abcdef" for character in digest)):
        raise PanoramaCaptureError("return_optical_policy_unverified")
    if digest != getattr(localizer, "model_digest", None):
        raise PanoramaCaptureError("return_optical_model_mismatch")
    return deepcopy(policy)


def validate_reference_visual_optics(destination: dict, localizer: Any, scanner: Any,
                                     ray: Any, located_or_geometry: dict | None, *, from_localization: bool = False) -> dict:
    """Qualify visual optics for both unknown-preset visits and known arrivals."""
    policy = validate_reference_optical_policy(destination, localizer)
    frame = scanner.last_frame or {}
    geometry = located_or_geometry
    if (policy is None or scanner.physical_state != "stopped" or not isinstance(geometry, dict)
            or geometry.get("capture_evidence") != frame.get("capture_evidence")
            or (not from_localization or "lens" in geometry) and geometry.get("lens") != localizer.lens):
        raise PanoramaCaptureError("return_optical_visual_unconfirmed")
    geometry = arrival_frame_geometry(frame, geometry, localizer.lens, ray)
    if geometry is None:
        raise PanoramaCaptureError("return_optical_visual_unconfirmed")
    return {**policy, "state": "visual_compatible", "method": "fixed_lens_feature_localization",
            "capture_evidence": deepcopy(geometry["capture_evidence"]),
            **{key: geometry[key] for key in (
                "analysis_width", "validation_matches", "validation_p95_pixels", "inlier_fraction")}}


def group_framing_update_valid(previous: dict, updated: dict | None) -> bool:
    if updated is None or not set(previous["members"]).issubset(updated["members"]):
        return False
    for name, old in previous["members"].items():
        new = updated["members"][name]
        if (any(old[key] != new[key] for key in ("capture_instance", "generation"))
                or new["sequence"] < old["sequence"] or new["published_at"] < old["published_at"]
                or (new["sequence"] == old["sequence"] and new != old)
                or (new["sequence"] > old["sequence"] and new["published_at"] <= old["published_at"])):
            return False
    return True


def group_framing_rays(group: dict) -> np.ndarray:
    """Center a tangent-plane envelope of member history, without predicting motion."""
    corners = np.asarray([ray for member in group["members"].values()
                          for ray in member["panorama"]["corner_rays"]], dtype=float)
    if (corners.ndim != 2 or corners.shape[1] != 3 or len(corners) == 0
            or not np.isfinite(corners).all() or np.any(abs(np.linalg.norm(corners, axis=1) - 1) > 1e-6)):
        raise ValueError("invalid group directions")
    axis = corners.sum(axis=0)
    if np.linalg.norm(axis) < 1e-8:
        raise ValueError("group has no common viewing hemisphere")
    axis /= np.linalg.norm(axis)
    depths = corners @ axis
    if np.any(depths <= 1e-3):
        raise ValueError("group has no common viewing hemisphere")
    right = np.cross(axis, [0, 0, 1] if abs(axis[2]) < .9 else [0, 1, 0])
    right /= np.linalg.norm(right)
    up = np.cross(right, axis)
    points = np.column_stack((corners @ right, corners @ up)) / depths[:, None]
    middle = (points.min(axis=0) + points.max(axis=0)) / 2
    center = axis + middle[0] * right + middle[1] * up
    center /= np.linalg.norm(center)
    return np.vstack((center, corners))


def _projected_extent_fit(box: list[float], lens: dict) -> dict:
    size = np.asarray([lens["width"], lens["height"]])
    low, high = np.asarray(box).reshape(2, 2) * size
    extent = (high - low) / (size - 1)
    inside = bool(np.all(low >= 0) and np.all(high <= size - 1))
    # Outside projections extrapolate the lens model; another pose can change the extent.
    return {"status": "extent_exceeds_frame" if np.any(extent > 1) else (
        "inside_frame" if inside else "offset_within_current_extent"),
        "extent_ratio": extent.tolist(), "basis": "current_pose_projection",
        "reaim_feasibility_verified": False}


def project_group_framing(group: dict | None, evidence: dict) -> dict | None:
    if group is None:
        return None
    projections = {name: project_arrival_framing(member, evidence) for name, member in group["members"].items()}
    result = {"kind": "projected_member_history", "subject_visibility_verified": False,
        "physical_capture_verified": False, "members": projections, "status": "member_outside_or_unqualified"}
    if projections and all(item and "unclipped_bbox01" in item for item in projections.values()):
        boxes = np.asarray([item["unclipped_bbox01"] for item in projections.values()])
        box = [*boxes[:, :2].min(axis=0).tolist(), *boxes[:, 2:].max(axis=0).tolist()]
        result.update(unclipped_bbox01=box, fit=_projected_extent_fit(box, evidence["frame_geometry"]["lens"]))
        if all(item["status"] == "projected" for item in projections.values()):
            result.update(status="projected", bbox01=box, minimum_margin01=min(*box[:2], 1-box[2], 1-box[3]))
    return result


def project_arrival_framing(framing: dict | None, evidence: dict) -> dict | None:
    """Project observed corner directions; this does not detect the subject again."""
    if framing is None:
        return None
    geometry = evidence.get("frame_geometry")
    result = {"kind": "projected_observed_corners", "subject_visibility_verified": False,
        "physical_capture_verified": False, "status": "geometry_unavailable"}
    if not isinstance(geometry, dict) or geometry.get("capture_evidence") != evidence.get("capture_evidence"):
        return result
    try:
        lens = geometry["lens"]
        panorama = framing["panorama"]
        scope = {key: framing[key] for key in ("camera_id", "source_id")} | {
            key: panorama[key] for key in ("job_id", "revision", "composition_id", "source_artifact_id", "geometry_digest")}
        if geometry.get("source_scope") != scope:
            return {**result, "status": "reference_mismatch"}
        frame_center = image_pixel_to_ray((lens["width"]-1)/2, (lens["height"]-1)/2,
            lens, rotation_matrix=geometry["rotation_matrix"])
        if localized_axis_measurement(frame_center, lens, geometry) is None:
            return result
        corners = panorama["corner_rays"]
        if len(corners) != 4:
            return result
        pixels = [ray_to_image_pixel(ray, lens, rotation_matrix=geometry["rotation_matrix"],
            allow_outside=True) for ray in corners]
        if any(pixel is None for pixel in pixels):
            return {**result, "status": "corner_behind_or_unprojectable", "sampled_corners_inside": False}
        points = np.asarray(pixels) / np.asarray([lens["width"], lens["height"]])
        low, high = points.min(axis=0), points.max(axis=0)
        same_capture = all(framing.get(key) == geometry["capture_evidence"].get(key)
            for key in ("capture_instance", "generation", "sequence"))
        box = [*low.tolist(), *high.tolist()]
        fit = _projected_extent_fit(box, lens)
        inside = fit["status"] == "inside_frame"
        result.update(status="projected" if inside else "projected_outside", sampled_corners_inside=inside,
            unclipped_bbox01=box, fit=fit)
        if inside:
            result.update(bbox01=box, minimum_margin01=float(min(*low, *(1 - high))))
        return {**result,
            "same_capture_as_observation": same_capture, "observation_boundary_contact": framing.get("boundary_contact"),
            "capture_evidence": deepcopy(geometry["capture_evidence"])}
    except (KeyError, TypeError, ValueError, np.linalg.LinAlgError):
        return result


def _small_return_probe(entry: dict, return_epoch: str) -> bool:
    """A stopped, improving small probe permits one equal probe, never a gain."""
    if (not isinstance(entry, dict) or entry.get("return_epoch") != return_epoch or entry.get("kind") != "probe"
            or entry.get("modality") != "visual_continuous" or entry.get("state") != "observed"
            or entry.get("axis") not in {"pan", "tilt"}
            or entry.get("response_qualified") is not False
            or entry.get("reason") != "visual_response_unavailable"
            or entry.get("verified") is not True or entry.get("before_match_verified") is not True
            or entry.get("match_verified") is not True):
        return False
    try:
        before, after = np.asarray(entry["before_shift"], dtype=float), np.asarray(entry["after_shift"], dtype=float)
        values = [entry[key] for key in ("amount", "velocity", "before_pixels", "after_pixels", "before_overlap", "after_overlap")]
        if before.shape != (2,) or after.shape != (2,) or not np.isfinite([*before, *after, *values]).all():
            return False
        amount, speed, before_pixels, after_pixels, before_overlap, after_overlap = values
        return bool(abs(amount) == .08 and speed == DEFAULT_CONTINUOUS_PULSE_SPEED
            and min(before_overlap, after_overlap) >= .85 and after_pixels > 3
            and before_pixels - after_pixels >= max(.25, before_pixels * .01)
            and .5 <= np.linalg.norm(after - before) < 2
            and np.linalg.norm(after) < np.linalg.norm(before))
    except (KeyError, TypeError, ValueError):
        return False


def _persisted_return_responses(
    trace: list[dict[str, Any]],
    measurement: tuple[float, float, float, float],
    *,
    return_epoch: str,
) -> tuple[dict[str, np.ndarray], dict[str, int], dict[str, float], str | None]:
    """Recover only a response model bound to the currently observed view.

    A planned or failed entry may already have reached the camera, so no later
    command is safe after a restart.  An observed model is reusable only when
    the current reference displacement agrees with its persisted terminal
    measurement.  The next command still carries the live frame precondition
    enforced by ``_Scan._move``.
    """
    responses: dict[str, np.ndarray] = {}
    directions: dict[str, int] = {}
    speeds: dict[str, float] = {}
    latest_model: dict[str, Any] | None = None
    small_probes = [entry for entry in trace if isinstance(entry, dict) and _small_return_probe(entry, return_epoch)]
    for entry in trace:
        if not isinstance(entry, dict):
            return responses, directions, speeds, "return_correction_trace_invalid"
        state = entry.get("state")
        if state in {"planned", "failed"}:
            return responses, directions, speeds, "return_correction_outcome_uncertain"
        if entry.get("response_qualified") is False and (
            isinstance(entry.get("reason"), str)
            or entry.get("kind") in {"probe", "direction_probe", "correction"}
        ):
            if len(small_probes) == 1 and entry is small_probes[0]:
                # Preserve the rejected gain in the ledger; it grants no response model.
                if entry is trace[-1] and np.linalg.norm(
                        np.asarray(entry["after_shift"]) - np.asarray(measurement[2:])) > 1:
                    return responses, directions, speeds, "return_response_view_changed"
                continue
            return responses, directions, speeds, "return_correction_previously_rejected"
        vector_value = entry.get("response_vector")
        if entry.get("response_qualified") is True and vector_value is None:
            if "return_epoch" in entry:
                return responses, directions, speeds, "return_response_model_invalid"
            continue
        if entry.get("response_qualified") is not True:
            continue
        if entry.get("return_epoch") != return_epoch:
            continue
        axis = entry.get("axis")
        direction = entry.get("response_direction")
        speed = entry.get("response_velocity")
        try:
            vector = np.asarray(vector_value, dtype=np.float64)
            numeric_speed = float(speed)
        except (TypeError, ValueError):
            return responses, directions, speeds, "return_response_model_invalid"
        if (
            axis not in {"pan", "tilt"}
            or isinstance(direction, bool)
            or direction not in {-1, 1}
            or vector.shape != (2,)
            or not np.isfinite(vector).all()
            or not np.isfinite(numeric_speed)
            or numeric_speed <= 0
        ):
            return responses, directions, speeds, "return_response_model_invalid"
        responses[axis] = vector
        directions[axis] = direction
        speeds[axis] = numeric_speed
        latest_model = entry
    if latest_model is None:
        return responses, directions, speeds, None
    after_shift = latest_model.get("after_shift")
    try:
        saved_shift = np.asarray(after_shift, dtype=np.float64)
    except (TypeError, ValueError):
        return responses, directions, speeds, "return_response_model_invalid"
    current_shift = np.asarray(measurement[2:], dtype=np.float64)
    if (
        saved_shift.shape != (2,)
        or not np.isfinite(saved_shift).all()
        or np.linalg.norm(current_shift - saved_shift) > CORRECTION_PRECONDITION_PIXELS
    ):
        return responses, directions, speeds, "return_response_view_changed"
    return responses, directions, speeds, None


def _return_history_failure(
    trace: list[dict[str, Any]], commands: list[dict[str, Any]]
) -> str | None:
    """Validate the durable physical-command history before another pulse."""
    if any(not isinstance(entry, dict) for entry in trace + commands):
        return "return_correction_trace_invalid"
    visual_commands = [
        entry
        for entry in commands
        if entry.get("modality") in {"visual_continuous", "visual_relative"}
    ]
    if len(visual_commands) != len(trace):
        return "return_correction_ledger_mismatch"
    for saved, command in zip(trace, visual_commands, strict=True):
        if any(saved.get(key) != command.get(key) for key in ("axis", "state")):
            return "return_correction_ledger_mismatch"
        if saved.get("state") in {"planned", "failed", "rejected"}:
            return "return_correction_outcome_uncertain"
    return None


def _qualified_response_counts(trace: list[dict[str, Any]], *, return_epoch: str) -> dict[str, int]:
    """Count only observed response samples usable in the current return.

    One image can establish a direction, but it cannot establish a linear
    displacement model.  The count is deliberately derived from the durable
    correction trace so a restart cannot reset this physical confidence.
    """
    counts = {"pan": 0, "tilt": 0}
    identities = {}
    for entry in trace:
        if (
            isinstance(entry, dict)
            and entry.get("return_epoch") == return_epoch
            and entry.get("response_qualified") is True
            and entry.get("axis") in counts
        ):
            axis = entry["axis"]
            identity = (entry.get("response_direction"), entry.get("response_velocity"))
            if identities.get(axis) != identity:
                counts[axis] = 0
            identities[axis] = identity
            counts[axis] += 1
    return counts


def correction_step(
    jacobian: np.ndarray,
    error: np.ndarray,
    *,
    maximum: float = MAXIMUM_NAVIGATION_PULSE_SECONDS,
    minimum: float = 0.0,
) -> np.ndarray:
    """Damped local error correction, in the measured signed pulse units."""
    if (
        jacobian.ndim != 2
        or jacobian.shape[0] != 2
        or not 1 <= jacobian.shape[1] <= 2
        or not np.isfinite(jacobian).all()
        or not np.isfinite(error).all()
    ):
        raise PanoramaCaptureError("visual_response_unavailable")
    singular = np.linalg.svd(jacobian, compute_uv=False)
    if singular.min() < 0.01 or singular.max() / singular.min() > 50:
        raise PanoramaCaptureError("visual_response_unavailable")
    regularization = max(1e-6, float(singular.max()) ** 2 * 0.001)
    command = -0.8 * np.linalg.solve(
        jacobian.T @ jacobian + regularization * np.eye(jacobian.shape[1]), jacobian.T @ error
    )
    command = np.clip(command, -maximum, maximum)
    for index, amount in enumerate(command):
        if 0 < abs(amount) < minimum:
            candidate = float(np.copysign(minimum, amount))
            # Quantize only if the observed local response predicts improvement.
            # This never changes velocity or pretends the motor is continuous.
            command[index] = candidate if np.linalg.norm(error + jacobian[:, index] * candidate) < np.linalg.norm(error) else 0
    return command


def _next_probe_seconds(previous: float) -> float:
    return min(.48, abs(previous) * 2)


def _minimum_pulse_improves(error: np.ndarray, delta: np.ndarray) -> bool:
    """Use the caller's image or angular units, including any off-axis motion."""
    residual = error + delta
    return bool(error @ residual >= -1e-12 and np.linalg.norm(residual) < np.linalg.norm(error))


def _startup_pulse_seconds(error: np.ndarray, observed_delta: np.ndarray,
                           observed_duration: float, stationary_duration: float, limit: float,
                           *, qualified_samples: int = 1) -> float:
    """Reuse finite directional response without treating startup as cruise speed."""
    if (not 0 <= stationary_duration < observed_duration
            or not np.isfinite([observed_duration, stationary_duration]).all()
            or not np.isfinite(observed_delta).all() or not np.any(observed_delta)):
        raise PanoramaCaptureError("visual_response_unavailable")
    if not np.isfinite(limit) or limit <= stationary_duration:
        raise PanoramaCaptureError("visual_control_resolution_unverified")
    if qualified_samples < 2:
        limit = min(limit, observed_duration)
    fraction = -.8 * float(error @ observed_delta) / float(observed_delta @ observed_delta)
    if not np.isfinite(fraction) or fraction <= 0:
        raise PanoramaCaptureError("visual_control_resolution_unverified")
    duration = stationary_duration + fraction * (observed_duration - stationary_duration)
    if limit < MINIMUM_CONTINUOUS_PULSE_SECONDS:
        raise PanoramaCaptureError("visual_control_resolution_unverified")
    if duration < MINIMUM_CONTINUOUS_PULSE_SECONDS:
        # Only time after the observed startup delay contributes to displacement.
        active = MINIMUM_CONTINUOUS_PULSE_SECONDS - stationary_duration
        delta = observed_delta * (active / (observed_duration - stationary_duration))
        if not _minimum_pulse_improves(error, delta):
            raise PanoramaCaptureError("visual_control_resolution_unverified")
    return float(np.clip(duration, MINIMUM_CONTINUOUS_PULSE_SECONDS, limit))


def observed_return_requalification(scanner: _Scan, comparison: dict) -> dict | None:
    """One exact observed pulse after a shorter correction under-responded.

    A deliberate recovery may remeasure this finite command, not resurrect its
    rejected derivative. The original command ledger and four-command budget remain.
    """
    checkpoint = scanner.checkpoint
    trace = checkpoint.get("return_corrections", [])
    commands = checkpoint.get("return_correction_commands", [])
    measurement = _visual_measurement(comparison)
    if (checkpoint.get("return_correction_state") != "rejected"
            or getattr(scanner, "physical_state", None) != "stopped"
            or scanner.capabilities.get("velocity_supported") is not True
            or not isinstance(trace, list) or not isinstance(commands, list)
            or not 3 <= len(trace) <= len(commands) < MAXIMUM_RETURN_CORRECTIONS
            or _return_history_failure(trace, commands) is not None
            or measurement is None or measurement[0] < .85
            or not 3 < measurement[1] <= MAXIMUM_LIVE_CENTER_ERROR_PIXELS
            or comparison.get("support_scope") != "distributed_scene"):
        return None
    first, second, weak = trace[-3:]
    epoch = weak.get("return_epoch")
    current_epoch = checkpoint.get("return_epoch")
    if (not isinstance(epoch, str) or not epoch or not isinstance(current_epoch, str) or not current_epoch
            or current_epoch == epoch
            or weak.get("reason") != "visual_response_unavailable" or weak.get("response_qualified") is not False
            or weak.get("kind") != "correction" or any(item.get("requalification") for item in trace)
            or any(type(item.get("correction_command_index")) is not int
                   or item["correction_command_index"] != index for index, item in enumerate(trace, 1))
            or any(item.get("response_qualified") is not True for item in trace[:-1])):
        return None
    try:
        axis, amount, speed = first["axis"], first["amount"], first["velocity"]
        error = np.asarray(measurement[2:])
        deltas = []
        for index, item in enumerate((first, second, weak)):
            before, after = np.asarray(item["before_shift"], float), np.asarray(item["after_shift"], float)
            if (item.get("return_epoch") != epoch or item.get("axis") != axis
                    or item.get("velocity") != speed or item.get("modality") != "visual_continuous"
                    or item.get("verified") is not True or item.get("before_match_verified") is not True
                    or item.get("match_verified") is not True or item.get("state") != "observed"
                    or before.shape != (2,) or after.shape != (2,)
                    or not np.isfinite([*before, *after, item["amount"], speed,
                        item["before_pixels"], item["after_pixels"], item["before_overlap"], item["after_overlap"]]).all()
                    or min(item["before_overlap"], item["after_overlap"]) < .85
                    or item["after_pixels"] >= item["before_pixels"] - .25
                    or np.linalg.norm(after) >= np.linalg.norm(before)):
                return None
            if index < 2 and (item["amount"] != amount or item["pulse_seconds"] != abs(amount)
                    or item.get("reason") is not None):
                return None
            deltas.append(after - before)
        if (axis not in {"pan", "tilt"} or scanner.capabilities.get("axes", {}).get(axis) is not True
                or speed not in FINE_CONTINUOUS_SPEEDS
                or not MINIMUM_CONTINUOUS_PULSE_SECONDS <= abs(weak["amount"]) < abs(amount) <= .15
                or np.sign(weak["amount"]) != np.sign(amount)
                or not .5 <= np.linalg.norm(deltas[-1]) < MINIMUM_QUALIFIED_RESPONSE_PIXELS
                or np.linalg.norm(error - np.asarray(weak["after_shift"])) > CORRECTION_PRECONDITION_PIXELS
                or abs(measurement[1] - weak["after_pixels"]) > CORRECTION_PRECONDITION_PIXELS):
            return None
        identities = [frame_identity(item.get("expected_frame_evidence")) for item in (first, second, weak)]
        if (any(identity is None for identity in identities)
                or len(set(identities)) != 3
                or frame_identity(first.get("after_frame_evidence")) != identities[1]
                or frame_identity(second.get("after_frame_evidence")) != identities[2]):
            return None
        movement = _visual_measurement(weak.get("motion_match", {}))
        if movement is None or movement[0] < .85 or not .5 <= movement[1] < 2.5:
            return None
        norms = [float(np.linalg.norm(delta)) for delta in deltas[:2]]
        predicted = [float(np.linalg.norm(error + delta)) for delta in deltas[:2]]
        if (min(norms) < 2 or max(norms) > min(norms) * 2
                or any(float(delta @ deltas[-1]) <= 0 for delta in deltas[:2])
                or max(predicted) + CORRECTION_PRECONDITION_PIXELS >= np.linalg.norm(error) * .8):
            return None
        return {"axis": axis, "amount": amount, "velocity": speed,
                "sample_commands": [first["correction_command_index"], second["correction_command_index"]],
                "rejected_command": weak["correction_command_index"], "previous_epoch": epoch,
                "predicted_errors_pixels": predicted}
    except (KeyError, TypeError, ValueError):
        return None


def _continuous_pulse_plan(
    response: np.ndarray, error: np.ndarray, requested_amount: float,
    *, measured_speed: float = DEFAULT_CONTINUOUS_PULSE_SPEED,
) -> tuple[float, float, float] | None:
    """Plan in seconds at the measured velocity, never scale another velocity's gain."""
    if (response.shape != (2,) or error.shape != (2,)
            or not np.isfinite(response).all() or not np.isfinite(error).all()
            or not np.isfinite(requested_amount) or abs(requested_amount) < .001
            or measured_speed not in FINE_CONTINUOUS_SPEEDS):
        return None
    direction = 1. if requested_amount > 0 else -1.
    duration = float(np.clip(abs(requested_amount), MINIMUM_CONTINUOUS_PULSE_SECONDS, .15))
    delta = response * direction * duration
    if abs(requested_amount) < MINIMUM_CONTINUOUS_PULSE_SECONDS and (
            not _minimum_pulse_improves(error, delta)
            or np.linalg.norm(delta) < MINIMUM_QUALIFIED_RESPONSE_PIXELS
            or np.linalg.norm(error + delta) > np.linalg.norm(error) - max(.25, np.linalg.norm(error) * .05)):
        return None
    return duration, measured_speed, direction * duration


def _unmeasured_fine_speed(capabilities: dict, axis: str, direction: int, measured_speed: float) -> float | None:
    return next((speed for speed in FINE_CONTINUOUS_SPEEDS
                 if speed < measured_speed and _exact_velocity_supported(
                     capabilities, {"pan": 0., "tilt": 0., axis: direction * speed})), None)


def _fine_correction_has_measured_response(
    axis: str, amount: float, error: np.ndarray, target: np.ndarray, trace: list[dict],
) -> bool:
    """Keep a measured correction when two recent coarse pulses agree.

    An initial weak probe or a reversal must still use the conservative fine
    planner. Only consecutive, same-direction, overlap-qualified corrections
    to this target can avoid splitting an already bounded legal pulse.
    """
    if (len(trace) < 2 or not np.isfinite(amount) or error.shape != (2,)
            or abs(amount) < MINIMUM_CONTINUOUS_PULSE_SECONDS):
        return False
    recent = trace[-2:]
    for item in recent:
        if (item.get("state") != "observed" or item.get("axis") != axis
                or item.get("kind") != "correction"
                or item.get("speed") != DEFAULT_CONTINUOUS_PULSE_SPEED
                or item.get("next_pulse_limit", 0) <= MAXIMUM_NAVIGATION_PULSE_SECONDS
                or item.get("target_ray") != np.asarray(target).tolist()
                or np.sign(item.get("amount", 0)) != np.sign(amount)
                or abs(amount) > abs(item.get("amount", 0))):
            return False
    responses = [np.asarray(item.get("response", []), dtype=float) for item in recent]
    if any(response.shape != (2,) or not np.isfinite(response).all() for response in responses):
        return False
    scale = min(float(np.linalg.norm(response)) for response in responses)
    return bool(scale >= .01 and np.linalg.norm(responses[0] - responses[1]) <= scale * .15
                and all(np.linalg.norm(error + response * amount) < np.linalg.norm(error)
                        for response in responses))


def _outbound_inverse_probe(
    checkpoint: dict[str, Any],
    error: np.ndarray,
    *,
    return_epoch: str,
    missing_axes: list[str],
) -> tuple[str, float, dict[str, Any]] | None:
    """Choose one direction probe from the causal outbound observation.

    This is deliberately only a direction probe: a camera may have backlash,
    so the inverse displacement is not promoted to a reusable response model
    until the resulting frame demonstrates improvement. A zero amount means
    the seed predicts no improving probe; None means no usable seed.
    """
    seed = checkpoint.get("return_outbound_seed")
    if not isinstance(seed, dict) or seed.get("return_epoch") != return_epoch:
        return None
    axis, direction = seed.get("axis"), seed.get("direction")
    try:
        duration = float(seed.get("duration_seconds"))
        overlap = float(seed.get("overlap"))
        displacement = float(seed.get("displacement"))
        shift = np.asarray(seed.get("observed_shift"), dtype=np.float64)
    except (TypeError, ValueError):
        return None
    if (
        axis not in missing_axes
        or isinstance(direction, bool)
        or direction not in {-1, 1}
        or not 0.05 <= duration <= 1.0
        or not np.isfinite((overlap, displacement)).all()
        or overlap < 0.85
        or displacement < MINIMUM_QUALIFIED_RESPONSE_PIXELS
        or shift.shape != (2,)
        or not np.isfinite(shift).all()
    ):
        return None
    # Unmeasured directions are dispatched as 80 ms probes below. Predict
    # that same command, rather than the shorter measured-correction floor.
    probe_seconds = 0.08
    inverse_delta = -shift * (probe_seconds / duration)
    current_norm = float(np.linalg.norm(error))
    improvement_limit = current_norm - max(0.25, current_norm * 0.01)
    amount = float(-direction * probe_seconds)
    if float(np.linalg.norm(error + inverse_delta)) > improvement_limit:
        # Native recall may land on the other side of the reference. If
        # neither direction can improve it, do not fall back to a blind probe.
        amount = (
            float(direction * probe_seconds)
            if float(np.linalg.norm(error - inverse_delta)) <= improvement_limit
            else 0.0
        )
    return axis, amount, {
        "axis": axis,
        "outbound_direction": direction,
        "duration_seconds": duration,
        "observed_shift": shift.tolist(),
    }


def reference_path(localizer: Any, start: str, target: str) -> list[str] | None:
    """A proposed route uses only previously verified photograph overlaps."""
    identifiers = {reference["id"] for reference in localizer.references}
    links = localizer.model.get("overlap_links", [])
    graph = {identifier: set() for identifier in identifiers}
    for link in links:
        if isinstance(link, list) and len(link) == 2 and all(item in graph for item in link):
            graph[link[0]].add(link[1])
            graph[link[1]].add(link[0])
    queue = deque([(start, [start])])
    seen = {start}
    while queue:
        node, path = queue.popleft()
        if node == target:
            return path
        for neighbor in sorted(graph.get(node, ())):
            if neighbor not in seen:
                seen.add(neighbor)
                queue.append((neighbor, [*path, neighbor]))
    return None


def select_prepared_preset(references: list[dict], point_id: str, revision: int | None) -> dict | None:
    """An explicit selection cannot fall back to a nearby view or another revision."""
    matches = [item for item in references if item["id"] == point_id
               and item["revision"] == revision and item["destination"]["kind"] == "preset"]
    return matches[0] if len(matches) == 1 else None


def _within_arrival_tolerance(lens, departure, ray):
    if departure is None:
        return False
    pixel = ray_to_image_pixel(ray, lens, rotation_matrix=departure["rotation_matrix"])
    if pixel is None:
        return False
    width = float(lens["width"])
    error = np.linalg.norm(np.asarray(pixel) - [lens["cx"], lens["cy"]])
    return error * min(width, ANALYSIS_WIDTH) / width <= MAXIMUM_LIVE_CENTER_ERROR_PIXELS


def _redundant_preset(lens, departure, record):
    # An automatic shortcut to the current view adds a round trip without
    # verifiable travel. Explicit recalls and absolute destinations are separate.
    destination = record.get("destination")
    return (isinstance(destination, dict) and destination.get("kind") == "preset"
            and _within_arrival_tolerance(lens, departure, record["ray"]))


def select_direct_native_reference(localizer: Any, ray: Any, references: list[dict], departure: dict | None = None) -> dict | None:
    """Select a qualified destination already centred on the requested ray.

    Native recall does not require the departure orientation. Only destinations
    within the existing image-space arrival tolerance qualify here; arbitrary
    travel still requires a located departure. Recall never certifies arrival.
    The caller supplies binding-qualified references and rebinds before moving.
    """
    try:
        target = np.asarray(ray, dtype=float)
        if (target.shape != (3,) or not np.isfinite(target).all()
                or abs(np.linalg.norm(target) - 1) > 1e-6
                or localizer.target_reference(target) is None):
            return None
        width = float(localizer.lens["width"])
        centre_pixel = np.asarray([localizer.lens["cx"], localizer.lens["cy"]], dtype=float)
        if width <= 0 or not np.isfinite([width, *centre_pixel]).all():
            return None
        if _within_arrival_tolerance(localizer.lens, departure, target):
            # A fresh stopped measurement still has to confirm arrival.
            return None
    except (KeyError, TypeError, ValueError):
        return None
    selected, best = None, MAXIMUM_LIVE_CENTER_ERROR_PIXELS
    for record in references:
        try:
            centre = np.asarray(record["ray"], dtype=float)
            rotation = _rotation_basis(record["rotation_matrix"])
            if (centre.shape != (3,) or not np.isfinite(centre).all()
                    or abs(np.linalg.norm(centre) - 1) > 1e-6
                    or np.linalg.norm(rotation[:, 2] - centre) > 1e-6
                    or record["destination"].get("preserve_zoom") is not True
                    or _redundant_preset(localizer.lens, departure, record)
                    or localizer.target_reference(centre) is None):
                continue
            pixel = ray_to_image_pixel(target, localizer.lens, rotation_matrix=record["rotation_matrix"])
            if pixel is None:
                continue
            error = float(np.linalg.norm(np.asarray(pixel) - centre_pixel) * min(width, ANALYSIS_WIDTH) / width)
            if np.isfinite(error) and error <= best:
                selected, best = record, error
        except (KeyError, TypeError, ValueError, np.linalg.LinAlgError):
            continue
    return selected


def select_native_reference(localizer: Any, located: dict | None, ray: Any, references: list[dict],
                            *, diagnostics: dict | None = None) -> dict | None:
    """Choose useful native travel in panorama rays, never motor coordinates."""
    target = np.asarray(ray, dtype=float)
    current = _rotation_basis(located["rotation_matrix"])[:, 2] if located is not None else None
    distance = float(np.arccos(np.clip(current @ target, -1, 1))) if current is not None else None
    diagnostic = diagnostics if diagnostics is not None else {}
    diagnostic.update(reason="no_advantageous_reference", current_distance_radians=distance,
                      candidates=len(references), insufficient_gain=0, unavailable_path=0, invalid_geometry=0)
    target_reference = localizer.target_reference(target)
    if target_reference is None:
        diagnostic["reason"] = "target_reference_unavailable"
        return None
    # One analysis pixel avoids subpixel recalls without imposing a travel ratio.
    scale = min(float(localizer.lens["width"]), ANALYSIS_WIDTH) / float(localizer.lens["width"])
    minimum_gain = float(np.arctan(1 / (min(localizer.lens["fx"], localizer.lens["fy"]) * scale)))
    diagnostic["minimum_gain_radians"] = minimum_gain
    if _within_arrival_tolerance(localizer.lens, located, target):
        diagnostic["reason"] = "already_within_arrival_tolerance"
        return None
    selected, best = None, distance if distance is not None else float("inf")
    for record in references:
        try:
            centre = np.asarray(record["ray"], dtype=float)
            rotation = _rotation_basis(record["rotation_matrix"])
            if (centre.shape != (3,) or not np.isfinite(centre).all()
                    or abs(np.linalg.norm(centre) - 1) > 1e-6
                    or np.linalg.norm(rotation[:, 2] - centre) > 1e-6):
                diagnostic["invalid_geometry"] += 1
                continue
            remaining = float(np.arccos(np.clip(centre @ target, -1, 1)))
            if remaining >= best or (distance is not None and distance - remaining <= minimum_gain):
                diagnostic["insufficient_gain"] += 1
                continue
            if _redundant_preset(localizer.lens, located, record):
                diagnostic["preset_already_in_view"] = diagnostic.get("preset_already_in_view", 0) + 1
                continue
            anchor = localizer.target_reference(centre)
            if anchor is None:
                diagnostic["unavailable_path"] += 1
                continue
            if (ray_to_image_pixel(target, localizer.lens, rotation_matrix=record["rotation_matrix"]) is None
                    and reference_path(localizer, anchor["id"], target_reference["id"]) is None):
                diagnostic["unavailable_path"] += 1
                continue
        except (KeyError, ValueError, TypeError):
            diagnostic["invalid_geometry"] += 1
            continue
        selected, best = record, remaining
    if selected is not None:
        diagnostic.update(reason="useful_native_approach", remaining_distance_radians=best)
    return selected


async def compatible_native_references(camera: Any, references: list[dict], *, diagnostics: dict | None = None) -> list[dict]:
    """Filter before ranking so a closer preset at another zoom cannot block a usable route."""
    if not any("optical_state" in point["destination"] for point in references):
        return references
    optics = await camera.navigation_optical_state()
    compatible = [
        point for point in references
        if "optical_state" not in point["destination"]
        or _return_optics_match(point["destination"]["optical_state"], optics)
    ]
    if diagnostics is not None:
        diagnostics["incompatible_optics"] = len(references) - len(compatible)
        if not compatible:
            diagnostics["reason"] = "no_compatible_reference"
    return compatible


def plan_native_approach(localizer: Any, departure: dict | None, ray: Any, references: list[dict],
                         *, diagnostics: dict | None = None) -> tuple[dict, Any, Literal["destination", "approach"]] | None:
    """Choose one prepared point and the ray to verify, without touching the motor."""
    if not references:
        return None
    reference = select_direct_native_reference(localizer, ray, references, departure)
    if reference is not None:
        if diagnostics is not None:
            diagnostics["reason"] = "qualified_native_destination"
        return reference, ray, "destination"
    if diagnostics is not None:
        diagnostics["reason"] = "no_advantageous_reference"
    reference = select_native_reference(localizer, departure, ray, references, diagnostics=diagnostics)
    if reference is None:
        return None
    return reference, reference["ray"], "approach"


class _ExpiredQualifiedFrame(PanoramaCaptureError):
    """Recognition established support, but cannot authorize movement yet."""

    def __init__(self):
        super().__init__("panorama_frame_not_recent")


class _TargetDispatchChanged(PanoramaCaptureError):
    def __init__(self, reason: str, frame_age_seconds: float, target_shift_pixels: float | None = None):
        super().__init__("attention_target_changed_before_dispatch")
        self.details = {"reason": reason, "frame_age_seconds": frame_age_seconds,
                        "target_shift_pixels": target_shift_pixels}



class MotionFrameObservations:
    """Latest-only visual pose preparation; never a Stop or arrival certificate.

    The scanner's synchronous offer does no localization and cannot hold up
    its Stop path. One worker and one replaceable pending frame bound memory
    and work. Close drains the worker before its localizer can be released.
    """

    def __init__(self, localizer: Any, records: list[dict], command: int, target_image_provider=None):
        self.localizer, self.records, self.command = localizer, records, command
        self.target_image_provider = target_image_provider
        self.target_inputs = None
        self.pending = None
        self.latest = None
        self.qualified_rate = None
        self.worker = None
        self.closed = False
        self.identity = None
        self.last_sequence = -1
        self.last_offered = -float("inf")

    def offer(self, frame: dict) -> None:
        if self.closed:
            return
        identity = frame_identity(frame.get("capture_evidence"))
        now = time.monotonic()
        received = frame.get("received_monotonic")
        if (identity is None or type(received) not in (int, float)
                or not 0 <= now - received <= 1):
            return
        if self.identity is not None and identity[:2] != self.identity:
            # A decoder change invalidates this movement window. The caller
            # must qualify the next operation instead of joining two epochs.
            self.closed = True
            self.pending = None
            return
        self.identity = identity[:2]
        if identity[2] <= self.last_sequence or now - self.last_offered < .1:
            return
        self.last_sequence, self.last_offered = identity[2], now
        self.pending = {**frame, "capture_evidence": deepcopy(frame["capture_evidence"]),
                        "motion_observation_offered_monotonic": now}
        if frame.get("image_geometry") is not None:
            self.pending["image_geometry"] = deepcopy(frame["image_geometry"])
        if self.target_image_provider is not None:
            try:
                # Pin the seed before localization can outlast another detector update.
                self.pending["target_image_seed"] = self.target_image_provider()
            except Exception:
                self.pending["target_image_unavailable"] = True
        if self.worker is None or self.worker.done():
            self.worker = asyncio.create_task(self._run())

    async def _run(self) -> None:
        while self.pending is not None and not self.closed:
            frame, self.pending = self.pending, None
            started = time.monotonic()
            if not 0 <= started - frame["received_monotonic"] <= 1:
                continue
            record = {"kind": "visual_motion_observation", "command": self.command,
                "arrival_verified": False, "capture_evidence": frame["capture_evidence"],
                "frame_received_monotonic": frame["received_monotonic"],
                "frame_offered_monotonic": frame["motion_observation_offered_monotonic"],
                "observation_started_monotonic": started,
                "physical_capture_verified": False, "timing_basis": "local_observation",
                "localization_model_sha256": getattr(self.localizer, "model_digest", None)}
            try:
                located = await asyncio.to_thread(
                    self.localizer.locate,
                    frame["image"], frame["capture_evidence"],
                    **({"image_geometry": frame["image_geometry"]} if frame.get("image_geometry") else {}),
                )
                record.update(status=located.get("status"), reason=located.get("reason"))
                if located.get("status") == "localized" and located.get("capture_evidence") != frame["capture_evidence"]:
                    record.update(status="unlocalized", reason="panorama_frame_binding_mismatch")
                elif located.get("status") == "localized":
                    ray = _rotation_basis(located["rotation_matrix"])[:, 2]
                    geometry = arrival_frame_geometry(frame, located, self.localizer.lens, ray)
                    if geometry is not None and not self.closed:
                        geometry["source_binding"] = deepcopy(getattr(self.localizer, "source_binding", None))
                        record["frame_geometry"] = geometry
                        if frame.get("image_geometry") is not None:
                            record["image_geometry"] = deepcopy(frame["image_geometry"])
                    else:
                        reason = ("panorama_frame_not_recent"
                            if not 0 <= time.monotonic() - frame["received_monotonic"] <= 1
                            else "motion_frame_geometry_unqualified")
                        record.update(status="unlocalized", reason=reason)
            except Exception:
                # Optional preparation must not alter physical cleanup or leak
                # arbitrary exception text into persisted diagnostics.
                record.update(status="unlocalized", reason="motion_observation_failed")
            record["observation_finished_monotonic"] = time.monotonic()
            record["elapsed_seconds"] = record["observation_finished_monotonic"] - started
            if not self.closed:
                self.latest = record
                self.records.append(record)
                del self.records[:-32]
            # Publish pose first; optional pixel diagnostics cannot withhold feedback.
            if self.target_image_provider is not None and not self.closed:
                try:
                    seed = frame.get("target_image_seed")
                    if frame.get("target_image_unavailable"):
                        record["target_flow"] = {"status": "unavailable", "reason": "target_image_provider_unavailable"}
                    if seed is not None:
                        started_flow = time.monotonic()
                        flow = await asyncio.to_thread(lambda: seed.measure(frame, now=time.time(),
                            frame_geometry=record.get("frame_geometry"),
                            retain_inputs=(lambda inputs: self._retain_target_inputs(inputs, record.get("frame_geometry")))
                            if self.target_inputs is None else None))
                        flow["measurement_elapsed_seconds"] = time.monotonic()-started_flow
                        if not self.closed:
                            record["target_flow"] = flow
                except Exception:
                    if not self.closed:
                        record["target_flow"] = {"status": "unavailable", "reason": "target_image_measurement_failed"}

    def _retain_target_inputs(self, records, frame_geometry=None) -> None:
        if not self.closed and self.target_inputs is None:
            self.target_inputs = [(pixels.copy(), deepcopy(record)) for pixels, record in records]
            current = self.target_inputs[1][1]
            if isinstance(frame_geometry, dict) and all(
                    frame_geometry.get("capture_evidence", {}).get(key) == value
                    for key, value in current["capture_evidence"].items()):
                current["frame_geometry"] = deepcopy(frame_geometry)

    async def preserve_target_inputs(self, scanner) -> dict | None:
        inputs, self.target_inputs = self.target_inputs, None
        if inputs is None:
            return None
        if not self.closed or self.worker is not None and not self.worker.done() or scanner.physical_state != "stopped":
            return {"replay_unavailable": "control_not_stopped"}
        from .panorama_scan import _AttemptDiagnostic
        attempt = _AttemptDiagnostic("target_flow")
        attempt.value.update(outcome="diagnostic_only", navigation_command=self.command, frame_count=len(inputs))
        try:
            for pixels, record in inputs:
                attempt.retain_pixels(pixels, record)
            await scanner._preserve_replay(attempt)
        except Exception:
            return {"replay_unavailable": "target_input_write_failed"}
        return {key: attempt.value[key] for key in ("replay_id", "replay_unavailable", "replay_truncated") if key in attempt.value}

    async def close(self) -> None:
        self.closed = True
        self.pending = None
        if self.worker is not None:
            cancelled = False
            while not self.worker.done():
                try:
                    await asyncio.shield(self.worker)
                except asyncio.CancelledError:
                    cancelled = True
            if cancelled:
                raise asyncio.CancelledError
            self.worker.result()


class VisualNavigator:
    def __init__(self, scanner: _Scan, localizer: Any, *, maximum_commands: int = MAXIMUM_NAVIGATION_COMMANDS,
                 stable_frame_observer: Callable[[dict], None] | None = None):
        self.scanner, self.localizer = scanner, localizer
        self.stable_frame_observer = stable_frame_observer
        self.target_image_provider = None
        self.commands = 0
        self.maximum_commands = min(MAXIMUM_NAVIGATION_COMMANDS, maximum_commands)
        self.command_reservation: Callable[[], dict | None] | None = None
        self.fixed_point_guard: Callable[[], None] | None = None
        self.fixed_point_stop: Callable[[], Awaitable[None]] | None = None
        self.response: dict[str, np.ndarray] = {}
        self.response_rotations: dict[str, np.ndarray] = {}
        self.trace: list[dict[str, Any]] = []
        self.prior_probe_observations: list[dict[str, Any]] = []
        self.probe_starts: list[dict[str, Any]] = []
        self._direction_localization: tuple | None = None
        self._qualified_frame: tuple | None = None
        self.dispatch_guard: Callable[[], None] | None = None
        self.route_origin_frame: dict | None = None
        self.observation_guard: Callable[[], None] | None = None
        self.motion_feedback_target: Callable[[], tuple[Any, float]] | None = None
        self.following_seconds: float | None = None
        self.motion_prediction: Callable[[dict, float | None], tuple | None] | None = None
        self.following_observer: Callable[[dict], None] | None = None
        self.following_capture = None
        self.last_pulse_feedback_stop = None
        self.localization_replay = LocalizationReplay()
        self.probe_durations: dict[str, float] = {}
        self.last_pulse_stationary = False
        self.pulse_limits: dict[str, float] = {}
        self.pulse_capacity: dict[str, dict] = {}
        self.last_pulse_match: dict[str, Any] = {}
        self.direction_responses: dict[tuple[str, int], tuple[float, np.ndarray]] = {}
        self.stationary_durations: dict[tuple[str, int], float] = {}
        self.direction_response_samples: dict[tuple[str, int], int] = {}

    def _reserve_command(self) -> dict:
        if self.commands >= self.maximum_commands:
            raise PanoramaCaptureError("visual_navigation_budget_exhausted")
        receipt = self.command_reservation() if self.command_reservation is not None else None
        if self.command_reservation is not None and not isinstance(receipt, dict):
            raise PanoramaCaptureError("visual_navigation_budget_exhausted")
        self.commands += 1
        return {"campaign_budget": receipt} if receipt is not None else {}

    async def prepare_stopped_view(self) -> dict:
        """Read position while qualifying the stopped image, before any pulse."""
        self.scanner._check()
        if self.scanner.physical_state != "stopped":
            raise PanoramaCaptureError("stop_unconfirmed")
        observation = asyncio.create_task(self.locate())
        try:
            self.scanner.last_pose = await self.scanner.camera.position()
            located = await observation
            # Readback can finish well after localization. A subsequently
            # acquired baseline cannot make that original pose younger.
            if self._fixed_point_needs_refresh():
                self.scanner.last_frame = await self.refresh_fixed_point_frame(self.fixed_point_stop)
                return await self._locate_current()
            return located
        finally:
            if not observation.done():
                observation.cancel()
            await asyncio.gather(observation, return_exceptions=True)

    def _record_timing(self, stage: str, started: float, **details: Any) -> None:
        records = self.scanner.checkpoint.setdefault("navigation_observation_timings", [])
        records.append({"stage": stage, "commands": self.commands,
                        "elapsed_seconds": time.monotonic() - started, **details})
        del records[:-96]

    async def locate(self) -> dict[str, Any]:
        for attempt in range(3):
            try:
                return await self._locate_current()
            except PanoramaCaptureError as error:
                if attempt == 2 and isinstance(error, _ExpiredQualifiedFrame):
                    # A newly recovered anchor can qualify a fresh image cheaply.
                    # Allow one verification, never the expired pose itself and
                    # never a further retry if this fresh observation also fails.
                    self.scanner.last_frame = await self._renew_localization_frame(error)
                    return await self._locate_current()
                if attempt == 2 or error.code not in {
                    "panorama_visual_localization_failed", "panorama_visual_support_insufficient",
                    "panorama_frame_not_recent",
                }:
                    raise
                # Observe again while stopped; never reuse the last good pose or
                # issue a movement to recover localization. Ambiguity stays fatal.
                self.scanner.last_frame = await self._renew_localization_frame(error)
        raise PanoramaCaptureError("panorama_visual_localization_failed")

    def _fixed_point_needs_refresh(self) -> bool:
        if self.fixed_point_stop is None:
            return False
        frame = self.scanner.last_frame or {}
        received = _finite(frame.get("received_monotonic"))
        now = time.monotonic()
        if received is None or received > now:
            raise PanoramaCaptureError("panorama_frame_not_recent")
        return now - received > FIXED_POINT_PLANNING_SECONDS

    async def refresh_fixed_point_frame(self, confirm: Callable[[], Awaitable[None]] | None) -> dict:
        """Renew a stopped view, never the timestamp or the preceding command."""
        previous = self.scanner.last_frame
        identity = frame_identity(previous.get("capture_evidence"))
        if confirm is None or identity is None:
            raise PanoramaCaptureError("frame_identity_unverified")
        await confirm()
        started = time.monotonic()
        frame = await self.scanner.refresh_stopped_frame()
        current = frame_identity(frame.get("capture_evidence"))
        received = _finite(frame.get("received_monotonic"))
        prior = _finite(previous.get("received_monotonic"))
        if (current is None or current[:2] != identity[:2] or current[2] <= identity[2]
                or received is None or prior is None or received <= prior):
            raise PanoramaCaptureError("frame_identity_unverified")
        # The scanner can fall back to a new stationary window. Even a
        # perfectly still replacement must still depict the departure view.
        # The endpoint barrier already ran the distributed matcher on this
        # exact pair. Reuse only that result, never its narrow fallback.
        checked = getattr(self.scanner, "last_refresh_match", None)
        if (checked and not callable(getattr(self.scanner, "return_comparator", None))
                and frame_identity(checked[0]) == identity and frame_identity(checked[1]) == current
                and checked[2].get("support_scope") == "distributed_scene"):
            match = checked[2]
        else:
            match = await _return_match(self.scanner, previous["image"], frame["image"])
        if not _return_confirmed(match, CORRECTION_PRECONDITION_PIXELS):
            raise PanoramaCaptureError("visual_origin_changed")
        await confirm()
        if not 0 <= time.monotonic() - received <= MAX_CORRECTION_FRAME_AGE_SECONDS:
            raise PanoramaCaptureError("panorama_frame_not_recent")
        self._record_timing("fixed_point_refresh", started, previous_sequence=identity[2], sequence=current[2])
        return frame

    async def _renew_localization_frame(self, error: PanoramaCaptureError) -> dict:
        # Recognition may outlive the image while the motor remains stopped.
        # Extend that observed endpoint through newer, matching decoder frames;
        # the scanner falls back to full stability qualification on any change.
        # Failed geometry is not an endpoint-continuity shortcut.
        if (isinstance(error, _ExpiredQualifiedFrame)
                and getattr(self.scanner, "physical_state", None) == "stopped"):
            if self.fixed_point_stop is not None:
                return await self.refresh_fixed_point_frame(self.fixed_point_stop)
            return await self.scanner.refresh_stopped_frame()
        return await self.scanner._reference_window()

    async def _locate_current(self) -> dict[str, Any]:
        qualified, self._qualified_frame = self._qualified_frame, None
        self._direction_localization = None
        self.scanner._check()
        frame = self.scanner.last_frame
        if frame is None:
            raise PanoramaCaptureError("panorama_frame_unavailable")
        # A repeated lookup can use the original cached decision in milliseconds.
        # Do not open another stationary window before the actual one-second
        # fence. The same fence is checked after lookup and before every pulse;
        # slow recognition can still expire this frame and require observation.
        if not 0 <= time.monotonic() - frame.get("received_monotonic", 0) <= 1.0:
            started = time.monotonic()
            completed = False
            try:
                if (qualified is not None and qualified[0] is frame and qualified[1] == self.commands
                        and getattr(self.scanner, "physical_state", None) == "stopped"
                        and qualified[2] == getattr(self.scanner, "last_stop_receipt", None)):
                    # A just-qualified image can age between callers; renew its observed endpoint, never its timestamp.
                    if await self.scanner.camera.stop_receipt_is_current(qualified[2]) is not True:
                        raise PanoramaCaptureError("stop_unconfirmed")
                    self.scanner._check()
                    frame = await self.scanner.refresh_stopped_frame()
                    self.scanner._check()
                    if await self.scanner.camera.stop_receipt_is_current(qualified[2]) is not True:
                        raise PanoramaCaptureError("stop_unconfirmed")
                    self.scanner._check()
                else:
                    frame = await self.scanner._reference_window()
                self.scanner.last_frame = frame
                completed = True
            finally:
                self._record_timing("localization_reference_refresh", started, completed=completed)
        started = time.monotonic()
        initial_age = started - frame.get("received_monotonic", 0)
        result = await asyncio.to_thread(
            getattr(self.localizer, "locate_diagnostic", self.localizer.locate),
            frame["image"], frame.get("capture_evidence", {})
        )
        # Keep compact raw observations in the existing bounded timing record.
        # They are not a calibrated pair: localization can outlive its frame,
        # and position may precede a refreshed image or lack a native axis.
        pose = getattr(self.scanner, "last_pose", None) or {}
        observation = {
            "rotation_matrix": deepcopy(result.get("rotation_matrix")),
            "capture_evidence": deepcopy(frame.get("capture_evidence", {})),
            "frame_received_monotonic": frame.get("received_monotonic"),
            "localized_monotonic": time.monotonic(),
            "physical_state": getattr(self.scanner, "physical_state", None),
            "position": deepcopy({key: pose[key] for key in (
                "pan", "tilt", "zoom", "native_pan", "native_tilt", "pan_tilt_space",
                "zoom_space", "move_status", "error", "observed_monotonic",
                "position_provenance", "native_position_unavailable",
            ) if key in pose}),
            "calibrated_pair": False,
        }
        self._record_timing("localization", started, initial_frame_age_seconds=initial_age,
                            final_frame_age_seconds=time.monotonic() - frame.get("received_monotonic", 0),
                            status=result.get("status"), reason=result.get("reason"),
                            photometry=result.get("diagnostics", {}).get("photometry"),
                            localizer_timing=result.get("diagnostics", {}).get("call_timing"),
                            observation=observation)
        self.localization_replay.observe(frame, result, elapsed_seconds=time.monotonic() - started)
        result = {key: value for key, value in result.items() if key != "diagnostics"}
        if result.get("status") != "localized":
            raise PanoramaCaptureError(result.get("reason", "panorama_visual_localization_failed"))
        if not 0 <= time.monotonic() - frame.get("received_monotonic", 0) <= 1.0:
            raise _ExpiredQualifiedFrame()
        rotation = np.asarray(result["rotation_matrix"])
        for axis, observed_rotation in list(self.response_rotations.items()):
            angle = np.arccos(
                np.clip((np.trace(observed_rotation.T @ rotation) - 1) / 2, -1, 1)
            )
            if angle > np.radians(MAXIMUM_RESPONSE_VIEW_CHANGE_DEGREES):
                self.response.pop(axis, None)
                self.response_rotations.pop(axis, None)
                self.pulse_limits.pop(axis, None)
                self.pulse_capacity.pop(axis, None)
                for direction in (-1, 1):
                    self.direction_responses.pop((axis, direction), None)
                    self.direction_response_samples.pop((axis, direction), None)
                    self.stationary_durations.pop((axis, direction), None)
                self.scanner.checkpoint.setdefault("navigation_response_invalidations", []).append({
                    "commands": self.commands,
                    "axis": axis,
                    "reason": "view_rotation_exceeded",
                    "angle_degrees": float(np.degrees(angle)),
                })
        for axis in list(self.pulse_capacity):
            self.pulse_limits[axis] = self._retained_pulse_limit(axis, result)
        if (frame is self.scanner.last_frame and getattr(self.scanner, "physical_state", None) == "stopped"
                and frame.get("image_geometry") is None):
            self._direction_localization = (frame, result, frame_identity(frame.get("capture_evidence")),
                frame.get("received_monotonic"), self.commands)
        if (frame is self.scanner.last_frame and getattr(self.scanner, "physical_state", None) == "stopped"
                and isinstance(getattr(self.scanner, "last_stop_receipt", None), dict)):
            self._qualified_frame = (frame, self.commands, deepcopy(self.scanner.last_stop_receipt))
        return result

    def _error(self, ray: Any, located: dict) -> np.ndarray:
        local = _rotation_basis(located["rotation_matrix"]).T @ np.asarray(ray)
        if local[2] <= 0.1:
            raise PanoramaCaptureError("visual_route_unavailable")
        return np.arctan2(local[:2], local[2])

    def _response_pixel_delta(self, before: np.ndarray, after: np.ndarray) -> float:
        return float(np.linalg.norm((np.tan(after) - np.tan(before))
            * np.array([self.localizer.lens["fx"], self.localizer.lens["fy"]])
            * ANALYSIS_WIDTH / self.localizer.lens["width"]))

    async def observe_native_reference(
        self, destination: dict, *, route_stop_candidate: Callable[[dict], bool] | None = None,
    ) -> str | None:
        """Recall once and observe a stopped endpoint; callers still qualify optics and location."""
        self.scanner._check()
        transition_estimator = getattr(self.localizer, "calibrated_transition", None)
        observer = getattr(self, "stable_frame_observer", None)
        guard = getattr(self, "dispatch_guard", None)
        try:
            result = await self.scanner._move(
                lambda: self.scanner.camera.return_to(destination), allow_stationary=True,
                target={axis: destination[axis] for axis in ("pan", "tilt")}
                if destination.get("kind") == "absolute" else None,
                **({"transition_estimator": transition_estimator} if callable(transition_estimator) else {}),
                **({"stable_frame_observer": observer} if observer else {}),
                **({"observation_guard": guard} if guard else {}),
                **({"route_stop_candidate": route_stop_candidate} if route_stop_candidate else {}),
                **({"expected_frame": self.route_origin_frame}
                   if route_stop_candidate and self.route_origin_frame is not None else {}),
            )
        except PanoramaCaptureError as failure:
            if failure.code not in {"motion_not_observed", "stability_timeout"}:
                raise
            reason = failure.code
        else:
            self.scanner.last_frame = result.get("observation_frame", result["frame"])
            self.scanner.last_pose = result.get("pose", {})
            if self.scanner.physical_state != "stopped":
                raise PanoramaCaptureError("stop_unconfirmed")
            if result.get("stable") is True:
                return None
            if result.get("stationary") is not True:
                raise PanoramaCaptureError("stop_unconfirmed")
            reason = "stationary_boundary_observed"
        # Missing transition evidence permits a fresh stop observation, never another recall.
        await self.scanner._confirm_stop(reuse_accepted=True)
        self.scanner._check()
        if guard:
            guard()
        if self.scanner.physical_state != "stopped":
            raise PanoramaCaptureError("stop_unconfirmed")
        return reason

    @staticmethod
    def _reference_target(ray: Any) -> np.ndarray:
        target = np.asarray(ray, dtype=float)
        if target.shape != (3,) or not np.isfinite(target).all() or not np.isclose(np.linalg.norm(target), 1):
            raise PanoramaCaptureError("visual_target_unreachable")
        return target

    def _check_stopped_frame(self) -> None:
        self.scanner._check()
        if self.scanner.physical_state != "stopped":
            raise PanoramaCaptureError("stop_unconfirmed")
        if (not self.scanner.last_frame
                or not 0 <= time.monotonic() - self.scanner.last_frame.get("received_monotonic", 0) <= 1):
            raise PanoramaCaptureError("panorama_frame_not_recent")

    async def _measure_reference(self, target: np.ndarray) -> tuple[dict, dict]:
        for attempt in range(2):
            self.scanner._check()
            located = await self.locate()
            try:
                measurement = await self._target_measurement(target, located)
                break
            except _ExpiredQualifiedFrame as error:
                if attempt == 1:
                    raise
                # Renew the observation only. Expiry never authorizes another recall.
                self.scanner.last_frame = await self._renew_localization_frame(error)
        error = measurement.get("center_error_pixels") if isinstance(measurement, dict) else None
        if type(error) not in (int, float) or not np.isfinite(error) or error < 0:
            raise PanoramaCaptureError("visual_native_reference_unconfirmed")
        return located, measurement

    def _route_geometry(self, frame: dict, target: np.ndarray, located: dict,
                        departure: tuple[str, int, int] | None) -> dict:
        current = frame_identity(frame.get("capture_evidence"))
        if (current is None or located.get("capture_evidence") != frame.get("capture_evidence")
                or (departure is not None and (current[:2] != departure[:2] or current[2] <= departure[2]))):
            raise PanoramaCaptureError("frame_identity_unverified")
        geometry = arrival_frame_geometry(frame, located, self.localizer.lens, target)
        if located.get("status") != "localized" or geometry is None:
            raise PanoramaCaptureError("panorama_visual_support_insufficient")
        return geometry

    def _route_arrival(self, target: np.ndarray, located: dict, measurement: dict,
                       departure: tuple[str, int, int] | None = None) -> dict:
        self._check_stopped_frame()
        geometry = self._route_geometry(self.scanner.last_frame, target, located, departure)
        # Only a known, stopped endpoint can be distinguished from uncertain motion.
        if measurement["center_error_pixels"] > MAXIMUM_LIVE_CENTER_ERROR_PIXELS:
            raise PanoramaCaptureError("visual_route_off_center")
        return self._arrival_evidence(target, measurement, geometry)

    async def verify_stopped_view(self, ray: Any, *, destination: dict | None = None,
                                  after: tuple[str, int, int] | None = None) -> dict:
        """Check the current guard view without reserving or issuing a movement."""
        self.scanner._check()
        if self.scanner.physical_state != "stopped":
            raise PanoramaCaptureError("stop_unconfirmed")
        target = self._reference_target(ray)
        visual_policy = None
        if destination is not None:
            visual_policy = validate_reference_optical_policy(destination, self.localizer)
            if visual_policy is None:
                await self.scanner.camera.verify_return_optical_state(destination)
        located, measurement = await self._measure_reference(target)
        if visual_policy is not None:
            validate_reference_visual_optics(destination, self.localizer, self.scanner, target, located,
                                             from_localization=True)
        return self._route_arrival(target, located, measurement, after)

    async def approach_reference(
        self, destination: dict, ray: Any, *,
        purpose: Literal["destination", "approach", "recall", "route"] = "destination",
    ) -> dict:
        """Observe a native point; only a destination needs its centre refined.

        A route requires verified arrival on the native command alone.
        The caller owns reference selection/provenance and the operation's
        existing finally/Stop path. A native receipt is never arrival evidence.
        """
        self.scanner._check()
        if purpose not in {"destination", "approach", "recall", "route"}:
            raise PanoramaCaptureError("native_reference_purpose_invalid")
        target = self._reference_target(ray)
        visual_policy = validate_reference_optical_policy(destination, self.localizer)

        if self.commands >= self.maximum_commands:
            raise PanoramaCaptureError("visual_navigation_budget_exhausted")
        if self.scanner.physical_state != "stopped":
            raise PanoramaCaptureError("stop_unconfirmed")
        if self.scanner.last_frame and time.monotonic() - self.scanner.last_frame.get("received_monotonic", 0) > 1:
            self.scanner.last_frame = await self.scanner.refresh_stopped_frame()
        self._check_stopped_frame()
        departure = frame_identity(self.scanner.last_frame.get("capture_evidence"))
        # A pinned optical approach may ask for Stop when the two centre
        # tolerances overlap. It cannot certify the requested frame or a return.
        approach = purpose == "approach" and self.route_origin_frame is not None
        route = purpose == "route" or approach
        stop_radius = MAXIMUM_LIVE_CENTER_ERROR_PIXELS * (2 if approach else 1)
        if route and departure is None:
            raise PanoramaCaptureError("frame_identity_unverified")
        started = time.monotonic()
        elapsed_seconds = {}
        reservation = self._reserve_command()
        step = {**reservation, "command": self.commands, "kind": "native_reference", "state": "pending",
                "target_ray": target.tolist(), "destination_kind": destination.get("kind"), "purpose": purpose,
                "elapsed_seconds": elapsed_seconds}
        self.trace.append(step)
        self.scanner.checkpoint["navigation_commands"] = self.trace
        await self.scanner._persist()
        self.scanner._check()
        # A recall may reverse either axis. Old local pulse gains must not
        # authorize refinement after an uncertain or completed native move.
        self.response.clear()
        self.response_rotations.clear()
        self.direction_responses.clear()
        self.direction_response_samples.clear()
        self.stationary_durations.clear()
        self.pulse_limits.clear()
        self.pulse_capacity.clear()
        def at_route_target(frame: dict) -> bool:
            # This only requests Stop. Arrival is measured anew on a stopped frame.
            located = self.localizer.locate(frame["image"], frame["capture_evidence"])
            geometry = self._route_geometry(frame, target, located, departure)
            measurement = localized_axis_measurement(target, self.localizer.lens, geometry)
            return measurement is not None and measurement["center_error_pixels"] <= stop_radius

        observation_error = await self.observe_native_reference(
            destination, route_stop_candidate=at_route_target
            if route and destination.get("kind") == "preset" else None)
        if observation_error:
            step["transition_observation_error"] = observation_error
            elapsed_seconds["stopped_endpoint_observed"] = time.monotonic() - started
        else:
            elapsed_seconds["movement_observed"] = time.monotonic() - started
        # Native telemetry and frame renewal overlap. Visual-only optics are
        # qualified below, never by treating missing telemetry as a fixed lens.
        observation = asyncio.create_task(self.scanner.refresh_stopped_frame())
        try:
            if visual_policy is None:
                await self.scanner.camera.verify_return_optical_state(destination)
                elapsed_seconds["optical_state_verified"] = time.monotonic() - started
            self.scanner._check()
            self.scanner.last_frame = await observation
        finally:
            if not observation.done():
                observation.cancel()
            await asyncio.gather(observation, return_exceptions=True)
        elapsed_seconds["stopped_frame_refreshed"] = time.monotonic() - started
        if purpose == "recall":
            # A manual preset recalls a native destination. Its observed stop
            # does not certify image alignment or authorize a corrective pulse.
            self._check_stopped_frame()
            step.update(state="observed", verified=False, arrival_verified=False,
                        localization_status="not_requested", refinement_commands=0,
                        capture_evidence=deepcopy(self.scanner.last_frame.get("capture_evidence", {})))
            await self.scanner._persist()
            self.scanner._check()
            return deepcopy(step)
        located, measurement = await self._measure_reference(target)
        elapsed_seconds["target_measured"] = time.monotonic() - started
        optical_validation = None
        if visual_policy is not None:
            optical_validation = validate_reference_visual_optics(destination, self.localizer, self.scanner, target,
                located, from_localization=True)
            step["native_optical_validation"] = deepcopy(optical_validation)
        native_commands = self.commands
        step.update(native_measurement=deepcopy(measurement),
                    native_rotation_matrix=deepcopy(located.get("rotation_matrix")),
                    native_capture_evidence=deepcopy(self.scanner.last_frame.get("capture_evidence", {})),
                    refinement_commands=0)
        arrival = None
        if route:
            try:
                if approach:
                    self._check_stopped_frame()
                    self._route_geometry(self.scanner.last_frame, target, located, departure)
                    if measurement["center_error_pixels"] > stop_radius:
                        raise PanoramaCaptureError("visual_route_off_center")
                else:
                    arrival = self._route_arrival(target, located, measurement, departure)
            except PanoramaCaptureError as failure:
                step.update(state="failed", failure_code=failure.code, verified=False, arrival_verified=False)
                await self.scanner._persist()
                raise
        if purpose == "destination" and measurement["center_error_pixels"] > MAXIMUM_LIVE_CENTER_ERROR_PIXELS:
            step["state"] = "refining"
            await self.scanner._persist()
            try:
                self.scanner._check()
                if self.commands >= self.maximum_commands:
                    raise PanoramaCaptureError("visual_navigation_budget_exhausted")
                # The ordinary navigator requalifies each image and spends the
                # same command budget; the native offset is never a learned gain.
                refined = await self.aim(target, maximum_error_pixels=MAXIMUM_LIVE_CENTER_ERROR_PIXELS)
                self.scanner._check()
                measurement = refined.get("measurement") or {}
                final_error = measurement.get("center_error_pixels")
                if (refined.get("verified") is not True
                        or refined.get("kind") != "visual_aim_verified"
                        or type(final_error) not in (int, float)
                        or not 0 <= final_error <= MAXIMUM_LIVE_CENTER_ERROR_PIXELS
                        or not np.array_equal(refined.get("target_ray"), target)
                        or refined.get("capture_evidence") != self.scanner.last_frame.get("capture_evidence", {})):
                    raise PanoramaCaptureError("visual_native_reference_unconfirmed")
                self._check_stopped_frame()
                if visual_policy is not None:
                    optical_validation = validate_reference_visual_optics(
                        destination, self.localizer, self.scanner, target, refined.get("frame_geometry"))
                elapsed_seconds["refinement_verified"] = time.monotonic() - started
            except BaseException as failure:
                interrupted = isinstance(failure, (asyncio.CancelledError, _Stopped))
                step.update(state="interrupted" if interrupted else "failed",
                            failure_code=getattr(failure, "code", "capture_cancelled"
                                if interrupted else "native_refinement_failed"),
                            refinement_commands=self.commands - native_commands)
                await self.scanner._persist()
                raise
        if purpose == "approach":
            self._check_stopped_frame()
        else:
            self.scanner._check()
        verified = purpose in {"destination", "route"}
        step.update(state="observed", verified=verified, arrival_verified=verified,
                    measurement=deepcopy(measurement),
                    capture_evidence=deepcopy(self.scanner.last_frame.get("capture_evidence", {})),
                    refinement_commands=self.commands - native_commands)
        if optical_validation is not None:
            step["optical_validation"] = optical_validation
        await self.scanner._persist()
        self.scanner._check()
        return arrival if arrival is not None else deepcopy(step)

    def _motion_stop_reason(self, observer: MotionFrameObservations, axis: str, direction: int) -> str | None:
        """Interrupt an obsolete correction, never certify arrival or learn a gain."""
        if self.motion_feedback_target is None:
            return None
        if observer.closed:
            return "visual_feedback_capture_changed"
        # Validate the live target even while the first pose is still processing.
        ray, maximum_error = self.motion_feedback_target()
        record = observer.latest
        if record is None or record.get("command") != observer.command:
            return None
        if not 0 <= time.monotonic() - record.get("frame_received_monotonic", 0) <= 1:
            return "visual_feedback_expired"
        geometry = record.get("frame_geometry")
        if record.get("status") != "localized" or not isinstance(geometry, dict):
            return "visual_feedback_unavailable"
        if geometry.get("capture_evidence") != record.get("capture_evidence"):
            return "visual_feedback_binding_changed"
        measured = localized_axis_measurement(ray, self.localizer.lens, geometry)
        if measured is None:
            return "visual_feedback_target_unavailable"
        if self.following_observer is not None and record["capture_evidence"] != self.following_capture:
            self.following_capture = deepcopy(record["capture_evidence"])
            self.following_observer({"kind": "visual_following_progress", "arrival_verified": False,
                "subject_visibility_verified": False, "stop_confirmed": False,
                "capture_evidence": deepcopy(record["capture_evidence"]), "frame_geometry": deepcopy(geometry),
                "target_ray": np.asarray(ray).tolist(), "measurement": measured,
                "frame_received_monotonic": record["frame_received_monotonic"]})
        predicted = self.motion_prediction(geometry, None) if self.following_seconds is not None and self.motion_prediction else None
        control_ray = predicted[0]["ray"] if predicted is not None else ray
        control_error = self._error(control_ray, geometry)
        predicted_shift = self._response_pixel_delta(self._error(ray, geometry), control_error)
        prediction_noise = max(4., 2 * geometry["validation_p95_pixels"] * ANALYSIS_WIDTH / geometry["analysis_width"])
        if measured["center_error_pixels"] <= maximum_error and (
            predicted is None or max(predicted_shift, predicted[0].get("observed_displacement_pixels", 0)) < prediction_noise
        ):
            return "visual_feedback_target_reached"
        response_rotation = self.response_rotations.get(axis)
        response = direction * self.response[axis] if axis in self.response else None
        rate = self._following_rate_reference(observer, record)
        if rate is not None:
            origin = rate["observation"]
            # This is a direction anchor inside the same finite window, not a
            # fresh speed estimate. Current pose and view-angle checks still apply.
            response, response_rotation = rate["rate"], np.asarray(origin["frame_geometry"]["rotation_matrix"])
        if response_rotation is not None:
            rotation = np.asarray(geometry["rotation_matrix"])
            angle = np.arccos(np.clip((np.trace(response_rotation.T @ rotation) - 1) / 2, -1, 1))
            if angle > np.radians(MAXIMUM_RESPONSE_VIEW_CHANGE_DEGREES):
                return "visual_feedback_response_changed"
        if response is not None and float(control_error @ response) >= 0:
            if self.following_seconds is not None and rate is not None and predicted is not None:
                control = self._following_control(ray, geometry, rate,
                    time.monotonic() - record["frame_received_monotonic"])
                if control is not None and (float(control["desired_rate"] @ rate["rate"]) > 0
                        or self._bidirectional_response_qualified(axis)):
                    return None
            return "visual_feedback_direction_changed"
        return None

    def _bidirectional_response_qualified(self, axis):
        if axis not in self.response:
            return False
        response = self.response[axis]
        if not np.isfinite(response).all() or np.linalg.norm(response) < .01:
            return False
        for direction in (-1, 1):
            observed = self.direction_responses.get((axis, direction))
            if observed is None:
                return False
            duration, delta = observed
            expected = direction * response
            if (not np.isfinite([duration, *delta]).all() or duration <= 0
                    or float(delta @ expected) < .9 * np.linalg.norm(delta) * np.linalg.norm(expected)
                    or self._response_pixel_delta(np.zeros(2), delta) < MINIMUM_QUALIFIED_RESPONSE_PIXELS):
                return False
        return True

    def _following_rate_reference(self, observer, record):
        model = getattr(observer, "qualified_rate", None) or getattr(observer, "response_model", None)
        if self.following_seconds is None or model is None:
            return None
        if model.get("estimated_from_finite_response") and (
                not self._bidirectional_response_qualified(model["axis"])
                or self._retained_pulse_limit(model["axis"], record["frame_geometry"]) < 1):
            return None
        origin = model["observation"]
        rotation = np.asarray(origin["frame_geometry"]["rotation_matrix"]).T @ np.asarray(record["frame_geometry"]["rotation_matrix"])
        if (not 0 <= time.monotonic() - origin["frame_received_monotonic"] <= MAXIMUM_FOLLOWING_WINDOW_SECONDS
                or any(origin["capture_evidence"].get(key) != record["capture_evidence"].get(key)
                       for key in ("capture_instance", "generation"))
                or np.arccos(np.clip((np.trace(rotation) - 1) / 2, -1, 1)) > np.radians(MAXIMUM_RESPONSE_VIEW_CHANGE_DEGREES)):
            return None
        return model

    def _following_control(self, ray, geometry, model, pose_age):
        error = self._error(ray, geometry)
        target_rate = np.zeros(2)
        target_age = 0.
        prediction = self.motion_prediction(geometry, None) if self.motion_prediction else None
        if self.motion_prediction is not None and prediction is None:
            # Unknown target velocity cannot justify braking as if the target were stationary.
            return None
        if prediction is not None:
            forecast = prediction[0]
            target_rate = (self._error(forecast["ray"], geometry) - error) / forecast["horizon_seconds"]
            target_age = forecast["observation_age_seconds"]
        feedback_delay = model.get("observed_response_seconds", 0) + pose_age
        # A new command cannot yield a qualified replacement rate until its
        # visual response plus two pose intervals and localization have arrived.
        # Damp over that measured feedback cycle, not just the first effect.
        correction_seconds = max(.2, 2 * (feedback_delay + 2 * model["interval_seconds"]))
        # Target and camera observations can arrive at different times.
        control_error = error + target_rate * target_age + model["rate"] * pose_age
        return {"target_rate": target_rate, "control_error": control_error,
            "target_observation_age_seconds": target_age if prediction is not None else None,
            "correction_seconds": correction_seconds,
            "desired_rate": -target_rate - .8 * control_error / correction_seconds}

    def _velocity_feedback(self, observer: MotionFrameObservations, axis: str, direction: int, speed: float):
        previous = latest = previous_rate = previous_rate_evidence = None
        segment = segment_velocity = rate_valid_after = processed = None

        def measure(context, record):
            nonlocal previous, latest, previous_rate, previous_rate_evidence, segment, segment_velocity, rate_valid_after
            if segment != context["accepted_monotonic"]:
                if "window_deadline_monotonic" not in context or segment_velocity != context["velocity"]:
                    previous = latest = previous_rate = None
                    rate_valid_after = context["accepted_monotonic"] + (
                        context.get("observed_response_seconds", 0) if segment is not None else 0)
                segment = context["accepted_monotonic"]
                segment_velocity = dict(context["velocity"])
            if record["frame_received_monotonic"] < rate_valid_after:
                return None
            recent, latest = latest, record
            before, previous = previous, record
            if before is None:
                return None
            # Prefer observable adjacent motion so startup stillness does not dilute its rate.
            # An expired accumulated anchor must not discard a fresh adjacent pair.
            for candidate in (recent, before) if recent is not before else (before,):
                interval = record["frame_received_monotonic"] - candidate["frame_received_monotonic"]
                if not .08 <= interval <= .5:
                    continue
                origin, geometry = candidate["frame_geometry"], record["frame_geometry"]
                fixed_ray = _rotation_basis(origin["rotation_matrix"])[:, 2]
                old_error, new_error = self._error(fixed_ray, origin), self._error(fixed_ray, geometry)
                rate = (new_error - old_error) / interval
                displacement = self._response_pixel_delta(old_error, new_error)
                noise = max(4., 2 * max(item["validation_p95_pixels"] * ANALYSIS_WIDTH / item["analysis_width"]
                    for item in (origin, geometry)))
                if displacement >= noise:
                    before = candidate
                    break
            else:
                # Accumulate observable displacement at low speed instead of
                # discarding the anchor on every sub-noise frame. The existing
                # maximum interval still bounds the measurement.
                if 0 <= record["frame_received_monotonic"] - before["frame_received_monotonic"] <= .5:
                    previous = before
                else:
                    previous_rate = None
                return None
            last_rate, previous_rate = previous_rate, rate
            prior_evidence, previous_rate_evidence = previous_rate_evidence, deepcopy(
                [before["capture_evidence"], record["capture_evidence"]])
            # Two agreeing intervals at the current commanded velocity qualify
            # a local rate estimate. Finite-pulse gains never stand in for it.
            qualified = bool(last_rate is not None
                and rate @ last_rate >= .9 * np.linalg.norm(rate) * np.linalg.norm(last_rate)
                and .5 <= np.linalg.norm(rate) / max(np.linalg.norm(last_rate), 1e-8) <= 2)
            sample = {"rate": rate.copy(), "observation": record, "interval_seconds": interval,
                "velocity": dict(context["velocity"]), "displacement_pixels": displacement,
                "observed_response_seconds": context.get("observed_response_seconds", 0),
                "capture_evidence": [deepcopy(before["capture_evidence"]), deepcopy(record["capture_evidence"])]}
            if qualified:
                sample["capture_evidence"].insert(0, deepcopy(prior_evidence[0]))
                sample["comparison_capture_evidence"] = deepcopy(prior_evidence)
                sample["comparison_rate"] = last_rate.copy()
                observer.qualified_rate = sample
            return sample

        def plan(context):
            nonlocal processed
            record, now = observer.latest, time.monotonic()
            if record is not None and "feedback_first_seen_monotonic" not in record:
                record.update(feedback_first_seen_monotonic=now,
                    feedback_first_frame_age_seconds=now - record["frame_received_monotonic"],
                    feedback_first_remaining_seconds=context["deadline_monotonic"] - now)
            if (record is None or observer.closed or record.get("status") != "localized" or record is processed
                    or not 0 <= now - record["frame_received_monotonic"] <= .35):
                return None
            geometry = record.get("frame_geometry")
            if not isinstance(geometry, dict) or geometry.get("capture_evidence") != record.get("capture_evidence"):
                return None
            processed = record
            sample = measure(context, record)
            renewal = "window_deadline_monotonic" in context
            model = getattr(observer, "qualified_rate", None)
            if model is not None and model is not sample:
                model = self._following_rate_reference(observer, record) if renewal else None
            elif model is None and renewal:
                model = self._following_rate_reference(observer, record)
            if (model is None and renewal and sample is not None
                    and self._bidirectional_response_qualified(axis)
                    and self._retained_pulse_limit(axis, geometry) >= 1
                    and self.motion_prediction is not None and self.motion_prediction(geometry, None) is not None):
                response = self.response[axis] * context["velocity"][axis] / DEFAULT_CONTINUOUS_PULSE_SPEED
                if sample["rate"] @ response >= .9 * np.linalg.norm(sample["rate"]) * np.linalg.norm(response):
                    # A finite-pulse gain proposes commands; it never proves cruise speed.
                    model = {**sample, "rate": response.copy(), "axis": axis,
                        "estimated_from_finite_response": True}
                    observer.response_model = model
            if model is None and (sample is None or not renewal):
                return None
            ray, maximum_error = self.motion_feedback_target()
            error = self._error(ray, geometry)
            remaining = context["deadline_monotonic"] - now
            duration = min(context["maximum_duration_seconds"], context["window_deadline_monotonic"] - now - .2) if renewal else remaining
            if renewal and remaining >= .1:
                remaining = duration
            if remaining < .2:
                return None
            current_speed = abs(context["velocity"][axis])
            if model is None:
                # Continuing the original speed needs current direction and a
                # full correction still ahead, not a steady-speed estimate.
                response, rate = self.response.get(axis), sample["rate"]
                if (self.following_seconds is None or current_speed != speed
                        or (axis, direction) not in self.direction_responses or response is None
                        or rate @ (direction * response) < .9 * np.linalg.norm(rate) * np.linalg.norm(response)
                        or self._motion_stop_reason(observer, axis, direction) is not None):
                    return None
                _, amount = self._correction_plan([axis], error, False)
                duration = min(duration, direction * amount)
                if duration < .2 or float(error @ rate) >= 0:
                    return None
                velocity = dict(context["velocity"])
                measurement = {"kind": "visual_direction_continuation", "timing_basis": "local_frame_receipt",
                    "interval_seconds": sample["interval_seconds"], "displacement_pixels": sample["displacement_pixels"],
                    "planned_amount": amount, "capture_evidence": sample["capture_evidence"]}
                proposed = current_speed
            else:
                rate, interval = model["rate"], model["interval_seconds"]
                pose_model = model if (not model.get("estimated_from_finite_response")
                    and model["velocity"] == context["velocity"]) else {
                    **model, "rate": sample["rate"] if sample is not None else np.zeros(2)}
                control = self._following_control(ray, geometry, pose_model,
                    now - record["frame_received_monotonic"]) if renewal else {
                        "target_rate": np.zeros(2), "control_error": error,
                        "correction_seconds": remaining, "desired_rate": -.8 * error / remaining}
                if control is None:
                    return None
                target_rate, control_error = control["target_rate"], control["control_error"]
                correction_seconds, desired_rate = control["correction_seconds"], control["desired_rate"]
                factor = float(desired_rate @ rate) / float(rate @ rate)
                reversal_qualified = renewal and self.following_seconds is not None and self._bidirectional_response_qualified(axis)
                if factor <= 0 and not reversal_qualified:
                    return None
                can_propose = (model is sample or model["velocity"] == context["velocity"]
                    or record["frame_received_monotonic"] >= rate_valid_after + .08)
                # Reuse the gain as a model after the response delay, without
                # relabeling the previous velocity as a newly measured speed.
                signed_proposal = (float(np.clip(model["velocity"][axis] * factor, -speed, speed))
                    if reversal_qualified and can_propose else
                    direction * float(np.clip(abs(model["velocity"][axis]) * factor, 0. if renewal else .025, speed))
                    if model is sample else context["velocity"][axis])
                reversal_model = None
                if reversal_qualified and can_propose and signed_proposal * model["velocity"][axis] < 0:
                    next_direction = 1 if signed_proposal > 0 else -1
                    response_seconds, response_delta = self.direction_responses[(axis, next_direction)]
                    reverse_rate = response_delta / response_seconds
                    reverse_factor = float(desired_rate @ reverse_rate) / float(reverse_rate @ reverse_rate)
                    signed_proposal = next_direction * float(np.clip(DEFAULT_CONTINUOUS_PULSE_SPEED * reverse_factor, 0., speed))
                    reversal_model = {"direction": next_direction, "duration_seconds": response_seconds,
                        "delta_radians": response_delta.tolist()}
                proposed = abs(signed_proposal)
                if proposed == 0:
                    return None
                velocity = {"pan": 0., "tilt": 0., axis: signed_proposal}
                measurement = {"kind": "finite_response_model" if model.get("estimated_from_finite_response") else
                        "visual_rate_estimate" if model is sample else
                        "visual_response_model" if reversal_qualified and can_propose else "visual_velocity_hold",
                    "timing_basis": "local_frame_receipt", "rate_radians_per_second": rate.tolist(),
                    "comparison_rate_radians_per_second": model["comparison_rate"].tolist() if "comparison_rate" in model else None,
                    "comparison_capture_evidence": deepcopy(model.get("comparison_capture_evidence")),
                    "qualified_velocity": None if model.get("estimated_from_finite_response") else model["velocity"],
                    "model_velocity": model["velocity"], "model_age_seconds": now - model["observation"]["frame_received_monotonic"],
                    "estimated_from_finite_response": bool(model.get("estimated_from_finite_response")),
                    "finite_response_age_seconds": now - self.pulse_capacity[axis]["observed_monotonic"]
                        if model.get("estimated_from_finite_response") else None,
                    "reversal_model": reversal_model,
                    "target_rate_radians_per_second": target_rate.tolist(), "correction_seconds": correction_seconds,
                    "target_observation_age_seconds": control.get("target_observation_age_seconds"),
                    "control_error_radians": control_error.tolist(),
                    "interval_seconds": interval, "capture_evidence": deepcopy(model["capture_evidence"])}
            if abs(velocity[axis] - context["velocity"][axis]) < (.01 * speed if renewal else .01):
                if (not renewal or context["deadline_monotonic"] - now > duration * .6
                        or context["deadline_monotonic"] - now >= duration - .1):
                    return None
                velocity[axis] = context["velocity"][axis]
            if not _exact_velocity_supported(self.scanner.capabilities, velocity):
                return None
            capture = deepcopy(record["capture_evidence"])
            def guard():
                if self.fixed_point_guard is not None:
                    self.fixed_point_guard()
                if observer.closed or not 0 <= time.monotonic() - record["frame_received_monotonic"] <= .35:
                    raise PanoramaCaptureError("visual_feedback_expired")
                reason = self._motion_stop_reason(observer, axis, direction)
                if reason is not None:
                    raise PanoramaCaptureError(reason)
                latest, _ = self.motion_feedback_target()
                shift = self._response_pixel_delta(error, self._error(latest, geometry))
                if shift > maximum_error / 2:
                    raise PanoramaCaptureError("visual_feedback_target_changed")
                if direction * velocity[axis] < 0 and not self._bidirectional_response_qualified(axis):
                    raise PanoramaCaptureError("visual_response_unavailable")
                if model is not None and model.get("estimated_from_finite_response") and (
                        not self._bidirectional_response_qualified(axis)
                        or self._retained_pulse_limit(axis, geometry) < duration):
                    raise PanoramaCaptureError("visual_response_unavailable")
                if model is None:
                    _, amount = self._correction_plan([axis], self._error(latest, geometry), False)
                    if direction * amount < duration:
                        raise PanoramaCaptureError("visual_feedback_target_changed")
            def reserve(entry):
                entry.update(self._reserve_command())
                entry["navigation_command"] = self.commands
                self.trace[-1].setdefault("velocity_updates", []).append(entry)
            record.update(feedback_planned_monotonic=now, feedback_planned_kind=measurement["kind"],
                feedback_plan_finished_monotonic=time.monotonic())
            return {"velocity": velocity, **({"duration_seconds": duration} if renewal else {}),
                "reversal_qualified": self.following_seconds is not None and self._bidirectional_response_qualified(axis),
                "measurement": measurement, "capture_evidence": capture,
                "frame_received_monotonic": record["frame_received_monotonic"], "dispatch_guard": guard, "reserve": reserve}
        return plan


    async def _pulse(self, axis: str, amount: float, *, speed: float = DEFAULT_CONTINUOUS_PULSE_SPEED,
                     maximum_following_speed: float | None = None) -> None:
        started = time.monotonic()
        if self.commands >= self.maximum_commands:
            raise PanoramaCaptureError("visual_navigation_budget_exhausted")
        self.scanner._check()
        if (
            not self.scanner.last_frame
            or not 0 <= time.monotonic() - self.scanner.last_frame.get("received_monotonic", 0) <= 1
        ):
            if (self.scanner.last_frame
                    and time.monotonic() - self.scanner.last_frame.get("received_monotonic", 0) > 1):
                raise _ExpiredQualifiedFrame()
            raise PanoramaCaptureError("panorama_frame_not_recent")
        if self.fixed_point_stop is not None:
            refresh = getattr(self.scanner.camera, "refresh_motion_automation", None)
            if refresh is not None:
                await refresh()
                self.scanner._check()
        if self._fixed_point_needs_refresh():
            # The caller must measure and plan again before spending a
            # reservation. Never send the pulse computed from this view.
            raise _ExpiredQualifiedFrame()
        generation = optical_generation(self.scanner.last_frame)
        reservation = self._reserve_command()
        self.scanner.last_movement_observation = None
        self.last_pulse_stationary = False
        self.last_pulse_feedback_stop = None
        self.last_pulse_match = {}
        self.trace.append({
            **self.scanner.checkpoint.get("navigation_step", {}), **reservation,
            "command": self.commands,
            "axis": axis, "amount": amount, "speed": speed, "state": "pending",
        })
        self.scanner.checkpoint["navigation_commands"] = self.trace
        await self.scanner._persist()
        motion_observations = None
        # Preparation needs the same timed poses to distinguish video delay from motor response.
        if self.localizer is not None and (self.dispatch_guard is not None or self.motion_feedback_target is not None
                or self.scanner.checkpoint.get("navigation_step", {}).get("kind") == "velocity_qualification"):
            motion_observations = MotionFrameObservations(self.localizer,
                self.scanner.checkpoint.setdefault("navigation_motion_observations", []), self.commands, self.target_image_provider)
        previous_guard = None
        if self.dispatch_guard is not None:
            previous_guard = self.scanner.camera.dispatch_guard
            self.scanner.camera.dispatch_guard = self.dispatch_guard
        try:
            self.scanner._check()
            if (generation != optical_generation(self.scanner.last_frame) or not self.scanner.last_frame
                    or not 0 <= time.monotonic() - self.scanner.last_frame.get("received_monotonic", 0) <= 1):
                raise _ExpiredQualifiedFrame()
            capabilities = self.scanner.capabilities
            if capabilities.get("velocity_supported") or capabilities.get("relative_supported"):
                options = {"speed": speed} if speed != DEFAULT_CONTINUOUS_PULSE_SPEED else {}
                if self.trace[-1].get("kind") == "velocity_qualification":
                    options["preserve_probe_replay"] = True
                if maximum_following_speed is not None:
                    options["maximum_following_speed"] = maximum_following_speed
                if self.observation_guard is not None:
                    options["observation_guard"] = self.observation_guard
                if motion_observations is not None:
                    options["frame_observer"] = motion_observations.offer
                    if self.motion_feedback_target is not None:
                        options["motion_stop_requested"] = lambda: self._motion_stop_reason(
                            motion_observations, axis, 1 if amount > 0 else -1)
                        if capabilities.get("velocity_supported"):
                            options["motion_velocity_update"] = self._velocity_feedback(
                                motion_observations, axis, 1 if amount > 0 else -1, maximum_following_speed or speed)
                            if self.following_seconds is not None:
                                options["following_seconds"] = self.following_seconds
                transition_estimator = getattr(self.localizer, "calibrated_transition", None)
                if callable(transition_estimator):
                    options["transition_estimator"] = transition_estimator
                if (self.fixed_point_guard is not None or abs(amount) > MAXIMUM_NAVIGATION_PULSE_SECONDS
                        or speed > DEFAULT_CONTINUOUS_PULSE_SPEED
                        or self.scanner.checkpoint.get("navigation_step", {}).get("kind") in {"probe", "velocity_qualification"}):
                    # Bind learned directions and larger pulses to the same measured view;
                    # the existing baseline comparison rejects intervening motion.
                    options["expected_frame"] = self.scanner.last_frame
                result = await self.scanner._pulse(axis, 1 if amount >= 0 else -1, abs(amount), **options)
            elif capabilities.get("absolute_supported"):
                pose = await self.scanner.camera.position()
                limits = capabilities.get("limits", {}).get(axis)
                if not limits or any(
                    not isinstance(pose.get(name), (float, int)) for name in ("pan", "tilt")
                ):
                    raise PanoramaCaptureError("visual_response_unavailable")
                target = {name: pose[name] for name in ("pan", "tilt")}
                target[axis] = float(np.clip(target[axis] + 0.1 * amount, limits["min"], limits["max"]))
                if abs(target[axis] - pose[axis]) < 1e-8:
                    raise PanoramaCaptureError("visual_target_unreachable")
                result = await self.scanner._absolute(target, allow_stationary=True,
                    **({"expected_frame": self.scanner.last_frame} if self.fixed_point_guard is not None else {}),
                    **({"observation_guard": self.observation_guard} if self.observation_guard else {}))
            else:
                raise PanoramaCaptureError("visual_control_unavailable")
        except asyncio.CancelledError:
            self.trace[-1].update(state="interrupted", failure_code="capture_cancelled")
            raise
        except PanoramaCaptureError as error:
            self.trace[-1].update(state="rejected_before_transport" if isinstance(error, (_TargetDispatchChanged, _ExpiredQualifiedFrame)) else "failed",
                failure_code=error.code)
            if isinstance(error, _TargetDispatchChanged):
                self.trace[-1]["dispatch_rejection"] = error.details
            raise
        finally:
            if self.dispatch_guard is not None:
                self.scanner.camera.dispatch_guard = previous_guard
            if motion_observations is not None:
                try:
                    await motion_observations.close()
                finally:
                    target_replay = await motion_observations.preserve_target_inputs(self.scanner)
                    if target_replay is not None:
                        self.trace[-1]["target_flow_replay"] = target_replay
                    # Later commands rotate the shared history; keep bounded evidence of this command.
                    retained = [item for item in motion_observations.records if item["command"] == motion_observations.command]
                    self.trace[-1]["retained_motion_observations"] = deepcopy(retained)
                    self.trace[-1]["motion_observation_summary"] = {
                        "scope": "retained_completed_observations", "retention_limit": 32,
                        "retained_count": len(retained),
                        "statuses": dict(Counter(item.get("status", "unknown") for item in retained)),
                        "reasons": dict(Counter(item["reason"] for item in retained if item.get("reason"))),
                        "first_capture_evidence": deepcopy(retained[0]["capture_evidence"]) if retained else None,
                        "last_capture_evidence": deepcopy(retained[-1]["capture_evidence"]) if retained else None,
                        "maximum_localization_seconds": max((item["elapsed_seconds"] for item in retained), default=None),
                        "feedback_seen_count": sum("feedback_first_seen_monotonic" in item for item in retained),
                        "feedback_planned_count": sum("feedback_planned_monotonic" in item for item in retained),
                    }
            movement = getattr(self.scanner, "last_movement_observation", None)
            if movement is not None:
                self.trace[-1]["movement_observation"] = deepcopy(movement)
        self.scanner.last_frame = result.get("observation_frame", result["frame"])
        self.scanner.last_pose = result.get("pose", {})
        updates = result.get("motion_velocity_updates", [])
        self.trace[-1]["velocity_updates"] = updates
        self.last_pulse_feedback_stop = result.get("motion_feedback_stop") or (
            "visual_feedback_velocity_updated" if updates else None)
        self.trace[-1]["motion_feedback_stop"] = self.last_pulse_feedback_stop
        if (result.get("stable") is True and self.scanner.physical_state == "stopped"
                and (speed >= DEFAULT_CONTINUOUS_PULSE_SPEED
                     or self.trace[-1].get("kind") == "velocity_qualification")):
            self.last_pulse_match = result.get("match", {})
        # Only the scanner's full causal no-effect window and observed Stop
        # can qualify a larger identification probe. A tiny fitted delta alone
        # cannot establish that the camera stayed still.
        self.last_pulse_stationary = bool(result.get("stationary") is True
            and self.scanner.physical_state == "stopped")
        self.trace[-1]["stationary_verified"] = self.last_pulse_stationary
        self.trace[-1]["state"] = "observed"
        self._record_timing("movement_cycle", started, axis=axis, amount=amount)
        await self.scanner._persist()

    async def qualify_velocity(self, axis: str, direction: int, speed: float,
                               duration_seconds: float = DEFAULT_NAVIGATION_PROBE_SECONDS) -> dict[str, Any]:
        """Measure one bounded probe; only the default speed updates its model."""
        if (axis not in {"pan", "tilt"} or isinstance(direction, bool) or direction not in {-1, 1}
                or not isinstance(speed, (int, float)) or isinstance(speed, bool)
                or not (speed in FINE_CONTINUOUS_SPEEDS or DEFAULT_CONTINUOUS_PULSE_SPEED <= speed <= .2)
                or not isinstance(duration_seconds, (int, float)) or isinstance(duration_seconds, bool)
                or not DEFAULT_NAVIGATION_PROBE_SECONDS <= duration_seconds <= (
                    1.2 if speed == DEFAULT_CONTINUOUS_PULSE_SPEED else
                    MAXIMUM_NAVIGATION_PULSE_SECONDS if speed < DEFAULT_CONTINUOUS_PULSE_SPEED else .24)):
            raise PanoramaCaptureError("invalid_velocity")
        if self.scanner.physical_state != "stopped":
            raise PanoramaCaptureError("stop_unconfirmed")
        for attempt in range(2):
            located = await self.locate()
            duration_limit = self._retained_pulse_limit(axis, located)
            if duration_seconds > MAXIMUM_NAVIGATION_PULSE_SECONDS and (
                    not self._bidirectional_response_qualified(axis) or duration_seconds > duration_limit):
                raise PanoramaCaptureError("visual_response_unavailable")
            target = _rotation_basis(located["rotation_matrix"])[:, 2]
            before = self._error(target, located)
            amount = direction * duration_seconds
            self.scanner.checkpoint["navigation_step"] = {"kind": "velocity_qualification",
                "response_qualified": False, "axis": axis, "speed": speed, "direction": direction,
                "qualified_duration_limit_seconds": duration_limit,
                "response_before": _response_frame_observation(located, self.scanner.last_frame)}
            try:
                await self._pulse(axis, amount, speed=speed)
                break
            except _ExpiredQualifiedFrame as error:
                if attempt == 1 or self.scanner.physical_state != "stopped":
                    raise
                # A pretransport expiry must reobserve the baseline, not learn from an old view.
                self.scanner.last_frame = await self._renew_localization_frame(error)
        after = await self.locate()
        self.trace[-1]["response_after"] = _response_frame_observation(after, self.scanner.last_frame)
        updated = self._error(target, after)
        delta = updated - before
        pixel_delta = self._response_pixel_delta(before, updated)
        displacement = _matched_target_displacement(self.last_pulse_match, target, self.localizer.lens, located)
        qualified = bool(self.scanner.physical_state == "stopped"
            and not self.last_pulse_stationary and np.isfinite(delta).all()
            and np.linalg.norm(delta / amount) >= .01
            and pixel_delta >= MINIMUM_QUALIFIED_RESPONSE_PIXELS
            and self.last_pulse_match.get("overlap", 0) >= .85
            and displacement is not None and displacement >= MINIMUM_QUALIFIED_RESPONSE_PIXELS)
        result = {"axis": axis, "direction": direction, "speed": speed,
            "duration_seconds": abs(amount), "response": (delta / amount).tolist(),
            "rotation_matrix": np.asarray(after["rotation_matrix"]).tolist(),
            "displacement_pixels": displacement, "response_pixel_delta": pixel_delta, "response_qualified": qualified,
            "motion_match": _response_motion_match(self.last_pulse_match),
            "capture_evidence": deepcopy(self.scanner.last_frame.get("capture_evidence", {}))}
        self.trace[-1].update(result)
        if not qualified:
            self.trace[-1]["failure_code"] = "visual_response_unavailable"
        elif speed == DEFAULT_CONTINUOUS_PULSE_SPEED:
            self._remember_axis_response(axis, amount, delta / amount, after, updated - before)
            result["following_pulse_limit_seconds"] = self.pulse_limits[axis]
            self.trace[-1]["following_pulse_limit_seconds"] = self.pulse_limits[axis]
        await self.scanner._persist()
        if not qualified:
            raise PanoramaCaptureError("visual_response_unavailable")
        return result

    def _remember_axis_response(self, axis, amount, response, located, delta):
        """Keep the same measured response and overlap budget for aiming and preparation."""
        self.response[axis] = response
        direction_key = (axis, 1 if amount > 0 else -1)
        self.direction_responses[direction_key] = (abs(amount), delta)
        self.direction_response_samples[direction_key] = min(2, self.direction_response_samples.get(direction_key, 0) + 1)
        self.response_rotations[axis] = np.asarray(located["rotation_matrix"])
        measured_limit = _supported_navigation_pulse_limit(amount, self.last_pulse_match)
        if abs(amount) >= MAXIMUM_NAVIGATION_PULSE_SECONDS:
            self.pulse_capacity.pop(axis, None)
            if measured_limit is not None and measured_limit > MAXIMUM_NAVIGATION_PULSE_SECONDS:
                self.pulse_capacity[axis] = {
                    "limit_seconds": measured_limit, "observed_monotonic": time.monotonic(),
                    "rotation_matrix": np.asarray(located["rotation_matrix"]).copy(),
                    "response": np.asarray(response).copy(),
                    "pixel_budget": self._response_pixel_delta(np.zeros(2), response * measured_limit),
                }
        elif measured_limit is None:
            self.pulse_capacity.pop(axis, None)
        self.pulse_limits[axis] = self._retained_pulse_limit(axis, located)
        if self.trace:
            origin = self.pulse_capacity.get(axis)
            self.trace[-1]["pulse_capacity"] = None if origin is None else {
                "origin_age_seconds": time.monotonic() - origin["observed_monotonic"],
                "origin_limit_seconds": origin["limit_seconds"],
                "pixel_budget": origin["pixel_budget"],
                "retained_limit_seconds": self.pulse_limits[axis],
                "origin_rotation_matrix": origin["rotation_matrix"].tolist(),
            }

    def _retained_pulse_limit(self, axis: str, located: dict) -> float:
        origin = self.pulse_capacity.get(axis)
        response = self.response.get(axis)
        if origin is not None and response is not None:
            rotation = np.asarray(located["rotation_matrix"])
            view_angle = np.arccos(np.clip((np.trace(origin["rotation_matrix"].T @ rotation) - 1) / 2, -1, 1))
            dot = float(origin["response"] @ response)
            norm = float(np.linalg.norm(origin["response"]) * np.linalg.norm(response))
            compatible = (np.isfinite(response).all() and np.isfinite([norm, dot]).all() and norm > 0
                and dot / norm >= np.cos(np.radians(MAXIMUM_RESPONSE_VIEW_CHANGE_DEGREES)))
            if (0 <= time.monotonic() - origin["observed_monotonic"] <= 300
                    and np.isfinite([origin["pixel_budget"], origin["limit_seconds"]]).all()
                    and origin["pixel_budget"] > 0
                    and view_angle <= np.radians(MAXIMUM_RESPONSE_VIEW_CHANGE_DEGREES) and compatible):
                maximum = origin["limit_seconds"]
                # Faster measured motion consumes the original displacement budget sooner.
                if self._response_pixel_delta(np.zeros(2), response * maximum) > origin["pixel_budget"]:
                    minimum = 0.
                    for _ in range(16):
                        middle = (minimum + maximum) / 2
                        if self._response_pixel_delta(np.zeros(2), response * middle) <= origin["pixel_budget"]:
                            minimum = middle
                        else:
                            maximum = middle
                    maximum = minimum
                if maximum > MAXIMUM_NAVIGATION_PULSE_SECONDS:
                    return maximum
        self.pulse_capacity.pop(axis, None)
        return MAXIMUM_NAVIGATION_PULSE_SECONDS

    async def _target_measurement(self, target: np.ndarray, located: dict[str, Any]) -> dict[str, Any] | None:
        started = time.monotonic()
        result = None
        completed = False
        try:
            measured = await asyncio.to_thread(
                self.localizer.measure_target, self.scanner.last_frame["image"], located, target
            )
            result = measured or localized_axis_measurement(target, self.localizer.lens, located)
            completed = True
        finally:
            self._record_timing("target_measurement", started, completed=completed,
                                method=result.get("method") if result else None)
        if not 0 <= time.monotonic() - self.scanner.last_frame.get("received_monotonic", 0) <= 1:
            raise _ExpiredQualifiedFrame()
        return result

    def observed_probe_directions(self) -> list[dict[str, Any]]:
        """Retain causal evidence at its original age; retention does not authorize reuse."""
        now = time.monotonic()
        observed = self.prior_probe_observations + navigation_probe_observations(self.trace, now=now)
        identifiers = Counter(item.get("command_id") for item in observed)
        retained = [item for item in observed
            if _finite(item.get("observed_monotonic")) is not None
            and 0 <= now - item["observed_monotonic"] <= 300
            and identifiers[item.get("command_id")] == 1]
        return deepcopy(retained[-MAXIMUM_NAVIGATION_COMMANDS:])

    def _probe_direction(self, axis, target, located):
        frame = getattr(self.scanner, "last_frame", None) or {}
        current = frame_identity(frame.get("capture_evidence"))
        proof = self._direction_localization
        relocalized = (proof is not None and proof[0] is frame and proof[1] is located
            and proof[2] == current and proof[3] == frame.get("received_monotonic")
            and proof[4] == self.commands and getattr(self.scanner, "physical_state", None) == "stopped"
            and frame.get("image_geometry") is None
            and 0 <= time.monotonic() - proof[3] <= 1)
        # A new reader can revalidate geometry, never sequence continuity or motor gain.
        observed = [item for item in self.observed_probe_directions() if current is not None
            and (((item.get("capture_instance"), item.get("generation")) == current[:2]
                  and type(item.get("after_sequence")) is int and item["after_sequence"] <= current[2])
                 or ((item.get("capture_instance"), item.get("generation")) != current[:2] and relocalized))]
        self.last_probe_direction_decision = {"retained_observations": len(observed)}
        return reference_probe_direction(
            axis, np.asarray(target), np.asarray(located["rotation_matrix"]),
            getattr(self.localizer, "probe_observations", []) + observed,
            diagnostics=self.last_probe_direction_decision,
        )

    async def return_probe_direction(self, axis: str, frame: dict, matching: dict) -> int | None:
        """Orient a return probe from the same stopped image, without transferring gains."""
        if self.scanner.physical_state != "stopped":
            raise PanoramaCaptureError("stop_unconfirmed")
        age = time.monotonic() - frame.get("received_monotonic", 0)
        if frame is not self.scanner.last_frame or not np.isfinite(age) or age < 0:
            raise PanoramaCaptureError("panorama_frame_not_recent")
        if age > 1:
            raise _ExpiredQualifiedFrame()
        # Return photographs are full source rasters; transformed detector crops are not optical references.
        if (frame.get("image_geometry") is not None or matching.get("verified") is not True
                or matching.get("support_scope") != "distributed_scene"
                or not .85 <= (_finite(matching.get("overlap")) or -1) <= 1):
            return None
        located = await self._locate_current()
        # Localization cannot replace the frame whose independent return error was measured.
        age = time.monotonic() - frame.get("received_monotonic", 0)
        if frame is not self.scanner.last_frame or not np.isfinite(age) or age < 0:
            raise PanoramaCaptureError("panorama_frame_not_recent")
        if age > 1:
            raise _ExpiredQualifiedFrame()
        try:
            lens = self.localizer.lens
            size = np.asarray(matching["analysis_size"], dtype=float)
            source_size = np.asarray([lens["width"], lens["height"]], dtype=float)
            matrix = np.asarray(matching["homography"], dtype=float)
            if (size.shape != (2,) or matrix.shape != (3, 3)
                    or not np.isfinite(np.r_[size, source_size, matrix.ravel()]).all()
                    or np.any(size <= 0) or np.any(source_size <= 0)
                    or tuple(source_size) != frame["image"].shape[1::-1]
                    or not np.isclose(size[0] / source_size[0], size[1] / source_size[1], atol=1 / min(source_size), rtol=0)
                    or abs(np.linalg.det(matrix)) < 1e-12):
                return None
            centre = np.asarray([lens["cx"], lens["cy"]]) * size / source_size
            projected = matrix @ np.r_[centre, 1.]
            if not np.isfinite(projected).all() or projected[2] <= 1e-9:
                return None
            pixel = projected[:2] / projected[2] * source_size / size
            ray = image_pixel_to_ray(*pixel, lens, rotation_matrix=located["rotation_matrix"])
            return self._probe_direction(axis, ray, located)
        except (KeyError, TypeError, ValueError, np.linalg.LinAlgError):
            return None

    def _probe_plan(self, target, located, axes, error, near):
        axis = max(axes, key=lambda name: abs(error[0 if name == "pan" else 1]))
        direction = self._probe_direction(axis, target, located)
        probe_sign = direction if direction is not None else 1
        amount = self.probe_durations.get(axis, DEFAULT_NAVIGATION_PROBE_SECONDS) * probe_sign
        if not near and axis not in self.probe_durations:
            for sample in self.probe_starts:
                try:
                    if (sample["axis"] != axis or sample["direction"] != probe_sign
                            or not 0 <= time.time() - sample["observed_at"] <= 86400
                            or not DEFAULT_NAVIGATION_PROBE_SECONDS < sample["duration_seconds"] <= .24):
                        continue
                    current = _rotation_basis(located["rotation_matrix"])
                    if any(np.arccos(np.clip((np.trace(_rotation_basis(sample[key]).T @ current)-1)/2, -1, 1))
                           > np.radians(MAXIMUM_RESPONSE_VIEW_CHANGE_DEGREES)
                           for key in ("before_rotation", "after_rotation")):
                        continue
                    # Reuse duration in the already selected sign; one sample cannot choose direction or supply gain.
                    amount = probe_sign * sample["duration_seconds"]
                    break
                except (KeyError, TypeError, ValueError, np.linalg.LinAlgError):
                    continue
        from .panorama_approach import approach_pulse
        approximation = getattr(self.localizer, "approach", {})
        predicted = (approach_pulse(approximation, axis, np.asarray(target), np.asarray(located["rotation_matrix"]))
                     if approximation.get("status") == "qualified" else None)
        if predicted is not None and not near:
            amount = predicted
        return axis, amount, direction, predicted

    def observed_probe_starts(self) -> list[dict]:
        observations = {item["command_id"]: item for item in navigation_probe_observations(self.trace, now=time.monotonic())}
        selected = {}
        for command in self.trace:
            observation = observations.get(((command.get("movement_observation") or {}).get("command_receipt") or {}).get("command_id"))
            amount = _finite(command.get("amount"))
            if observation is None or command.get("kind") != "probe" or amount is None or not DEFAULT_NAVIGATION_PROBE_SECONDS < abs(amount) <= .24:
                continue
            selected[(observation["axis"], observation["direction"])] = {
                **{key: observation[key] for key in ("axis", "direction", "command_id")},
                "before_rotation": command["response_before"]["rotation_matrix"],
                "after_rotation": command["response_after"]["rotation_matrix"],
                "duration_seconds": abs(amount), "observed_at": time.time()}
        return list(selected.values())

    def _movement_axes(self, measured, error, final, maximum_error_pixels):
        axes = [
            axis
            for axis in ("pan", "tilt")
            if self.scanner.capabilities.get("axes", {}).get(axis) is True
        ]
        if final and measured and axes and len(measured.get("error_pixels", [])) == 2:
            component_limit = maximum_error_pixels / np.sqrt(2)
            needed = [
                axis
                for index, axis in enumerate(("pan", "tilt"))
                if axis in axes and abs(float(measured["error_pixels"][index])) > component_limit
            ]
            if not needed and measured["center_error_pixels"] > maximum_error_pixels:
                needed = [
                    max(
                        axes,
                        key=lambda axis: abs(
                            float(measured["error_pixels"][0 if axis == "pan" else 1])
                        ),
                    )
                ]
            axes = needed
        if not axes:
            raise PanoramaCaptureError("visual_control_resolution_unverified")
        missing = [axis for axis in axes if axis not in self.response]
        deferred_axes = []
        known = [axis for axis in axes if axis in self.response]
        if missing and known:
            # A missing minor-axis response need not interrupt useful motion
            # on a freshly qualified axis. Re-evaluate after every observed
            # pulse; probe the missing axis once known motion cannot remove
            # at least a tenth of the remaining error. Never reuse its stale gain.
            known_matrix = np.column_stack([self.response[axis] for axis in known])
            known_step = correction_step(known_matrix, error)
            if np.linalg.norm(error + known_matrix @ known_step) <= np.linalg.norm(error) * .9:
                deferred_axes, missing, axes = missing, [], known
        return axes, missing, deferred_axes

    def _correction_plan(self, axes, error, fine_control):
        matrix = np.column_stack([self.response[axis] for axis in axes])
        commands = correction_step(
            matrix, error,
            maximum=max(self.pulse_limits.get(axis, MAXIMUM_NAVIGATION_PULSE_SECONDS) for axis in axes),
            minimum=0.05 if self.scanner.capabilities.get("velocity_supported") and not fine_control else 0,
        )
        for component, name in enumerate(axes):
            limit = self.pulse_limits.get(name, MAXIMUM_NAVIGATION_PULSE_SECONDS)
            direction = 1 if commands[component] > 0 else -1
            observed = self.direction_responses.get((name, direction))
            if observed is not None:
                duration, delta = observed
                if not np.isfinite(duration) or duration <= 0:
                    raise PanoramaCaptureError("visual_response_unavailable")
                response = np.asarray(delta) / (direction * duration)
                command = correction_step(
                    response.reshape(2, 1), error, maximum=limit,
                    minimum=0.05 if self.scanner.capabilities.get("velocity_supported") and not fine_control else 0,
                )[0]
                # A measured direction must not silently borrow the opposite gain.
                if command * direction <= 0:
                    command = 0.0
                matrix[:, component] = response
                commands[component] = command
            commands[component] = np.clip(commands[component], -limit, limit)
        # Motor time is not image error. Prefer the axis whose measured
        # response leaves the smallest centre error; a slow minor axis
        # must not precede the correction that can already reach it.
        index = int(np.argmin([
            np.linalg.norm(error + matrix[:, component] * command)
            for component, command in enumerate(commands)
        ]))
        axis, amount = axes[index], float(commands[index])
        if abs(amount) < 0.001:
            raise PanoramaCaptureError("visual_control_resolution_unverified")
        self.response[axis] = matrix[:, index].copy()
        return axis, amount

    def _refine_target_prediction(self, motion, candidate, located, now, maximum_error_pixels):
        """Flow may refine a live detector forecast, never extend its authority or history."""
        decision = {"status": "unavailable", "reason": "target_flow_unavailable"}
        record = next((item for item in reversed(self.scanner.checkpoint.get("navigation_motion_observations", []))
            if isinstance(item, dict) and item.get("target_flow")), None)
        if record is None:
            return candidate, decision
        flow = record["target_flow"]
        compensation = flow.get("camera_compensation") if isinstance(flow, dict) else None
        if not isinstance(compensation, dict) or flow.get("status") != "measured" or compensation.get("status") != "estimated":
            return candidate, decision | {"reason": "target_flow_not_estimated"}
        try:
            sequence, observed, ray = motion.samples[-1]
            seed_capture, capture = flow["seed_capture_evidence"], flow["capture_evidence"]
            geometry, projection_capture = record["frame_geometry"], located.get("capture_evidence")
            if (not isinstance(geometry, dict) or not isinstance(seed_capture, dict)
                    or not isinstance(capture, dict) or not isinstance(projection_capture, dict)):
                return candidate, decision | {"reason": "target_flow_invalid"}
            seed_ray = np.asarray(flow["seed_ray"], dtype=float)
            if (seed_ray.shape != (3,) or flow["seed_scope"] != list(motion.identity[0]) or seed_capture["sequence"] != sequence
                    or any(seed_capture[key] != motion.identity[index] or capture[key] != motion.identity[index]
                           for key, index in (("capture_instance", 1), ("generation", 2)))
                    or geometry.get("capture_evidence") != capture or record.get("capture_evidence") != capture
                    or any(geometry.get(key) != located.get(key) for key in ("lens", "source_binding"))
                    or any(projection_capture.get(key) != capture[key] for key in ("capture_instance", "generation"))
                    or type(capture["sequence"]) is not int or capture["sequence"] <= sequence
                    or type(projection_capture.get("sequence")) is not int or projection_capture["sequence"] < capture["sequence"]
                    or (projection_capture["sequence"] == capture["sequence"]
                        and (projection_capture != capture or geometry.get("rotation_matrix") != located.get("rotation_matrix")))
                    or (projection_capture["sequence"] > capture["sequence"]
                        and not projection_capture["published_at"] > capture["published_at"])
                    or not np.allclose(seed_ray, ray, atol=1e-7, rtol=0)):
                return candidate, decision | {"reason": "target_flow_binding_mismatch"}
            interval = float(flow["publication_interval_seconds"])
            age = now - observed - interval
            projection_age = now - observed - (projection_capture["published_at"] - seed_capture["published_at"])
            if (not np.isfinite([interval, age, projection_age, seed_capture["published_at"], capture["published_at"]]).all()
                    or not 0 < interval <= 1 or not 0 <= age <= 1 or not 0 <= projection_age <= 1
                    or not np.isclose(interval, capture["published_at"] - seed_capture["published_at"], atol=1e-9, rtol=0)):
                return candidate, decision | {"reason": "target_flow_expired"}
            rate = np.asarray(compensation["world_direction_rate_per_second"], dtype=float)
            residual = np.asarray(compensation["source_residual_pixels"], dtype=float)
            camera_error = compensation["pose_validation_error_sum_pixels"]
            if compensation.get("method") == "relative_background_rotation":
                relative = compensation["relative_camera_motion"]
                if not isinstance(relative, dict) or relative.get("status") != "estimated" or relative.get("admitted") is not True:
                    return candidate, decision | {"reason": "target_flow_relative_unqualified"}
                width = float(relative["analysis_width"])
                if not 0 < width <= self.localizer.lens["width"]:
                    return candidate, decision | {"reason": "target_flow_relative_unqualified"}
                expected_error = float(relative["validation_p95_pixels"]) * self.localizer.lens["width"] / width
                camera_error = compensation["camera_motion_error_pixels"]
                if (not np.isclose(camera_error, expected_error, atol=1e-9, rtol=0)
                        or not camera_error < compensation["pose_validation_error_sum_pixels"]):
                    return candidate, decision | {"reason": "target_flow_relative_unqualified"}
            scores = np.asarray([camera_error,
                compensation["residual_spread_p95_pixels"], flow["flow_bidirectional_error_limit_source_pixels"]], dtype=float)
            if (rate.shape != (3,) or residual.shape != (2,) or scores.shape != (3,)
                    or not np.isfinite(np.r_[rate, residual, scores]).all() or np.any(scores < 0)
                    or not np.allclose(rate * interval, compensation["world_direction_delta"], atol=1e-9, rtol=0)):
                return candidate, decision | {"reason": "target_flow_invalid"}
            if float(np.linalg.norm(residual)) <= scores.sum():
                return candidate, decision | {"reason": "target_flow_below_pose_resolution"}
            if rate @ (ray-motion.samples[-2][2]) <= 0:
                return candidate, decision | {"reason": "target_flow_direction_disagrees"}
            proposed = ray + candidate["horizon_seconds"] * rate
            if not np.isfinite(proposed).all() or np.linalg.norm(proposed) < 1e-8:
                return candidate, decision | {"reason": "target_flow_invalid"}
            proposed /= np.linalg.norm(proposed)
            before = localized_axis_measurement(candidate["ray"], self.localizer.lens, located)
            after = localized_axis_measurement(proposed, self.localizer.lens, located)
            if before is None or after is None:
                return candidate, decision | {"reason": "target_flow_unprojectable"}
            # Engineering quality budget, not a probabilistic bound on physical error.
            quality = float(scores.sum() * located["analysis_width"] / self.localizer.lens["width"]
                            * max(1., candidate["horizon_seconds"] / interval))
            if projection_capture != capture:
                quality += float(located["validation_p95_pixels"])
            disagreement = float(np.linalg.norm(np.asarray(after["error_pixels"]) - before["error_pixels"]))
            decision.update(quality_budget_pixels=quality, detector_disagreement_pixels=disagreement,
                            flow_sequence=capture["sequence"], projection_sequence=projection_capture["sequence"],
                            detector_sequence=sequence, flow_age_seconds=age)
            if quality + disagreement > maximum_error_pixels / 2:
                return candidate, decision | {"reason": "target_flow_uncertain"}
            return candidate | {"ray": proposed.tolist(), "prediction_source": "detector_confirmed_visual_flow"}, (
                decision | {"status": "accepted", "reason": "within_detector_forecast_budget"})
        except (KeyError, TypeError, ValueError, IndexError, OverflowError):
            return candidate, decision | {"reason": "target_flow_invalid"}

    def _prediction_measurements(self, candidate, located, maximum_error_pixels, diagnostic):
        coverage = getattr(self.localizer, "coverage_mask", None)
        diagnostic["outcome"] = "coverage_unavailable"
        if getattr(coverage, "ndim", None) != 2 or not coverage.size:
            return None
        estimates = []
        for key in ("ray", "comparison_ray", "history_ray"):
            u, v = ray_to_panorama_pixel(candidate[key])
            if (not coverage[min(coverage.shape[0] - 1, int(v * coverage.shape[0])),
                    min(coverage.shape[1] - 1, int(u * coverage.shape[1]))]
                    or self.localizer.target_reference(candidate[key]) is None):
                diagnostic["outcome"] = "target_unreachable"
                return None
            estimate = localized_axis_measurement(candidate[key], self.localizer.lens, located)
            if estimate is None:
                diagnostic["outcome"] = "measurement_unavailable"
                return None
            estimates.append(estimate)
        uncertainty = max(float(np.linalg.norm(np.asarray(estimates[0]["error_pixels"]) - estimate["error_pixels"]))
            for estimate in estimates[1:])
        diagnostic["velocity_disagreement_pixels"] = uncertainty
        if uncertainty > maximum_error_pixels / 2:
            diagnostic["outcome"] = "velocity_disagreement"
            return None
        diagnostic["outcome"] = "accepted"
        return estimates, uncertainty

    def _predict_target(self, motion, located, maximum_error_pixels, seconds):
        # None requests a rate on the target's own measured cadence. A motor
        # arrival still requests its full horizon and may be refused.
        self.target_prediction_uncertain = False
        now = time.monotonic()
        candidate = motion.predict_rate(now) if seconds is None else motion.predict(now, seconds)
        # Retain the actual bounded inputs so a refused forecast can be replayed without moving hardware.
        diagnostic = {"observed_monotonic": now, "requested_cycle_seconds": seconds,
            "identity": motion.identity, "samples": [[sequence, timestamp, ray.tolist()]
                for sequence, timestamp, ray in motion.samples],
            "outcome": "motion_prediction_unavailable", "candidate": candidate,
            "maximum_error_pixels": maximum_error_pixels}
        records = self.scanner.checkpoint.setdefault("navigation_prediction_attempts", [])
        records.append(diagnostic)
        del records[:-16]
        if candidate is None:
            return None
        assessment = self._prediction_measurements(candidate, located, maximum_error_pixels, diagnostic)
        if assessment is None:
            self.target_prediction_uncertain = diagnostic["outcome"] == "velocity_disagreement"
            return None
        estimates, uncertainty = assessment
        refined, refinement = self._refine_target_prediction(motion, candidate, located, now, maximum_error_pixels)
        if refinement["status"] == "accepted":
            refined_diagnostic = {}
            assessment = self._prediction_measurements(refined, located, maximum_error_pixels, refined_diagnostic)
            if assessment is None:
                refinement.update(status="unavailable", reason="target_flow_" + refined_diagnostic["outcome"])
            else:
                candidate = refined
                estimates, uncertainty = assessment
        diagnostic.update(candidate=candidate, flow_refinement=refinement, velocity_disagreement_pixels=uncertainty)
        observed = [localized_axis_measurement(candidate[key], self.localizer.lens, located)
            for key in ("observed_start_ray", "observed_end_ray")]
        displacement = (float(np.linalg.norm(np.asarray(observed[1]["error_pixels"]) - observed[0]["error_pixels"]))
            if all(item is not None for item in observed) else 0.)
        return {**candidate, "velocity_disagreement_pixels": uncertainty,
            "observed_displacement_pixels": displacement}, estimates[0]

    async def aim(
        self, ray: Any, *, maximum_error_pixels: float = MAXIMUM_LIVE_CENTER_ERROR_PIXELS,
        target_provider: Callable[[], list[float]] | None = None,
        target_observation_provider: Callable[[], dict | None] | None = None,
        target_image_provider: Callable[[], Any] | None = None,
        following_observer: Callable[[dict], None] | None = None,
        target_motion: TargetMotion | None = None,
        velocity_probe: dict[str, Any] | None = None,
    ) -> dict[str, Any]:
        if velocity_probe is not None and target_provider is not None:
            raise PanoramaCaptureError("invalid_velocity")
        if type(maximum_error_pixels) not in (int, float) or not 0 < maximum_error_pixels <= MAXIMUM_LIVE_CENTER_ERROR_PIXELS:
            raise PanoramaCaptureError("invalid_arrival_limit")
        self.following_observer = following_observer
        self.target_image_provider = target_image_provider
        self.following_capture = None
        motion = target_motion if target_motion is not None else TargetMotion()

        def read_target():
            updated = target_provider()
            if target_observation_provider is not None:
                motion.observe(target_observation_provider(), updated, time.monotonic())
            return updated

        located = await self.locate()
        if target_provider is not None:
            # Localization can outlast the destination; route only the latest qualified observation.
            ray = np.asarray(read_target())
        reference = self.localizer.target_reference(ray)
        if reference is None:
            raise PanoramaCaptureError("visual_target_unreachable")
        route = reference_path(self.localizer, located["reference_id"], reference["id"])
        visible = (
            ray_to_image_pixel(ray, self.localizer.lens, rotation_matrix=located["rotation_matrix"])
            is not None
        )
        if not visible and route is None:
            raise PanoramaCaptureError("visual_route_unavailable")
        waypoints = []
        if not visible:
            indexed = {item["id"]: item for item in self.localizer.references}
            # Only intermediate directions in the current optical support can
            # be followed. Each new view must re-localize before advancing.
            for identifier in route[1:]:
                waypoints.append(_rotation_basis(indexed[identifier]["rotation_matrix"])[:, 2])
        waypoints.append(np.asarray(ray))
        fine = 0
        last_error: float | None = None
        last_error_target = None
        final_measurement = None
        observations = []
        expired_measurements = 0
        overshoot_recovered = False
        self.scanner.checkpoint["navigation_target_observations"] = observations
        cycle_seconds = 0.
        initial_target_refreshed = False
        prediction_refreshes = 0
        velocity_evidence = None
        fine_responses = {}
        fine_probe_durations = {}

        def target_is_current() -> bool:
            if target_provider is None or np.allclose(read_target(), ray, atol=1e-7, rtol=0):
                return True
            self.scanner.checkpoint["navigation_target_replans"] = self.scanner.checkpoint.get("navigation_target_replans", 0) + 1
            return False

        while waypoints:
            located = await self.locate()
            if (velocity_probe is not None and velocity_evidence is None
                    and self.scanner.physical_state == "stopped"
                    and self._bidirectional_response_qualified(velocity_probe["axis"])
                    and self._retained_pulse_limit(velocity_probe["axis"], located) >= velocity_probe["duration_seconds"]):
                # Fine corrections can consume this envelope; probe once while it is current, then reacquire arrival.
                velocity_evidence = await self.qualify_velocity(**velocity_probe)
                last_error = None
                continue
            if target_provider is not None:
                updated = np.asarray(read_target())
                if not np.allclose(updated, ray, atol=1e-7, rtol=0):
                    ray = updated
                    fine_responses.clear()
                    fine_probe_durations.clear()
                    reference = self.localizer.target_reference(ray)
                    if reference is None:
                        raise PanoramaCaptureError("visual_target_unreachable")
                    waypoints = []
                    if ray_to_image_pixel(ray, self.localizer.lens, rotation_matrix=located["rotation_matrix"]) is None:
                        route = reference_path(self.localizer, located["reference_id"], reference["id"])
                        if route is None:
                            raise PanoramaCaptureError("visual_route_unavailable")
                        indexed = {item["id"]: item for item in self.localizer.references}
                        waypoints = [_rotation_basis(indexed[item]["rotation_matrix"])[:, 2] for item in route[1:]]
                    waypoints.append(ray)
                    last_error = None
            if len(waypoints) > 1 and ray_to_image_pixel(
                ray, self.localizer.lens, rotation_matrix=located["rotation_matrix"]
            ) is not None:
                # Overlap waypoints only acquire sight of the requested ray.
                # Once freshly visible, aim at it instead of visiting centres
                # of every remaining reference photograph.
                waypoints = [np.asarray(ray)]
                last_error = None
            target = waypoints[0]
            final = len(waypoints) == 1
            intermediate = False
            if (
                ray_to_image_pixel(
                    target, self.localizer.lens, rotation_matrix=located["rotation_matrix"]
                )
                is None
                and not final
            ):
                middle = _rotation_basis(located["rotation_matrix"])[:, 2] + target
                if np.linalg.norm(middle) < 0.1:
                    raise PanoramaCaptureError("visual_route_unavailable")
                middle /= np.linalg.norm(middle)
                if (
                    ray_to_image_pixel(
                        middle, self.localizer.lens, rotation_matrix=located["rotation_matrix"]
                    )
                    is None
                ):
                    raise PanoramaCaptureError("visual_route_unavailable")
                target = middle
                intermediate = True
            error = self._error(target, located)
            pixel = ray_to_image_pixel(
                target, self.localizer.lens, rotation_matrix=located["rotation_matrix"]
            )
            if pixel is None:
                raise PanoramaCaptureError("visual_route_unavailable")
            measured_frame = self.scanner.last_frame
            measured_capture = deepcopy((measured_frame or {}).get("capture_evidence", {}))
            measurement_started = time.monotonic()
            try:
                measured = await self._target_measurement(target, located) if final else None
                if final and target_provider is not None:
                    updated = np.asarray(read_target())
                    if not np.allclose(updated, ray, atol=1e-7, rtol=0):
                        rebased = localized_axis_measurement(updated, self.localizer.lens, located)
                        same_frame = (measured_frame is self.scanner.last_frame and measured_capture
                            and measured_capture == self.scanner.last_frame.get("capture_evidence"))
                        if (rebased is not None and same_frame
                                and getattr(self.scanner, "physical_state", None) == "stopped"):
                            if not 0 <= time.monotonic() - measured_frame.get("received_monotonic", 0) <= 1:
                                raise _ExpiredQualifiedFrame()
                            if self.localizer.target_reference(updated) is None:
                                raise PanoramaCaptureError("visual_target_unreachable")
                            # The same qualified camera pose can project a newer subject direction without matching the old patch again.
                            ray = target = updated
                            waypoints = [updated]
                            measured = rebased
                            measured["target_update"] = "projected_with_same_stopped_frame"
                            error = self._error(target, located)
                            last_error = None
                            self.scanner.checkpoint["navigation_target_rebases"] = self.scanner.checkpoint.get("navigation_target_rebases", 0) + 1
            except _ExpiredQualifiedFrame as error:
                # Measurement may consume the last milliseconds of a valid pose.
                # Reobserve and replan while stopped, never dispatch its old pulse
                # or accept its old arrival. Bound this separately from motion.
                expired_measurements += 1
                if expired_measurements > 2:
                    raise
                self.scanner.last_frame = await self._renew_localization_frame(error)
                continue
            measurement_seconds = time.monotonic() - measurement_started
            if final:
                observations.append({
                    "commands": self.commands,
                    "target_ray": np.asarray(target).tolist(),
                    "capture_evidence": self.scanner.last_frame.get("capture_evidence", {}),
                    "measurement": measured,
                })
            if (
                final
                and measured
                and measured["center_error_pixels"] <= maximum_error_pixels
            ):
                if not target_is_current():
                    continue
                final_measurement = measured
                final_geometry = arrival_frame_geometry(measured_frame, located, self.localizer.lens, ray)
                break
            if not final and not intermediate and np.linalg.norm(error) < 0.08:
                waypoints.pop(0)
                last_error = None
                continue
            prediction = None
            supported_axes = [axis for axis in ("pan", "tilt") if self.scanner.capabilities.get("axes", {}).get(axis) is True]
            forecast = None
            if final and cycle_seconds == 0 and target_observation_provider is not None:
                # Prepared observations can already be old at first acquisition.
                # Use their bounded history; do not invent a motor-cycle duration.
                forecast = self._predict_target(motion, located, maximum_error_pixels, None)
            elif final and cycle_seconds > 0 and supported_axes and all(axis in self.response for axis in supported_axes):
                # Arrival also waits for target measurement after the motor/localization cycle.
                forecast = self._predict_target(motion, located, maximum_error_pixels, cycle_seconds + measurement_seconds)
            if forecast is not None:
                candidate, predicted_measurement = forecast
                if predicted_measurement["center_error_pixels"] <= maximum_error_pixels:
                    # A forecast inside the deadband is neither a resolution failure nor observed arrival.
                    prediction_refreshes += 1
                    if prediction_refreshes > 2:
                        raise PanoramaCaptureError("visual_arrival_unconfirmed")
                    self.scanner.last_frame = await self.scanner.refresh_stopped_frame()
                    continue
                measured = predicted_measurement
                prediction = {**candidate, "motion_cycle_seconds": cycle_seconds, "measurement_seconds": measurement_seconds}
                target = np.asarray(candidate["ray"])
                error = self._error(target, located)
                self.scanner.checkpoint["navigation_target_predictions"] = self.scanner.checkpoint.get("navigation_target_predictions", 0) + 1
            near = final and np.linalg.norm(error) < 0.04
            if near and fine >= MAXIMUM_LIVE_FINE_CORRECTIONS:
                raise PanoramaCaptureError("visual_arrival_unconfirmed")
            if near and measured is not None:
                # The image measurement corrects the pose prediction locally.
                scale = measured["analysis_width"] / self.localizer.lens["width"]
                error = np.arctan(
                    np.asarray(measured["error_pixels"])
                    / (np.array([self.localizer.lens["fx"], self.localizer.lens["fy"]]) * scale)
                )
            axes, missing, deferred_axes = self._movement_axes(measured, error, final, maximum_error_pixels)
            fine_control = bool(final and measured
                and measured["center_error_pixels"] <= MAXIMUM_LIVE_CENTER_ERROR_PIXELS * 4
                and self.scanner.capabilities.get("velocity_supported"))
            if missing:
                axis, amount, probe_direction, predicted = self._probe_plan(target, located, missing, error, near)
            else:
                axis, amount = self._correction_plan(axes, error, fine_control)
            pulse_amount, pulse_speed = amount, DEFAULT_CONTINUOUS_PULSE_SPEED
            direction_key = (axis, 1 if amount > 0 else -1)
            directional = self.direction_responses.get(direction_key)
            direction_probe = bool(not missing and directional is None
                and (any(key[0] == axis for key in self.direction_responses)
                     or direction_key in self.stationary_durations)
                and any(key[0] == axis for key in self.stationary_durations))
            fine_response_qualified = (fine_control and axis in self.response
                and _fine_correction_has_measured_response(axis, amount, error, target, self.trace))
            if direction_probe:
                # A reversal has its own startup response; never reuse the other
                # direction's gain for an unobserved long correction.
                pulse_amount = float(np.copysign(
                    min(.48, max(DEFAULT_NAVIGATION_PROBE_SECONDS,
                        self.stationary_durations.get(direction_key, 0) * 2)), amount))
                amount = pulse_amount
            elif directional is not None and (direction_key in self.stationary_durations
                    or fine_control and self.direction_response_samples.get(direction_key, 0) < 2
                    and abs(amount) > directional[0]):
                observed_duration, observed_delta = directional
                stationary_duration = self.stationary_durations.get(direction_key, 0)
                # A weak first response can include startup even without a fully stationary pulse.
                # Identification stays capped at .48 s; measured travel uses the existing overlap-qualified limit.
                limit = self.pulse_limits.get(axis, MAXIMUM_NAVIGATION_PULSE_SECONDS)
                samples = self.direction_response_samples.get(direction_key, 0)
                duration = _startup_pulse_seconds(error, observed_delta, observed_duration,
                    stationary_duration, min(.48, limit) if fine_control else limit,
                    qualified_samples=samples)
                if fine_control and samples == 1:
                    # One response after reversal does not prove a startup delay on every later pulse.
                    duration = min(duration, _startup_pulse_seconds(error, observed_delta,
                        observed_duration, 0, min(.48, limit), qualified_samples=samples))
                pulse_amount = amount = float(np.copysign(duration, amount))
            elif (fine_control and axis in self.response
                    and not fine_response_qualified):
                # Reuse the qualified return controller's fine pulse planner.
                # Convert the observed angular response to local image units;
                # neither radians nor pixels are sent as native motor positions.
                scale = measured["analysis_width"] / self.localizer.lens["width"]
                pixel_derivative = np.array([self.localizer.lens["fx"], self.localizer.lens["fy"]]) * scale / np.cos(error) ** 2
                plan = _continuous_pulse_plan(self.response[axis] * pixel_derivative,
                    np.asarray(measured["error_pixels"]), amount)
                if plan is None:
                    fine_model = fine_responses.get(direction_key)
                    if fine_model is None:
                        speed = _unmeasured_fine_speed(self.scanner.capabilities, axis, direction_key[1], DEFAULT_CONTINUOUS_PULSE_SPEED)
                        if speed is None:
                            raise PanoramaCaptureError("visual_control_resolution_unverified")
                        if not target_is_current():
                            continue
                        duration = fine_probe_durations.get(direction_key, DEFAULT_NAVIGATION_PROBE_SECONDS)
                        trace_count = len(self.trace)
                        try:
                            evidence = await self.qualify_velocity(axis, direction_key[1], speed, duration)
                        except PanoramaCaptureError as error:
                            if (error.code != "visual_response_unavailable"
                                    or self.scanner.physical_state != "stopped"
                                    or len(self.trace) <= trace_count
                                    or self.trace[-1].get("stationary_verified") is not True
                                    or self.trace[-1].get("failure_code") != error.code
                                    or duration >= .48):
                                raise
                            # A verified no-effect pulse permits bounded startup identification, not a gain estimate.
                            fine_probe_durations[direction_key] = min(.48, duration * 2)
                            last_error = None
                            continue
                        fine_responses[direction_key] = (speed, np.asarray(evidence["response"]))
                        last_error = None
                        continue
                    speed, response = fine_model
                    fine_error = np.asarray(measured["error_pixels"])
                    fine_response = response * pixel_derivative
                    fine_amount = -.8 * float(fine_error @ fine_response) / float(fine_response @ fine_response)
                    plan = _continuous_pulse_plan(fine_response, fine_error, fine_amount, measured_speed=speed)
                    if plan is None or np.sign(fine_amount) != direction_key[1]:
                        raise PanoramaCaptureError("visual_control_resolution_unverified")
                duration, pulse_speed, equivalent_amount = plan
                pulse_amount = float(np.copysign(duration, amount))
                amount = equivalent_amount
            can_follow = bool(final and target_provider is not None
                and not missing and not direction_probe
                and self.scanner.capabilities.get("velocity_supported")
                and self._bidirectional_response_qualified(axis)
                and self._retained_pulse_limit(axis, located) >= 1)
            following_prediction = prediction
            if can_follow and following_prediction is None:
                following_forecast = self._predict_target(motion, located, maximum_error_pixels, None)
                following_prediction = following_forecast[0] if following_forecast is not None else None
            if (can_follow and target_observation_provider is not None and following_prediction is None
                    and self.target_prediction_uncertain and cycle_seconds == 0 and not initial_target_refreshed):
                # Reuse the stopped-frame barrier once when the initial target derivatives disagree.
                initial_target_refreshed = True
                self.scanner.last_frame = await self.scanner.refresh_stopped_frame()
                self.scanner.checkpoint["navigation_target_refreshes"] = 1
                continue
            following_acquisition = bool(can_follow and following_prediction is not None
                and following_prediction.get("observed_displacement_pixels", 0) >= max(4.,
                    2 * located["validation_p95_pixels"] * ANALYSIS_WIDTH / located["analysis_width"]))
            if following_acquisition:
                # Preserve planned travel while leaving the qualified window open for feedback.
                window = min(2., self._retained_pulse_limit(axis, located))
                pulse_speed = DEFAULT_CONTINUOUS_PULSE_SPEED * min(1., abs(amount) / window)
                pulse_amount = float(np.copysign(window, amount))
                amount = pulse_amount * pulse_speed / DEFAULT_CONTINUOUS_PULSE_SPEED
            if not target_is_current():
                continue
            if near and not missing and not direction_probe:
                # Identification consumes the shared command budget, not the fine-correction allowance.
                fine += 1
            before = self._error(target, located)
            self.scanner.checkpoint["navigation_step"] = {
                "command": self.commands + 1,
                "target_kind": "final" if final else "intermediate",
                "target_ray": np.asarray(target).tolist(),
                "observed_target_ray": np.asarray(ray).tolist(),
                "prediction": prediction,
                "before_error_radians": before.tolist(),
                "response_before": _response_frame_observation(located, measured_frame),
                "planning_error_radians": error.tolist(),
                "planning_response": self.response[axis].tolist() if axis in self.response else None,
                "fine_control": fine_control,
                "following_acquisition": following_acquisition,
                "missing_response_axes": missing,
                "deferred_response_axes": deferred_axes,
                "kind": "probe" if missing or direction_probe else "correction",
                "axis": axis,
                "amount": pulse_amount,
                "speed": pulse_speed,
                "fine_response_qualified": fine_response_qualified,
                "reference_probe_direction": probe_direction if missing else None,
                "probe_reason": ("missing_axis_response" if missing else "unmeasured_direction" if direction_probe else None),
                "probe_direction_decision": deepcopy(getattr(self, "last_probe_direction_decision", {})) if missing else None,
                "automatic_approach": bool(missing and predicted is not None and not near),
                "response_direction": direction_key[1],
                "stationary_duration_seconds": self.stationary_durations.get(direction_key),
            }
            planned_frame_received = measured_frame.get("received_monotonic", 0)
            def guard_target_dispatch():
                if following_acquisition and self._retained_pulse_limit(axis, located) < abs(pulse_amount):
                    raise PanoramaCaptureError("visual_response_unavailable")
                updated = np.asarray(read_target())
                frame_age = time.monotonic() - planned_frame_received
                if not 0 <= frame_age <= 1:
                    raise _TargetDispatchChanged("frame_expired", frame_age)
                if not np.allclose(updated, ray, atol=1e-7, rtol=0):
                    old = localized_axis_measurement(ray, self.localizer.lens, located)
                    new = localized_axis_measurement(updated, self.localizer.lens, located)
                    if old is None or new is None:
                        raise _TargetDispatchChanged("target_projection_unavailable", frame_age)
                    shift = float(np.linalg.norm(np.asarray(new["error_pixels"]) - old["error_pixels"]))
                    if shift > maximum_error_pixels / 2:
                        # Recompute through the same planner; a changed target is safe only for an identical coarse command.
                        if (final and not near and not fine_control and prediction is None
                                and not self.stationary_durations
                                and new["center_error_pixels"] > MAXIMUM_LIVE_CENTER_ERROR_PIXELS * 4
                                and self.localizer.target_reference(updated) is not None):
                            updated_error = self._error(updated, located)
                            replanned = None
                            if np.linalg.norm(updated_error) >= .04:
                                updated_axes, updated_missing, _ = self._movement_axes(
                                    new, updated_error, True, maximum_error_pixels)
                                if not missing and not updated_missing:
                                    replanned = self._correction_plan(updated_axes, updated_error, False)
                                elif (missing and updated_missing and not self.response
                                        and not self.direction_responses and predicted is None
                                        and probe_direction is not None):
                                    new_axis, new_amount, new_direction, new_approach = self._probe_plan(
                                        updated, located, updated_missing, updated_error, False)
                                    if new_direction == probe_direction and new_approach is None:
                                        replanned = new_axis, new_amount
                            if (replanned == (axis, pulse_amount)
                                    and pulse_speed == DEFAULT_CONTINUOUS_PULSE_SPEED
                                    and 0 <= time.monotonic() - planned_frame_received <= 1):
                                self.scanner.checkpoint["navigation_step"]["dispatch_replan"] = {
                                    "target_ray": updated.tolist(), "target_shift_pixels": shift,
                                    "frame_age_seconds": frame_age, "same_command": True}
                                if self.trace:
                                    self.trace[-1]["dispatch_replan"] = self.scanner.checkpoint["navigation_step"]["dispatch_replan"]
                                return
                        raise _TargetDispatchChanged("target_shifted", frame_age, shift)
            self.dispatch_guard = guard_target_dispatch if target_provider is not None else self.fixed_point_guard
            # Independent of response qualification, transport and pulse speed.
            self.observation_guard = (lambda: read_target()) if target_provider is not None else None
            # Static pointing also corrects from live pose; only moving targets may renew the following window.
            self.motion_feedback_target = (lambda: (
                read_target() if target_provider is not None else target, maximum_error_pixels)) if (
                final and not missing and not direction_probe
                and (pulse_speed == DEFAULT_CONTINUOUS_PULSE_SPEED or following_acquisition)) else None
            # Moving targets keep the qualified feedback window even near centre.
            # Static fine positioning and unqualified probes remain finite.
            self.following_seconds = MAXIMUM_FOLLOWING_WINDOW_SECONDS if (
                target_provider is not None and self.motion_feedback_target is not None and (not fine_control or following_acquisition)
                and self.scanner.capabilities.get("velocity_supported")
                and directional is not None and 1 <= abs(pulse_amount) <= self.pulse_limits.get(axis, 0)
            ) else None
            self.motion_prediction = lambda geometry, seconds: self._predict_target(
                motion, geometry, maximum_error_pixels, seconds)
            pulse_started = time.monotonic()
            commands_before_pulse = self.commands
            try:
                if pulse_speed == DEFAULT_CONTINUOUS_PULSE_SPEED:
                    await self._pulse(axis, pulse_amount)
                else:
                    await self._pulse(axis, pulse_amount, speed=pulse_speed,
                        **({"maximum_following_speed": DEFAULT_CONTINUOUS_PULSE_SPEED} if self.following_seconds is not None else {}))
            except _ExpiredQualifiedFrame as error:
                if self.fixed_point_stop is not None and self.commands != commands_before_pulse:
                    # Persisted/transport work is never a retriable observation.
                    raise
                if near:
                    fine -= 1
                expired_measurements += 1
                if expired_measurements > 2:
                    raise
                self.scanner.last_frame = await self._renew_localization_frame(error)
                continue
            except _TargetDispatchChanged:
                if near:
                    fine -= 1
                self.scanner.checkpoint["navigation_target_replans"] = self.scanner.checkpoint.get("navigation_target_replans", 0) + 1
                continue
            finally:
                self.dispatch_guard = None
                self.observation_guard = None
                self.motion_feedback_target = None
                self.following_seconds = None
                self.motion_prediction = None
            if self.last_pulse_feedback_stop:
                # The command ended before its planned duration. Its endpoint
                # cannot qualify the full-pulse gain or a stationary boundary.
                self.trace[-1]["response_qualified"] = False
                self.trace[-1]["stationary_verified"] = False
                last_error = None
                continue
            self.trace[-1]["response_duration_seconds"] = amount
            expired_measurements = 0
            after = await self.locate()
            self.trace[-1]["response_after"] = _response_frame_observation(after, self.scanner.last_frame)
            cycle_seconds = time.monotonic() - pulse_started
            updated = self._error(target, after)
            response = (updated - before) / amount
            pixel_delta = self._response_pixel_delta(before, updated)
            self.trace[-1].update(
                observed_error_radians=updated.tolist(), response=response.tolist(),
                response_pixel_delta=float(pixel_delta),
                motion_match=_response_motion_match(self.last_pulse_match),
            )
            if pulse_speed != DEFAULT_CONTINUOUS_PULSE_SPEED:
                # Compare only with a response actually measured at this speed.
                fine_model = fine_responses.get(direction_key)
                if fine_model is None or fine_model[0] != pulse_speed:
                    raise PanoramaCaptureError("visual_response_unavailable")
                expected_delta = fine_model[1] * amount
                observed_delta = updated - before
                ratio = float(np.linalg.norm(observed_delta) / max(np.linalg.norm(expected_delta), 1e-6))
                self.trace[-1].update(response_ratio=ratio, response=response.tolist(), response_qualified=False)
                if np.dot(observed_delta, expected_delta) <= 0 or not MINIMUM_RESPONSE_RATIO <= ratio <= MAXIMUM_RESPONSE_RATIO:
                    if final and prediction is None and getattr(self.scanner, "physical_state", None) == "stopped":
                        measured = await self._target_measurement(target, after)
                        if measured and measured["center_error_pixels"] <= maximum_error_pixels and target_is_current():
                            # Pixels can prove arrival even when the actuator model failed; never retain that model.
                            self.response.pop(axis, None)
                            self.response_rotations.pop(axis, None)
                            self.pulse_limits.pop(axis, None)
                            self.pulse_capacity.pop(axis, None)
                            for direction in (-1, 1):
                                self.direction_responses.pop((axis, direction), None)
                                self.direction_response_samples.pop((axis, direction), None)
                                self.stationary_durations.pop((axis, direction), None)
                            self.trace[-1]["arrival_after_unmodeled_velocity"] = True
                            final_measurement = measured
                            final_geometry = arrival_frame_geometry(self.scanner.last_frame, after, self.localizer.lens, ray)
                            break
                    self.trace[-1]["failure_code"] = "visual_response_inconsistent"
                    raise PanoramaCaptureError("visual_response_inconsistent")
            if (self.last_pulse_stationary or np.linalg.norm(response) < 0.01
                    or pixel_delta < MINIMUM_QUALIFIED_RESPONSE_PIXELS):
                self.trace[-1]["response_qualified"] = False
                if final:
                    try:
                        measured = await self._target_measurement(target, after)
                    except _ExpiredQualifiedFrame as error:
                        # A no-effect window can consume the observation's age
                        # budget. Renew while stopped, never repeat its pulse.
                        self.scanner.last_frame = await self._renew_localization_frame(error)
                        after = await self.locate()
                        measured = await self._target_measurement(target, after)
                    observations.append({
                        "commands": self.commands,
                        "capture_evidence": self.scanner.last_frame.get("capture_evidence", {}),
                        "measurement": measured,
                    })
                    if (
                        measured
                        and measured["center_error_pixels"] <= maximum_error_pixels
                        and prediction is None
                    ):
                        if not target_is_current():
                            continue
                        final_measurement = measured
                        final_geometry = arrival_frame_geometry(self.scanner.last_frame, after, self.localizer.lens, ray)
                        break
                if (not self.last_pulse_stationary and axis in self.response
                        and pixel_delta < MINIMUM_QUALIFIED_RESPONSE_PIXELS):
                    # Subpixel drift must not replace a measured gain and amplify the next pulse.
                    continue
                matched_displacement = self.last_pulse_match.get("displacement", float("inf"))
                if matched_displacement >= MINIMUM_QUALIFIED_RESPONSE_PIXELS:
                    target_displacement = _matched_target_displacement(
                        self.last_pulse_match, target, self.localizer.lens, located)
                    self.trace[-1]["matched_target_displacement_pixels"] = target_displacement
                    if target_displacement is not None:
                        matched_displacement = target_displacement
                if (axis in missing and abs(amount) < .48
                        and self.scanner.capabilities.get("velocity_supported")
                        and getattr(self.scanner, "physical_state", None) == "stopped"
                        and self.last_pulse_match.get("verified") is True
                        and self.last_pulse_match.get("overlap", 0) >= .85
                        and 0 < matched_displacement < MINIMUM_QUALIFIED_RESPONSE_PIXELS
                        and 0 < pixel_delta < MINIMUM_QUALIFIED_RESPONSE_PIXELS):
                    # A causal, stopped small effect can extend identification, not qualify a gain.
                    self.probe_durations[axis] = _next_probe_seconds(amount)
                    self.trace[-1].update(next_probe_seconds=self.probe_durations[axis],
                                         small_effect_observed=True)
                    continue
                if (self.last_pulse_stationary and pulse_speed == DEFAULT_CONTINUOUS_PULSE_SPEED
                        and self.scanner.capabilities.get("velocity_supported")):
                    self.direction_response_samples.pop(direction_key, None)
                    self.stationary_durations[direction_key] = max(
                        self.stationary_durations.get(direction_key, 0), abs(pulse_amount))
                    if directional is not None and directional[0] > abs(pulse_amount):
                        continue
                    if abs(pulse_amount) < .48 and any(key[0] == axis for key in self.direction_responses):
                        # A verified dead zone needs identification in this direction, even if only the opposite was measured.
                        self.direction_responses.pop(direction_key, None)
                        continue
                if ((axis in missing or direction_probe) and self.last_pulse_stationary
                        and abs(amount) < 0.48
                        and self.scanner.capabilities.get("velocity_supported")):
                    # Some axes start after 0.24 s. Each increase needs a new
                    # causal no-effect observation; never infer a motor gain.
                    self.probe_durations[axis] = _next_probe_seconds(amount)
                    self.trace[-1]["next_probe_seconds"] = self.probe_durations[axis]
                    continue
                raise PanoramaCaptureError("visual_response_unavailable")
            # A device need not scale motion linearly with requested velocity.
            if pulse_speed == DEFAULT_CONTINUOUS_PULSE_SPEED:
                self._remember_axis_response(axis, pulse_amount, response, after, updated - before)
            magnitude = float(np.linalg.norm(updated))
            self.trace[-1].update(error_radians=magnitude, response=response.tolist(),
                                 response_qualified=pulse_speed == DEFAULT_CONTINUOUS_PULSE_SPEED,
                                 next_pulse_limit=self.pulse_limits.get(axis, MAXIMUM_NAVIGATION_PULSE_SECONDS))
            if last_error is not None and not np.array_equal(last_error_target, target):
                # A new overlap waypoint must compare departure and arrival for that same ray.
                last_error = float(np.linalg.norm(before))
            if not missing and not direction_probe and last_error is not None and magnitude > last_error * 1.2:
                index = 0 if axis == "pan" else 1
                observed_pixels = np.linalg.norm(np.tan(updated)
                    * np.array([self.localizer.lens["fx"], self.localizer.lens["fy"]])
                    * ANALYSIS_WIDTH / self.localizer.lens["width"])
                if (overshoot_recovered or not final or before[index] * updated[index] >= 0
                        or observed_pixels > MAXIMUM_LIVE_CENTER_ERROR_PIXELS):
                    raise PanoramaCaptureError("visual_correction_diverged")
                # One observed crossing inside the arrival envelope can be corrected; oscillation cannot.
                overshoot_recovered = True
                self.trace[-1]["bounded_overshoot_recovery"] = True
            last_error = magnitude
            last_error_target = np.array(target, copy=True)
        if final_measurement is None:
            raise PanoramaCaptureError("visual_arrival_unconfirmed")
        if velocity_probe is not None and velocity_evidence is None:
            raise PanoramaCaptureError("visual_response_unavailable")
        return self._arrival_evidence(ray, final_measurement, final_geometry, velocity_evidence)

    def _arrival_evidence(self, ray: Any, measurement: dict, geometry: dict | None,
                          velocity_evidence: dict | None = None) -> dict:
        return {
            "verified": True,
            "kind": "visual_aim_verified",
            "timing_basis": "local_observation",
            "physical_capture_verified": False,
            "capture_evidence": self.scanner.last_frame.get("capture_evidence", {}),
            "measurement": measurement,
            "frame_geometry": geometry,
            "commands": self.commands,
            "target_ray": np.asarray(ray).tolist(),
            **({"velocity_probe": velocity_evidence} if velocity_evidence is not None else {}),
        }


def _matches_observed_absolute_return(checkpoint: dict, return_epoch: str, error: np.ndarray) -> bool:
    """The current visual error must still agree with this epoch's stopped recall."""
    recall = checkpoint.get("return_coarse_recall")
    if (not isinstance(recall, dict) or recall.get("epoch") != return_epoch
            or recall.get("state") != "observed" or recall.get("kind") != "absolute"
            or recall.get("after_match_verified") is not True):
        return False
    overlap = _finite(recall.get("after_overlap"))
    shift = recall.get("after_shift")
    return bool(overlap is not None and .85 <= overlap <= 1
                and isinstance(shift, list) and len(shift) == 2
                and all(_finite(value) is not None for value in shift)
                and np.linalg.norm(error - shift) <= 1)


async def correct_reference(scanner: _Scan, reference: np.ndarray, result: dict, *, maximum_error_pixels: float = 3,
                            direction_provider: Callable[[str, dict, dict], Awaitable[int | None]] | None = None) -> dict:
    """Use the remaining shared return budget for visually observed pulses."""
    if type(maximum_error_pixels) not in (int, float) or not 0 < maximum_error_pixels <= MAXIMUM_LIVE_CENTER_ERROR_PIXELS:
        raise PanoramaCaptureError("invalid_target")
    # Acquisition keeps its ranked photograph; correction uses the committed live observation.
    result = {**result, "frame": result.get("observation_frame", result["frame"])}
    responses: dict[str, np.ndarray] = {}
    response_directions: dict[str, int] = {}
    response_speeds: dict[str, float] = {}
    stationary_durations: dict[tuple[str, int], float] = {}
    directional_responses: dict[tuple[str, int], tuple[float, np.ndarray]] = {}
    directional_samples: dict[tuple[str, int], int] = {}
    pending_probe: tuple[str, float, float] | None = None
    previous = scanner.checkpoint.get("return_corrections", [])
    # The checkpoint belongs to one panorama job. Every return-only invocation
    # therefore sees the same physical-command budget. An uncertain or rejected
    # invocation is terminal; a new job gets a new checkpoint and fresh budget.
    trace_is_valid = isinstance(previous, list)
    trace = previous if trace_is_valid else []
    previous_state = scanner.checkpoint.get("return_correction_state")
    epoch_value = scanner.checkpoint.get("return_epoch", "final")
    return_epoch = epoch_value if isinstance(epoch_value, str) and epoch_value else "final"
    response_samples = _qualified_response_counts(trace, return_epoch=return_epoch)
    scanner.checkpoint["return_corrections"] = trace
    persist = getattr(scanner, "_persist", None)
    command_trace = _return_correction_commands(scanner.checkpoint)
    history_failure = (
        _return_history_failure(trace, command_trace)
        if trace_is_valid
        else "return_correction_trace_invalid"
    )
    remaining_corrections = max(0, MAXIMUM_FINE_CORRECTIONS - len(command_trace))
    terminal_state = (
        "complete"
        if not remaining_corrections and previous_state == "complete"
        else "budget_exhausted"
        if not remaining_corrections
        else "stopped"
    )
    model_loaded = False
    requalification = None
    for _ in range(remaining_corrections):
        comparison = await _return_match(scanner, reference, result["frame"]["image"], matcher=_match)
        measurement = _visual_measurement(comparison)
        if measurement is None or measurement[0] < 0.85:
            terminal_state = "rejected"
            break
        _, comparison_displacement, shift_x, shift_y = measurement
        if comparison_displacement <= maximum_error_pixels:
            terminal_state = (
                "rejected" if trace and isinstance(trace[-1], dict) and trace[-1].get("initial_fine_probe") is True
                and getattr(scanner, "physical_state", None) not in {"stopped", "restored"}
                else "complete"
            )
            break
        if not model_loaded:
            requalification = observed_return_requalification(scanner, comparison)
            small_probe = (trace[-1] if trace and _small_return_probe(trace[-1], return_epoch)
                and sum(_small_return_probe(item, return_epoch) for item in trace) == 1
                and getattr(scanner, "physical_state", None) == "stopped"
                and np.linalg.norm(np.asarray(trace[-1]["after_shift"]) - np.asarray(measurement[2:])) <= 1
                else None)
            if requalification is not None:
                responses, response_directions, response_speeds, resume_failure = {}, {}, {}, None
            elif history_failure is not None:
                responses, response_directions, response_speeds, resume_failure = {}, {}, {}, history_failure
            else:
                responses, response_directions, response_speeds, resume_failure = _persisted_return_responses(
                    trace, measurement, return_epoch=return_epoch)
            model_loaded = True
            if resume_failure is not None:
                scanner.checkpoint["return_correction_resume"] = {
                    "state": "blocked",
                    "reason": resume_failure,
                    "return_epoch": return_epoch,
                }
                terminal_state = "resume_unavailable"
                break
            scanner.checkpoint["return_correction_resume"] = {
                "state": "requalifying" if requalification is not None else "verified" if responses else "not_required",
                "axes": sorted(responses),
                "return_epoch": return_epoch,
            }
            if requalification is None and previous_state in {"failed", "rejected", "resume_unavailable"} and not (
                    previous_state == "rejected" and small_probe is not None):
                terminal_state = "resume_unavailable"
                scanner.checkpoint["return_correction_resume"].update(
                    state="blocked",
                    reason="return_correction_terminal_state",
                )
                break
        error = np.array([shift_x, shift_y])
        axes = [
            axis
            for axis in ("pan", "tilt")
            if scanner.capabilities.get("axes", {}).get(axis) is True
        ]
        missing = [axis for axis in axes if axis not in responses]
        known = [axis for axis in axes if axis in responses]
        matrix = (
            np.column_stack([responses[axis] for axis in known])
            if known
            else np.empty((2, 0))
        )
        residual = (
            error - matrix @ np.linalg.lstsq(matrix, error, rcond=None)[0]
            if known
            else error
        )
        axis = None
        amount = 0.0
        command_kind = "probe"
        outbound_seed: dict[str, Any] | None = None
        probe_direction = None
        # Once a probe has measured an axis, consume that information before
        # probing another unknown sign. This is coordinate descent over the
        # observed local Jacobian and prevents a sequence of unrelated blind
        # pulses such as pan+, tilt+.
        if requalification is not None:
            axis, amount, command_kind = requalification["axis"], requalification["amount"], "observed_pulse_requalification"
        elif known:
            try:
                # A single measured probe establishes direction only.  Do not
                # extrapolate it into a larger pulse until a second observed
                # response in this return epoch has confirmed local behavior.
                maximum = (
                    0.15
                    if all(response_samples.get(candidate_axis, 0) >= 2 for candidate_axis in known)
                    else 0.08
                )
                command = correction_step(matrix, error, maximum=maximum)
            except PanoramaCaptureError:
                command = np.zeros(len(known), dtype=np.float64)
            current_norm = float(np.linalg.norm(error))
            minimum_improvement = max(0.25, current_norm * 0.01)
            candidates = []
            for index, candidate_axis in enumerate(known):
                candidate_amount = float(command[index])
                if abs(candidate_amount) < 0.001:
                    continue
                predicted = float(
                    np.linalg.norm(error + responses[candidate_axis] * candidate_amount)
                )
                if predicted <= current_norm - minimum_improvement:
                    candidates.append((predicted, candidate_axis, candidate_amount))
            if candidates:
                _, axis, amount = min(candidates)
                command_kind = "correction"
        identification_seconds = .08
        probe_speed = None
        if pending_probe is not None:
            axis, amount, probe_speed = pending_probe
            identification_seconds = abs(amount)
            command_kind = "probe" if probe_speed == DEFAULT_CONTINUOUS_PULSE_SPEED else "velocity_probe"
            pending_probe = None
        if axis is None and missing and np.linalg.norm(residual) > 2:
            seeded = _outbound_inverse_probe(
                scanner.checkpoint, error, return_epoch=return_epoch, missing_axes=missing
            )
            if seeded is not None:
                axis, amount, outbound_seed = seeded
                if amount == 0:
                    trace.append({
                        "axis": axis, "state": "rejected", "verified": False,
                        "reason": "visual_control_resolution_unverified",
                        "outbound_seed": outbound_seed, "return_epoch": return_epoch,
                    })
                    terminal_state = "rejected"
                    if callable(persist):
                        await persist()
                    break
                command_kind = (
                    "outbound_inverse_probe"
                    if np.sign(amount) != outbound_seed["outbound_direction"]
                    else "outbound_direction_probe"
                )
            else:
                axis = max(
                    missing,
                    key=lambda name: abs(residual[0 if name == "pan" else 1]),
                )
                if direction_provider is not None and scanner.capabilities.get("velocity_supported") is True:
                    probe_direction = await direction_provider(axis, result["frame"], comparison)
                    if type(probe_direction) is not int or probe_direction not in (-1, 1):
                        probe_direction = None
                amount = 0.08 * (probe_direction if probe_direction is not None else 1)
                command_kind = "probe"
        if (trace and _small_return_probe(trace[-1], return_epoch)
                and sum(_small_return_probe(item, return_epoch) for item in trace) == 1
                and trace[-1]["axis"] in missing):
            axis, amount, command_kind = trace[-1]["axis"], trace[-1]["amount"], "probe"
            probe_direction = None
        if axis is None:
            break
        direction = 1 if amount > 0 else -1
        measured_direction = axis in responses and response_directions[axis] == direction
        if not measured_direction and requalification is None:
            # Reversing an axis requires its own short observation; do not apply
            # the gain measured in the other direction to a larger correction.
            amount = direction * identification_seconds
            if command_kind not in {"outbound_inverse_probe", "outbound_direction_probe", "velocity_probe"}:
                command_kind = "direction_probe" if axis in responses else "probe"
        pulse_seconds = abs(amount)
        pulse_speed = (probe_speed if probe_speed is not None else
                       requalification["velocity"] if requalification is not None else
                       response_speeds[axis] if measured_direction else DEFAULT_CONTINUOUS_PULSE_SPEED)
        effective_amount = amount
        velocity_probe = command_kind == "velocity_probe"
        # A full identification pulse can bounce across the reference after
        # a reversal. Keep the same visual arrival gate and command budget.
        policy = scanner.checkpoint.get("acquisition_policy")
        regional = isinstance(policy, dict) and policy.get("version") == 4
        near_reversal = (
            command_kind == "direction_probe"
            and regional
            and comparison_displacement <= maximum_error_pixels + MINIMUM_QUALIFIED_RESPONSE_PIXELS
            and trace and trace[-1].get("axis") == axis
            and trace[-1].get("response_qualified") is True
        )
        initial_fine_probe = bool(
            ((not command_trace and command_kind == "probe") or near_reversal)
            # Preserve useful framing while measuring the first unqualified response.
            and comparison_displacement <= max(MAXIMUM_LIVE_CENTER_ERROR_PIXELS,
                                               maximum_error_pixels + MINIMUM_QUALIFIED_RESPONSE_PIXELS)
            and scanner.capabilities.get("velocity_supported") is True
        )
        if initial_fine_probe:
            pulse_speed = next((speed for speed in FINE_CONTINUOUS_SPEEDS
                if speed < DEFAULT_CONTINUOUS_PULSE_SPEED and _exact_velocity_supported(
                    scanner.capabilities, {"pan": 0., "tilt": 0., axis: direction * speed})),
                DEFAULT_CONTINUOUS_PULSE_SPEED)
            initial_fine_probe = pulse_speed != DEFAULT_CONTINUOUS_PULSE_SPEED
            # Some motors step across the reference even at the lowest speed.
            # Shorten only the first probe, without assuming a proportional response.
            if (initial_fine_probe and regional and not command_trace
                    and pulse_seconds > MINIMUM_CONTINUOUS_PULSE_SECONDS
                    and getattr(scanner, "physical_state", None) == "stopped"
                    and _matches_observed_absolute_return(scanner.checkpoint, return_epoch, error)):
                pulse_seconds = MINIMUM_CONTINUOUS_PULSE_SECONDS
                effective_amount = direction * pulse_seconds
        startup_delta = None
        direction_key = (axis, direction)
        if not velocity_probe and measured_direction and direction_key in stationary_durations and direction_key in directional_responses:
            observed_duration, observed_delta = directional_responses[direction_key]
            stationary_duration = stationary_durations[direction_key]
            pulse_seconds = _startup_pulse_seconds(error, observed_delta, observed_duration, stationary_duration, .48,
                qualified_samples=directional_samples.get(direction_key, 0))
            if directional_samples.get(direction_key, 0) == 1:
                pulse_seconds = min(pulse_seconds, _startup_pulse_seconds(error, observed_delta, observed_duration, 0, .48,
                    qualified_samples=1))
            effective_amount = direction * pulse_seconds
            startup_delta = observed_delta * (pulse_seconds - stationary_duration) / (observed_duration - stationary_duration)
        elif not velocity_probe and measured_direction and scanner.capabilities.get("velocity_supported"):
            plan = _continuous_pulse_plan(responses[axis], error, amount, measured_speed=pulse_speed)
            if plan is not None and response_samples.get(axis, 0) == 1:
                # A weak reversal may include backlash; the previous gain only vetoes unsafe travel.
                for observation in reversed(trace):
                    if (observation.get("return_epoch") == return_epoch and observation.get("axis") == axis
                            and observation.get("response_qualified") is True
                            and observation.get("response_direction") == -direction
                            and observation.get("response_velocity") == pulse_speed):
                        previous_response = np.asarray(observation["response_vector"], dtype=float)
                        if np.linalg.norm(error + previous_response * plan[2]) > np.linalg.norm(error):
                            plan = None
                        break
            if plan is None:
                speed = _unmeasured_fine_speed(scanner.capabilities, axis, direction, pulse_speed)
                if speed is not None:
                    velocity_probe = True
                    command_kind = "velocity_probe"
                    plan = (MINIMUM_CONTINUOUS_PULSE_SECONDS, speed, direction * MINIMUM_CONTINUOUS_PULSE_SECONDS)
            if plan is None:
                trace.append(
                    {
                        "axis": axis,
                        "amount": amount,
                        "before_pixels": comparison_displacement,
                        "direction_measured": True,
                        "verified": False,
                        "state": "rejected",
                        "reason": "visual_control_resolution_unverified",
                    }
                )
                if callable(persist):
                    await persist()
                terminal_state = "rejected"
                break
            pulse_seconds, pulse_speed, effective_amount = plan
        velocity_measured = (
            measured_direction
            and response_speeds.get(axis, DEFAULT_CONTINUOUS_PULSE_SPEED) == pulse_speed
        )
        expected_delta = (startup_delta if startup_delta is not None else
                          responses[axis] * effective_amount if velocity_measured else None)
        entry = {
            "kind": command_kind,
            "axis": axis,
            "amount": effective_amount,
            "requested_amount": amount,
            "pulse_seconds": pulse_seconds,
            "velocity": pulse_speed,
            **({"initial_fine_probe": True} if initial_fine_probe else {}),
            "before_pixels": comparison_displacement,
            "before_overlap": measurement[0],
            "before_shift": [shift_x, shift_y],
            "before_match_verified": True,
            "expected_shift_delta": (
                expected_delta.tolist() if expected_delta is not None else None
            ),
            "direction_measured": measured_direction,
            "velocity_measured": velocity_measured,
            "qualified_response_samples": response_samples.get(axis, 0),
            "prediction_basis": (
                "finite_response_with_startup" if startup_delta is not None else
                "measured_velocity"
                if velocity_measured
                else None
            ),
            "outbound_seed": outbound_seed,
            "reference_probe_direction": probe_direction,
            "return_epoch": return_epoch,
            "expected_frame_evidence": dict(
                result["frame"].get("capture_evidence", {})
            ),
            "verified": False,
            "match_verified": False,
            "response_qualified": False,
            "state": "planned",
            **({"requalification": requalification} if requalification is not None else {}),
        }
        _append_return_correction_command(
            scanner.checkpoint,
            trace,
            entry,
            modality=(
                "visual_continuous"
                if scanner.capabilities.get("velocity_supported") is True
                else "visual_relative"
            ),
        )
        scanner.checkpoint["return_correction_state"] = "active"
        if callable(persist):
            await persist()
        try:
            pulse_options = (
                {"speed": pulse_speed}
                if pulse_speed != DEFAULT_CONTINUOUS_PULSE_SPEED
                else {}
            )
            moved = await scanner._pulse(
                axis,
                direction,
                pulse_seconds,
                expected_frame=result["frame"],
                **pulse_options,
            )
        except PanoramaCaptureError as error:
            entry.update(reason=error.code, state="failed")
            scanner.checkpoint["return_correction_state"] = "failed"
            if callable(persist):
                await persist()
            raise
        moved = {**moved, "frame": moved.get("observation_frame", moved["frame"])}
        observed = await _return_match(scanner, reference, moved["frame"]["image"], matcher=_match)
        result = moved
        observed_measurement = _visual_measurement(observed)
        entry.update(
            after_pixels=(observed_measurement[1] if observed_measurement is not None else None),
            after_overlap=(observed_measurement[0] if observed_measurement is not None else None),
            after_shift=(
                [observed_measurement[2], observed_measurement[3]]
                if observed_measurement is not None
                else None
            ),
            after_code=(observed.get("code") if isinstance(observed.get("code"), str) else None),
            verified=observed_measurement is not None,
            match_verified=observed_measurement is not None,
            stationary=moved.get("stationary") is True,
            motion_match=deepcopy(moved.get("match")),
            state="observed",
        )
        if callable(persist):
            await persist()
        if observed_measurement is None:
            entry["reason"] = observed.get("code", "visual_response_unavailable")
            if callable(persist):
                await persist()
            terminal_state = "rejected"
            break
        observed_overlap, observed_displacement, observed_shift_x, observed_shift_y = (
            observed_measurement
        )
        if observed_overlap < 0.85:
            entry["reason"] = "insufficient_overlap"
            if callable(persist):
                await persist()
            terminal_state = "rejected"
            break
        if (initial_fine_probe or velocity_probe) and getattr(scanner, "physical_state", None) != "stopped":
            entry["reason"] = "stop_unconfirmed"
            terminal_state = "rejected"
            if callable(persist):
                await persist()
            break
        if initial_fine_probe and observed_displacement <= maximum_error_pixels:
            # Arrival can be observed even when the small response cannot qualify a motor gain.
            entry["arrival_verified"] = True
            terminal_state = "complete"
            if callable(persist):
                await persist()
            break
        updated = np.array([observed_shift_x, observed_shift_y])
        if np.linalg.norm(updated - error) < 2:
            entry["reason"] = "visual_response_unavailable"
            movement = _visual_measurement(moved.get("match", {}))
            probe_limit = .15 if velocity_probe else .48
            if (command_kind in {"probe", "direction_probe", "velocity_probe"} and moved.get("stationary") is True
                    and (pulse_speed == DEFAULT_CONTINUOUS_PULSE_SPEED or velocity_probe)
                    and scanner.capabilities.get("velocity_supported") is True
                    and getattr(scanner, "physical_state", None) == "stopped"
                    and movement is not None and movement[0] >= .85 and 0 <= movement[1] < 2
                    and abs(observed_displacement - comparison_displacement) <= 1 and pulse_seconds < probe_limit):
                # The same invocation may identify a stopped dead zone; a restart never renews its budget.
                stationary_durations[direction_key] = pulse_seconds
                pending_probe = (axis, direction * min(probe_limit, _next_probe_seconds(pulse_seconds)), pulse_speed)
                entry["next_probe_seconds"] = abs(pending_probe[1])
                if callable(persist):
                    await persist()
                continue
            if callable(persist):
                await persist()
            if (_small_return_probe(entry, return_epoch)
                    and getattr(scanner, "physical_state", None) == "stopped"
                    and sum(_small_return_probe(item, return_epoch) for item in trace) == 1):
                # Repeat the same bounded identification pulse once; do not extrapolate its tiny effect.
                continue
            terminal_state = "rejected"
            break
        if (
            command_kind == "probe"
            and observed_displacement
            > comparison_displacement * MAXIMUM_PROBE_ERROR_GROWTH_RATIO
        ) or (
            command_kind != "probe"
            and observed_displacement > comparison_displacement
        ):
            entry["reason"] = "visual_error_increased"
            if callable(persist):
                await persist()
            terminal_state = "rejected"
            break
        if expected_delta is not None:
            ratio = float(np.linalg.norm(updated - error) / max(np.linalg.norm(expected_delta), 1e-6))
            entry["response_ratio"] = ratio
            if np.dot(updated - error, expected_delta) <= 0 or not MINIMUM_RESPONSE_RATIO <= ratio <= MAXIMUM_RESPONSE_RATIO:
                entry["reason"] = "visual_response_inconsistent"
                if callable(persist):
                    await persist()
                terminal_state = "rejected"
                break
        minimum_observed_improvement = max(0.25, comparison_displacement * 0.01)
        if (
            command_kind != "probe"
            and observed_displacement
            > comparison_displacement - minimum_observed_improvement
        ):
            entry["reason"] = "visual_error_not_reduced"
            if callable(persist):
                await persist()
            terminal_state = "rejected"
            break
        if initial_fine_probe:
            # The response belongs to this velocity; never promote it to the default-speed model.
            entry["reason"] = "visual_control_resolution_unverified"
            terminal_state = "rejected"
            if callable(persist):
                await persist()
            break
        if velocity_probe or response_directions.get(axis) != direction:
            response_samples[axis] = 0
            stationary_duration = stationary_durations.get(direction_key) if probe_speed == pulse_speed else None
            for key in [key for key in directional_responses if key[0] == axis]:
                directional_responses.pop(key, None)
                directional_samples.pop(key, None)
                stationary_durations.pop(key, None)
            if stationary_duration is not None:
                stationary_durations[direction_key] = stationary_duration
        directional_responses[direction_key] = (pulse_seconds, updated - error)
        directional_samples[direction_key] = directional_samples.get(direction_key, 0) + 1
        responses[axis] = (updated - error) / effective_amount
        response_directions[axis] = direction
        response_speeds[axis] = pulse_speed
        response_samples[axis] = response_samples.get(axis, 0) + 1
        entry.update(
            response_qualified=True,
            response_vector=responses[axis].tolist(),
            response_direction=direction,
            response_velocity=pulse_speed,
            after_frame_evidence=dict(moved["frame"].get("capture_evidence", {})),
        )
        if callable(persist):
            await persist()
        if observed_displacement <= maximum_error_pixels:
            terminal_state = "complete"
            break
        if requalification is not None:
            entry["reason"] = "return_requalification_not_arrived"
            terminal_state = "rejected"
            break
    else:
        if remaining_corrections:
            terminal_state = "budget_exhausted"
    scanner.checkpoint["return_correction_state"] = terminal_state
    take_replay = getattr(scanner, "take_return_replay", None)
    replay = take_replay() if take_replay else None
    if terminal_state in {"rejected", "budget_exhausted"} and replay is not None:
        try:
            replay.value["return_correction_failure"] = trace[-1].get("reason", terminal_state) if trace else terminal_state
            await scanner._preserve_replay(replay, correction_failed=True)
            if replay.value.get("return_failure_replay_id"):
                scanner.checkpoint["return_failure_replay"] = replay.value["return_failure_replay_id"]
            elif not scanner.checkpoint.get("return_failure_replay"):
                scanner.checkpoint["return_failure_replay_unavailable"] = True
        except Exception:
            scanner.checkpoint["return_failure_replay_unavailable"] = True
    if callable(persist):
        await persist()
    return result
