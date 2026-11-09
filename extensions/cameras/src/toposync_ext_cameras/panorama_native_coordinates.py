"""Qualified native coordinates observed alongside a localized panorama image."""

from copy import deepcopy
import math

import numpy as np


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
