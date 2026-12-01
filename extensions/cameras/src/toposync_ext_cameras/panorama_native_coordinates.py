"""Qualified native coordinates observed alongside a localized panorama image."""

from copy import deepcopy
import math

import numpy as np

from .processing.mapping import _convex_hull, _point_in_convex_polygon
from .processing.panorama_mapping import _rotation_basis, ray_to_panorama_pixel


def qualified_native_observation(*, before: dict, after: dict, previous_frame: dict,
                                 frame: dict, located: dict, physical_state: str, now: float) -> dict | None:
    def finite(value):
        return type(value) in (int, float) and math.isfinite(value)

    space = before.get("pan_tilt_space")
    received = frame.get("received_monotonic")
    if (physical_state != "stopped" or not isinstance(space, str) or not space
            or not finite(received) or not finite(now) or not 0 <= now - received <= 1
            or not isinstance(frame.get("capture_evidence"), dict) or not frame["capture_evidence"]
            or located.get("capture_evidence") != frame["capture_evidence"]):
        return None
    for pose in (before, after):
        provenance = (pose.get("position_provenance") or {}).get("pan_tilt") or {}
        if (pose.get("move_status") != "IDLE" or pose.get("error")
                or pose.get("pan_tilt_space") != space
                or any(not finite(pose.get(axis)) for axis in ("pan", "tilt"))
                or provenance.get("source") != "ONVIF.GetStatus" or provenance.get("space") != space
                or not finite(pose.get("observed_monotonic"))
                or not finite(provenance.get("started_monotonic"))
                or provenance.get("observed_monotonic") != pose["observed_monotonic"]
                or not 0 <= pose["observed_monotonic"] - provenance["started_monotonic"] <= 1
                or not pose["observed_monotonic"] <= now):
            return None
    if not (0 <= received - before["observed_monotonic"] <= 1
            and received <= after["position_provenance"]["pan_tilt"]["started_monotonic"]):
        return None
    if (any(before.get(key) != after.get(key) for key in ("pan", "tilt", "zoom", "zoom_space"))
            or before.get("zoom") is not None and (not finite(before["zoom"])
                or not isinstance(before.get("zoom_space"), str) or not before["zoom_space"])):
        return None
    if (not isinstance(frame.get("capture_instance"), str) or not frame["capture_instance"]
            or frame["capture_instance"] != previous_frame.get("capture_instance")
            or type(frame.get("generation")) is not int or frame["generation"] < 0
            or frame["generation"] != previous_frame.get("generation")
            or type(frame.get("sequence")) is not int or type(previous_frame.get("sequence")) is not int
            or not 0 <= previous_frame["sequence"] < frame["sequence"]):
        return None
    try:
        rotation = np.asarray(located.get("rotation_matrix"), dtype=float)
        if (rotation.shape != (3, 3) or not np.isfinite(rotation).all()
                or not np.allclose(rotation @ rotation.T, np.eye(3), atol=1e-6, rtol=0)
                or not math.isclose(float(np.linalg.det(rotation)), 1, abs_tol=1e-6)):
            return None
    except (TypeError, ValueError):
        return None
    return {"qualified": True, "pan": before["pan"], "tilt": before["tilt"],
            "pan_tilt_space": space, "zoom": before.get("zoom"), "zoom_space": before.get("zoom_space"),
            "rotation_matrix": rotation.tolist(), "capture_evidence": deepcopy(frame["capture_evidence"]),
            "frame_identity": {key: frame[key] for key in ("capture_instance", "generation", "sequence")},
            "before": deepcopy(before["position_provenance"]["pan_tilt"]),
            "after": deepcopy(after["position_provenance"]["pan_tilt"]),
            "frame_received_monotonic": received, "qualified_monotonic": now}


