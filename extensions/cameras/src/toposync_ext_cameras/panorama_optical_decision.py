"""Resolve one authenticated observation. The motor never consumes a client-supplied direction."""

from __future__ import annotations

import time
from dataclasses import dataclass

from .panorama_capture import PanoramaCaptureError
from .panorama_navigation import MAXIMUM_LIVE_CENTER_ERROR_PIXELS, localized_axis_measurement
from .panorama_optical_bindings import alignment_from, direct_duration, guard_pixel, qualification, qualified_marks
from .panorama_optical_geometry import optical_aim, optical_point, optical_view, require_alignment_match, require_optical_ray
from .panorama_route_coverage import coverage_decision
from .processing.panorama_mapping import _rotation_basis, panorama_pixel_to_ray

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
    direct_area_ids: tuple[str, ...] = ()

    def validate(self, observation):
        current = observation.target
        if (same_subject(current) != self.subject or observation.motion_epoch != self.motion_epoch
                or current["sequence"] < self.first_sequence):
            raise PanoramaCaptureError("optical_subject_changed")
        if time.time() >= self.destination["expires_at"]:
            raise PanoramaCaptureError("optical_plan_expired")


def validate_observation_binding(record, observation):
    policy = record.get("policy")
    if (not policy or observation.reference != record["reference"]
            or any(getattr(observation, key) != policy[key] for key in ("pipeline_id", "policy_digest", "model_id"))
            or observation.area_revisions != policy["area_revisions"]
            or observation.target["area_id"] not in policy["area_revisions"]):
        raise PanoramaCaptureError("optical_area_unconfirmed")


def validate_observation_freshness(observation):
    now = time.time()
    if (not 0 <= now - observation.target["published_at"] < MAXIMUM_OBSERVATION_AGE
            or now >= observation.expires_at):
        raise PanoramaCaptureError("route_observation_expired")


def validate_observation(record, observation):
    validate_observation_binding(record, observation)
    validate_observation_freshness(observation)


def observed_rays(observation):
    return (observation.center, *observation.corners)


def validate_direct_area(record, observation, areas):
    if (not record.get("guard_point") or not record["policy"].get("event_focus")
            or not set(areas).issubset(observation.area_revisions)
            or observation.target["area_id"] not in areas
            or not set(areas).intersection(observation.subject_areas)):
        raise PanoramaCaptureError("optical_area_unconfirmed")


def predict(record, localizer, observation, *, pose=None, alignment=None, direct_area_ids=()):
    """Recompute the choice with the stopped pair at dispatch. Never extrapolate a proof."""
    validate_observation(record, observation)
    return project_observation(record, localizer, observation, pose=pose, alignment=alignment,
                               direct_area_ids=direct_area_ids)


