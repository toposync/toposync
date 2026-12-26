"""Resolve one authenticated observation. The motor never consumes a client-supplied direction."""

from __future__ import annotations

import time
from dataclasses import dataclass

from .panorama_capture import PanoramaCaptureError
from .panorama_navigation import MAXIMUM_LIVE_CENTER_ERROR_PIXELS, localized_axis_measurement
from .panorama_optical_bindings import alignment_from, guard_pixel, qualification
from .panorama_optical_geometry import optical_aim, optical_view, require_alignment_match, require_optical_ray

PHOTO_SECONDS = 10.
MAXIMUM_OBSERVATION_AGE = 1.25


def same_subject(target):
    return tuple(target[k] for k in ("area_id", "occupancy_id", "subject_id", "subject_category",
                                     "capture_instance", "generation", "event_type"))


@dataclass(frozen=True)
class PointPlan:
    destination: dict
    subject: tuple
    motion_epoch: int
    first_sequence: int
    prepare_pulse: bool = False

    def validate(self, observation):
        current = observation.target
        if (same_subject(current) != self.subject or observation.motion_epoch != self.motion_epoch
                or current["sequence"] < self.first_sequence):
            raise PanoramaCaptureError("optical_subject_changed")
        if time.time() >= self.destination["expires_at"]:
            raise PanoramaCaptureError("optical_plan_expired")


def validate_observation(record, observation):
    policy = record.get("policy")
    if (not policy or observation.reference != record["reference"]
            or any(getattr(observation, key) != policy[key] for key in ("pipeline_id", "policy_digest", "model_id"))
            or observation.area_revisions != policy["area_revisions"]
            or observation.target["area_id"] not in policy["area_revisions"]):
        raise PanoramaCaptureError("optical_area_unconfirmed")
    now = time.time()
    if (not 0 <= now - observation.target["published_at"] < MAXIMUM_OBSERVATION_AGE
            or now >= observation.expires_at):
        raise PanoramaCaptureError("route_observation_expired")


def observed_rays(observation):
    return (observation.center, *observation.corners)


def predict(record, localizer, observation, *, pose=None, alignment=None):
    """Recompute the choice with the stopped pair at dispatch. Never extrapolate a proof."""
    validate_observation(record, observation)
    x, y = require_optical_ray(localizer, observation.center)
    result = dict(panorama_point=dict(x=x, y=y), decision="observe", outbound_seconds=0.,
                  reason="attention_physical_qualification_required")
    guard = record.get("guard")
    if not guard:
        return result, None
    lens = localizer.lens
    origin = observation.located if pose is None else pose
    for location in (observation.located, origin):
        measurement = localized_axis_measurement(guard["ray"], lens, location)
        if (location.get("lens") != lens or not measurement
                or measurement["center_error_pixels"] > MAXIMUM_LIVE_CENTER_ERROR_PIXELS):
            return {**result, "reason": "optical_guard_changed"}, None
    reference = alignment_from(guard["alignment"])
    if alignment is not None:
        require_alignment_match(lens, reference, alignment)
    else:
        alignment = reference
    subject = observation.target["subject_category"]
    rays = observed_rays(observation)
    home = optical_view(localizer=localizer, subject=subject, rays=rays, pose=origin, alignment=alignment)
    result["guard_coverage"] = home["fraction"]
    if home["safe_margin_pixels"] >= 0:
        return {**result, "decision": "guard", "target_coverage": home["fraction"],
                "reason": "route_home_already_covers"}, None
    pixel = guard_pixel(lens, guard["rotation_matrix"], observation.center)
    proof = qualification(record, pixel)
    aim = optical_aim(localizer=localizer, subject=subject, rays=rays, origin=origin, alignment=alignment,
                      arrival_error_pixels=proof.arrival_error if proof else 0.,
                      visit_alignment=proof.destination_alignment if proof else None,
                      arrival_repeats=tuple(alignment_from(sample["arrival_alignment"])
                                            for sample in proof.samples[:-1]) if proof else ())
    result["target_coverage"] = aim["coverage"]["arrival"]["fraction"]
    if aim["decision"] != "move":
        return {**result, "reason": aim["reason"]}, None
    if not proof or not aim["transfer_verified"]:
        return {**result, "reason": "optical_point_unqualified"}, None
    return {**result, "decision": "move", "reason": "optical_point_ready",
            "outbound_seconds": proof.duration}, (aim, proof)