def fit_native_projection(observations: list[dict]) -> dict | None:
    """Fit a local hint, checked by withholding each independent observation."""
    from .panorama_navigation import MAXIMUM_LIVE_CENTER_ERROR_PIXELS
    from .processing.panorama_localization import ANALYSIS_WIDTH

    if len(observations) < 6:
        return None
    first = observations[0]
    optical_keys = ("pan_tilt_space", "zoom", "zoom_space", "lens")
    lens = first.get("lens") or {}
    try:
        if not first.get("pan_tilt_space") or any(
            type(lens.get(key)) not in (int, float) or not math.isfinite(lens[key]) or lens[key] <= 0
            for key in ("width", "fx", "fy")
        ):
            return None
        focal = max(lens["fx"], lens["fy"]) * min(lens["width"], ANALYSIS_WIDTH) / lens["width"]
        unique = {}
        measured = []
        for observation in observations:
            if (observation.get("qualified") is not True
                    or any(observation.get(key) != first.get(key) for key in optical_keys)
                    or any(type(observation.get(axis)) not in (int, float)
                           or not math.isfinite(observation[axis]) for axis in ("pan", "tilt"))):
                return None
            rotation = np.asarray(observation["rotation_matrix"], dtype=float)
            if (rotation.shape != (3, 3) or not np.isfinite(rotation).all()
                    or not np.allclose(rotation @ rotation.T, np.eye(3), atol=1e-6, rtol=0)
                    or not math.isclose(float(np.linalg.det(rotation)), 1, abs_tol=1e-6)):
                return None
            ray = _rotation_basis(rotation)[:, 2]
            coordinate = (observation["pan"], observation["tilt"])
            measured.append((coordinate, ray))
            previous = unique.get(coordinate)
            if previous is not None:
                error = math.acos(float(np.clip(previous @ ray, -1, 1)))
                if math.tan(error) * focal > MAXIMUM_LIVE_CENTER_ERROR_PIXELS or error >= math.pi / 2:
                    return None
            else:
                unique[coordinate] = ray
        independent = {}
        separation = math.cos(math.atan(MAXIMUM_LIVE_CENTER_ERROR_PIXELS / focal))
        for coordinate, ray in unique.items():
            if all(float(previous @ ray) < separation for previous in independent.values()):
                independent[coordinate] = ray
        if len(independent) < 6:
            return None
        coordinates, rays = np.asarray(list(independent)), np.asarray(list(independent.values()))
        for axis in coordinates.T:
            values = np.unique(axis)
            # A large unsampled interval can be a native-axis wrap, not a continuous region.
            if len(values) < 3 or np.max(np.diff(values)) > np.ptp(values) / 2 + 1e-12:
                return None
        # shortcut: this affine hint covers at most 60 degrees; wider support needs a separately qualified model.
        if np.min(rays @ rays.T) < math.cos(math.radians(60)):
            return None
        origin, scale = coordinates.mean(axis=0), coordinates.std(axis=0)
        normalized = (coordinates - origin) / scale
        design = np.column_stack((normalized, np.ones(len(normalized))))
        if np.linalg.cond(design) > 100:
            return None
        coefficients = np.linalg.lstsq(design, rays, rcond=None)[0]
        if np.linalg.svd(coefficients[:2], compute_uv=False)[-1] < math.sin(math.atan(MAXIMUM_LIVE_CENTER_ERROR_PIXELS / focal)):
            return None
        # Redundant observations do not add support, but contradictions must still reject the fit.
        checks = [(np.append((np.asarray(coordinate) - origin) / scale, 1) @ coefficients, ray)
                  for coordinate, ray in measured]
        for index in range(len(design)):
            retained = np.arange(len(design)) != index
            if np.linalg.matrix_rank(design[retained]) != 3:
                return None
            withheld = np.linalg.lstsq(design[retained], rays[retained], rcond=None)[0]
            checks.append((design[index] @ withheld, rays[index]))
        errors = []
        for predicted, observed in checks:
            length = np.linalg.norm(predicted)
            if not np.isfinite(length) or length < .5:
                return None
            angle = math.acos(float(np.clip(predicted @ observed / length, -1, 1)))
            if angle >= math.pi / 2:
                return None
            errors.append(math.tan(angle) * focal)
        if max(errors) > MAXIMUM_LIVE_CENTER_ERROR_PIXELS:
            return None
        return {**{key: deepcopy(first.get(key)) for key in optical_keys},
                "origin": origin, "scale": scale, "hull": _convex_hull(normalized.tolist()),
                "coefficients": coefficients,
                "sample_count": len(independent), "maximum_validation_error_pixels": max(errors)}
    except (KeyError, TypeError, ValueError, np.linalg.LinAlgError):
        return None


def project_native_position(model: dict, position: dict) -> dict | None:
    if (any(position.get(key) != model.get(key) for key in ("pan_tilt_space", "zoom", "zoom_space"))
            or any(type(position.get(axis)) not in (int, float) or not math.isfinite(position[axis])
                   for axis in ("pan", "tilt"))):
        return None
    coordinate = (np.asarray([position["pan"], position["tilt"]]) - model["origin"]) / model["scale"]
    if not _point_in_convex_polygon(tuple(coordinate), model["hull"]):
        return None
    ray = np.append(coordinate, 1) @ model["coefficients"]
    length = np.linalg.norm(ray)
    if not np.isfinite(length) or length < .5:
        return None
    ray /= length
    u, v = ray_to_panorama_pixel(ray.tolist())
    return {"u": u, "v": v, "ray": ray.tolist(), "evidence": {
        "kind": "native_projection", "sample_count": model["sample_count"],
        "maximum_validation_error_pixels": model["maximum_validation_error_pixels"]}}