def project_observation(record, localizer, observation, *, pose=None, alignment=None, direct_area_ids=()):
    """Project an already validated observation against the actual stopped view."""
    if direct_area_ids:
        validate_direct_area(record, observation, direct_area_ids)
    x, y = require_optical_ray(localizer, observation.center)
    result = dict(panorama_point=dict(x=x, y=y), decision="observe", outbound_seconds=0.,
                  reason="attention_physical_qualification_required")
    guard = record.get("guard")
    if not guard:
        return result, None
    lens = localizer.lens
    origin = observation.located if pose is None else pose
    # A direct click starts at the observed pose. A sampled route depends
    # on the calibrated departure from which its response was measured.
    axis = guard["ray"]
    if direct_area_ids:
        try:
            axis = _rotation_basis(observation.located["rotation_matrix"])[:, 2]
        except (KeyError, ValueError):
            raise PanoramaCaptureError("visual_origin_changed") from None
    for location in (observation.located, origin):
        measurement = localized_axis_measurement(axis, lens, location)
        if (location.get("lens") != lens or not measurement
                or measurement["center_error_pixels"] > MAXIMUM_LIVE_CENTER_ERROR_PIXELS):
            reason = "visual_origin_changed" if direct_area_ids else "optical_guard_changed"
            return {**result, "reason": reason}, None
    reference = alignment_from(guard["alignment"])
    if alignment is None:
        alignment = reference
    elif not direct_area_ids:
        require_alignment_match(lens, reference, alignment)
    elif alignment.zoom_size != reference.zoom_size:
        raise PanoramaCaptureError("zoom_source_changed")
    if direct_area_ids:
        # Only the original live ray is a destination. Previous visits supply
        # a timing estimate, never a substitute target or a motor response.
        aim = optical_point(localizer=localizer, center_ray=observation.center, origin=origin, alignment=alignment)
        offset = localized_axis_measurement(aim["ray"], lens, origin)
        if offset and offset["center_error_pixels"] <= MAXIMUM_LIVE_CENTER_ERROR_PIXELS:
            return {**result, "decision": "guard", "reason": "route_home_already_covers"}, None
        duration = direct_duration(record)
        if duration is None:
            return result, None
        return {**result, "decision": "move", "reason": "optical_direct_point",
                "outbound_seconds": duration}, (aim, None)
    subject = observation.target["subject_category"]
    rays = observed_rays(observation)
    home = optical_view(localizer=localizer, subject=subject, rays=rays, pose=origin, alignment=alignment)
    result["guard_coverage"] = home["fraction"]
    if home["safe_margin_pixels"] >= 0:
        return {**result, "decision": "guard", "target_coverage": home["fraction"],
                "reason": "route_home_already_covers"}, None
    pixel = guard_pixel(lens, guard["rotation_matrix"], observation.center)
    proof = qualification(record, pixel)
    args = dict(localizer=localizer, subject=subject, rays=rays, origin=origin, alignment=alignment)
    aim = _aim(proof, **args)
    if proof is None and aim["decision"] == "move" and qualification(record):
        fixed = _fixed_destination(record, home, **args)
        if fixed is not None:
            aim, proof = fixed
    result["target_coverage"] = aim["coverage"]["arrival"]["fraction"]
    if aim["decision"] != "move":
        return {**result, "reason": aim["reason"]}, None
    if not proof or not aim["transfer_verified"]:
        return {**result, "reason": "optical_point_unqualified"}, None
    return {**result, "decision": "move", "reason": "optical_point_ready",
            "outbound_seconds": proof.duration}, (aim, proof)


def _aim(proof, *, localizer, subject, rays, origin, alignment, marker=None):
    return optical_aim(localizer=localizer, subject=subject, rays=rays, origin=origin, alignment=alignment,
                      fixed_marker=marker,
                      arrival_error_pixels=proof.arrival_error if proof else 0.,
                      visit_alignment=proof.destination_alignment if proof else None,
                      arrival_repeats=tuple(alignment_from(sample["arrival_alignment"])
                                            for sample in proof.samples[:-1]) if proof else ())


def _fixed_destination(record, home, *, localizer, subject, rays, origin, alignment):
    """Reuse a proven shot, never interpolate an unmeasured motor command."""
    choices = []
    for samples in qualified_marks(record):
        if not all(s["response"].get("preset_digest") for s in samples):
            continue
        proof = qualification(record, samples[-1]["pixel"])
        if not proof or proof.samples != samples:
            continue
        marker = panorama_pixel_to_ray(*samples[-1]["point"])
        try:
            aim = _aim(proof, localizer=localizer, subject=subject, rays=rays, origin=origin,
                       alignment=alignment, marker=marker)
            if aim["decision"] != "move" or not aim["transfer_verified"]:
                continue
            # Reject a preset if even one actual arrival would crop the subject
            # or lose the expected gain. Rank by the worst measured centering.
            offsets = []
            for sample in samples:
                response = sample["response"]
                pose = dict(aim, rotation_matrix=response["target_rotation"], ray=response["target_ray"])
                view = optical_view(localizer=localizer, subject=subject, rays=rays, pose=pose,
                                    alignment=alignment_from(sample["arrival_alignment"]), origin=origin)
                if coverage_decision(home, view, subject):
                    break
                offsets.append(view["center_error_pixels"] + view["error_pixels"])
            else:
                if max(offsets) < home["center_error_pixels"]:
                    choices.append((max(offsets), aim, proof))
        except PanoramaCaptureError:
            continue
    if choices:
        _, aim, proof = min(choices, key=lambda item: item[0])
        return aim, proof
    return None
