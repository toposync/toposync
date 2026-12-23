"""Validate the individual detection used by mapped area and crossing decisions."""

from __future__ import annotations

import math
from dataclasses import dataclass

from toposync.runtime.pipelines.packet_contract import resolve_source_id
from toposync.runtime.pipelines.runtime import Packet


@dataclass(frozen=True, slots=True)
class MappedDetection:
    x: float
    z: float
    radius: float


def _record(value):
    return value if isinstance(value, dict) else {}


def _finite(value):
    return type(value) in (int, float) and math.isfinite(value)


def mapped_detection(packet: Packet, composition_id: str) -> MappedDetection | None:
    payload = packet.payload
    subject = _record(payload.get("subject"))
    mapping = _record(payload.get("mapping"))
    media = _record(payload.get("media"))
    tracks = _record(payload.get("vision")).get("tracks")
    if not isinstance(tracks, list) or len(tracks) != 1:
        return None
    track = _record(tracks[0])
    metadata = _record(track.get("metadata"))
    projection = _record(metadata.get("world_projection"))
    world = _record(track.get("world_anchor"))
    radius = projection.get("support_radius_m")
    revision = mapping.get("panorama_revision") or mapping.get("map_revision")
    if (
        track.get("label") != subject.get("category")
        or not payload.get("tracklet_id")
        or track.get("tracklet_id") != payload.get("tracklet_id")
        or metadata.get("observation_state") != "detection_associated"
        or type(payload.get("track_observation_index")) is not int
        or mapping.get("status") != "mapped"
        or mapping.get("composition_id") != composition_id
        or not revision
        or not mapping.get("calibrated_view_id")
        or mapping.get("move_status") == "moving"
        or packet.metadata.get("ptz_geometry_safe") is False
        or projection.get("status") != "estimated"
        or projection.get("extrapolated") is not False
        or not _finite(radius)
        or radius < 0
        or not all(_finite(world.get(axis)) for axis in ("x", "z"))
        or not _finite(media.get("ts"))
        or not resolve_source_id(packet)
    ):
        return None
    # A retained anchor from a different capture cannot qualify this detection.
    recorded = _record(subject.get("source_anchor")).get("capture_evidence")
    if recorded is not None and recorded != payload.get("capture_evidence"):
        return None
    for anchor in (subject.get("world_anchor"), payload.get("world_anchor")):
        if anchor is not None and any(_record(anchor).get(axis) != world[axis] for axis in ("x", "z")):
            return None
    if packet.metadata.get("ptz_view_requires_qualification") or "pan_tilt_zoom_state" in payload:
        pose = _record(payload.get("pan_tilt_zoom_state"))
        evidence = mapping.get("pose_evidence")
        if evidence not in {"numeric_pose", "visual_signature", "visual_frame_rotation"}:
            return None
        if (
            pose.get("move_status") == "moving"
            or (evidence == "numeric_pose" and pose.get("geometry_safe") is not True)
        ):
            return None
    source = _record(payload.get("source"))
    if (
        source.get("device_id") != payload.get("camera_id")
        or track.get("camera_id") != payload.get("camera_id")
        or (
            track.get("source_stream_id")
            and track["source_stream_id"] != payload.get("source_stream_id")
        )
    ):
        return None
    return MappedDetection(world["x"], world["z"], radius)
