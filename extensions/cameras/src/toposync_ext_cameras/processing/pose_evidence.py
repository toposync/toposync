"""Shared image-pose evidence for spatial estimates."""

import math

import numpy as np

from toposync.runtime.pipelines.image_geometry import inspection_geometry, source_pixels


def superseded_capture(evidence, instance, generation, published_at) -> bool:
    """Generations are ordered only within one decoder, independent of clock steps."""
    if evidence["capture_instance"] == instance:
        return evidence["generation"] < generation
    return evidence["published_at"] <= published_at


def pose_frame_error(packet, timestamp: float) -> str | None:
    """Tracking emits a child packet while keeping the source frame's pose."""
    vision = packet.payload.get("vision") or {}
    pose_time = vision.get("pose_media_ts")
    if (
        type(pose_time) not in (int, float)
        or not math.isfinite(pose_time)
        or abs(pose_time - timestamp) > 0.001
    ):
        return "current_pose_timestamp_required"
    frame = vision.get("pose_frame_packet_id")
    if not frame or frame not in (packet.packet_id, packet.parent_packet_id):
        return "current_pose_frame_required"
    return None


def foot_mask_conflicts(pose: dict) -> set[str]:
    """Foot landmarks contradicted by another person’s mask in this image."""
    metadata = pose.get("metadata")
    names = metadata.get("foot_mask_conflicts") if isinstance(metadata, dict) else None
    if pose.get("skeleton_id") != "mediapipe_pose_33" or not isinstance(names, list):
        return set()
    return {
        name for name in ("left_heel", "right_heel", "left_foot_index", "right_foot_index")
        if name in names
    }


def has_pixel_contrast(artifact, first, last) -> bool | None:
    """Inspect the two positions and the pixels between them in this pose's image."""
    from .visual_region import observed_pixels

    frame = artifact.data
    if not isinstance(frame, np.ndarray) or frame.dtype != np.uint8 or frame.ndim not in (2, 3):
        return None
    if frame.ndim == 3 and frame.shape[2] not in (1, 3, 4):
        return None
    height, width = frame.shape[:2]
    geometry = artifact.metadata["image_geometry"]
    plane = inspection_geometry(geometry, width, height, geometry["capture_evidence"])
    if plane is None:
        return None
    source_size = np.asarray(plane["source_size"]) - 1
    try:
        pixels = source_pixels(
            np.array([first, last]) * source_size, np.linalg.inv(plane["to_source"])
        )
        # Require a full five-pixel neighbourhood, including at the image boundaries.
        if (pixels < 1.5).any() or (pixels >= [width - 2.5, height - 2.5]).any():
            return None
        pixels = np.rint(pixels).astype(int)
        x0, y0 = pixels.min(axis=0) - 2
        x1, y1 = pixels.max(axis=0) + 3
        # Bound the pixel and transform work per subject; larger regions stay undecided.
        if (x1 - x0) * (y1 - y0) > 16384:
            return None
        patch = frame[y0:y1, x0:x1]
        # An intermediate warp can introduce padding inside the final image.
        if plane["valid_domains"]:
            y, x = np.mgrid[y0:y1, x0:x1]
            samples = np.column_stack((x.ravel(), y.ravel()))
        else:
            samples = [(x0, y0), (x0, y1 - 1), (x1 - 1, y0), (x1 - 1, y1 - 1)]
        if not observed_pixels(samples, plane).all():
            return None
        return bool(np.any(patch != patch[0, 0]))
    except (ValueError, np.linalg.LinAlgError):
        return None
