"""Conservative, anonymous reconnection of stationary segments in one view."""

import math
from statistics import median

from .pipelines.operators import _bbox_iou01


def observed_box(packet):
    box = packet.payload["subject"].get("bbox01")
    if (isinstance(box, (tuple, list)) and len(box) == 4
            and all(type(value) in (int, float) and math.isfinite(value) for value in box)
            and box[0] < box[2] and box[1] < box[3]):
        return tuple(box)
    return None


def _view(packet):
    payload = packet.payload
    pose = payload.get("pan_tilt_zoom_state") or {}
    mapping = payload.get("mapping") or {}
    if (packet.metadata.get("ptz_geometry_safe") is False or mapping.get("move_status") == "moving"
            or pose.get("move_status") == "moving" or pose.get("geometry_safe") is False):
        return None
    region = (payload.get("region_observation") or {}).get("geometry_key")
    revision = mapping.get("map_revision") or mapping.get("panorama_revision")
    if mapping.get("status") == "mapped" and revision and mapping.get("calibrated_view_id"):
        return (mapping.get("composition_id"), mapping["calibrated_view_id"], revision,
                mapping.get("motion_epoch"), region)
    if region:
        return ("region", region, pose.get("motion_epoch"))
    if pose or mapping or packet.metadata.get("ptz_view_requires_qualification"):
        return None
    # Unmapped pixels can only be compared within the same uninterrupted decoder.
    capture = payload["capture_evidence"]
    return ("capture", capture["capture_instance"], capture["generation"])


def uncertain_return(states, key, packet):
    """Do not silence a new occupant at another clearly distinct position."""
    box = observed_box(packet)
    for other, state in states.items():
        if other[:2] != key[:2] or other == key or not state.interrupted:
            continue
        previous = state.last_packet
        if not previous or previous.payload["subject"].get("category") != packet.payload["subject"].get("category"):
            continue
        before = observed_box(previous)
        if not box or not before or _bbox_iou01(box, before) > 0:
            return True
    return False


def previous_segment(states, key, packet, timestamp, seen):
    box = observed_box(packet)
    view = _view(packet)
    tracks = packet.metadata.get("category_frame_tracks", packet.payload.get("frame_tracks"))
    current = packet.payload.get("tracklet_id")
    if (not box or not view or not current or not isinstance(tracks, list) or current not in tracks
            or (len(tracks) > 1 and packet.metadata.get("isolated_track") is not True)):
        return None
    matches = []
    for other, visit in states.items():
        if (other[:2] != key[:2] or not visit.detached or not visit.opened
                or len(visit.boxes) < 2 or not visit.last_packet
                or timestamp <= visit.last_timestamp
                or max(timestamp - visit.last_timestamp, seen - visit.last_seen) > visit.visit_continuity_seconds):
            continue
        previous = visit.last_packet
        if (previous.payload["subject"].get("category") != packet.payload["subject"].get("category")
                or _view(previous) != view):
            continue
        anchor = tuple(median(axis) for axis in zip(*visit.boxes))
        if _bbox_iou01(anchor, box) >= .70 and all(_bbox_iou01(anchor, item) >= .70 for item in visit.boxes):
            matches.append(other)
    return matches[0] if len(matches) == 1 else None
