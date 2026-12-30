"""Evaluate public image pixels without changing the packet supplied to inference."""

from __future__ import annotations

import math
from dataclasses import dataclass
from heapq import nsmallest
from typing import TYPE_CHECKING, Any

import numpy as np
from toposync_ext_cameras.processing.motion import verified_motion_geometry

from toposync.runtime.pipelines.image_geometry import geometry_matrix
from toposync.runtime.pipelines.images import normalize_artifact_name, resolve_image_artifact_for_data
from toposync.runtime.pipelines.runtime import Packet

from ..pipelines.schemas import VisionCropObjectsConfig
from .artifact_helpers import (
    project_stream_bbox_to_crop,
    project_stream_bbox_to_warp,
    read_frame_crop_bbox01,
    read_frame_warp,
)
from .contracts import clamp01, normalize_bbox01
from .tasks.crop_objects import plan_object_crop

if TYPE_CHECKING:
    from ..pipelines.schemas import BestFrameConfig


Box = tuple[float, float, float, float]
_FULL = (0.0, 0.0, 1.0, 1.0)


@dataclass(frozen=True, slots=True)
class QualityResult:
    quality: float | None
    components: dict[str, float]
    region: str
    reason: str
    gray: np.ndarray | None
    priority: int = 0


def image_provenance_problem(packet: Packet, name: str) -> str | None:
    """Reject contradictory pixel provenance before even a no-score fallback can run."""
    artifact = packet.artifacts.get(name)
    if artifact is None or artifact.private or artifact.data is None:
        return None
    metadata = artifact.metadata
    geometry = metadata.get("image_geometry")
    if geometry is not None and not isinstance(geometry, dict):
        return "invalid_geometry"

    # Legacy packets may lack geometry altogether. An explicit capture binding,
    # however, must match the packet whose clock would authorize these pixels.
    capture = packet.payload.get("capture_evidence")
    for descriptor in (metadata, geometry or {}):
        if "capture_evidence" in descriptor and descriptor["capture_evidence"] != capture:
            return "image_capture_mismatch"

    pose = packet.payload.get("pan_tilt_zoom_state")
    epochs = (
        packet.metadata.get("ptz_motion_epoch"),
        pose.get("motion_epoch") if isinstance(pose, dict) else None,
        metadata.get("ptz_motion_epoch"),
        (geometry or {}).get("ptz_motion_epoch"),
    )
    known = [value for value in epochs if value is not None]
    if any(type(value) is not int or value < 0 or value != known[0] for value in known):
        return "ptz_epoch_mismatch"
    return None


def _valid_box(raw: Any) -> bool:
    return (
        isinstance(raw, (tuple, list))
        and len(raw) == 4
        and all(type(value) in (int, float) and 0 <= value <= 1 for value in raw)
        and raw[0] < raw[2]
        and raw[1] < raw[3]
    )


def _area(box: Box) -> float:
    return (box[2] - box[0]) * (box[3] - box[1])


def _preview(image: np.ndarray) -> np.ndarray:
    """Never retain a large array via a view, even for small grayscale inputs."""
    import cv2

    height, width = image.shape[:2]
    scale = min(320 / width, 180 / height)
    if scale < 1:
        size = (max(1, round(width * scale)), max(1, round(height * scale)))
        image = cv2.resize(image, size, interpolation=cv2.INTER_AREA)
    if image.ndim == 2:
        return image.copy()
    return cv2.cvtColor(image, cv2.COLOR_BGR2GRAY)


def _window(box: Box, width: int, height: int) -> tuple[Box, bool]:
    """Expand a very small region around its center, sliding it inside the frame."""

    def interval(start, end, length):
        first = math.floor(start * length)
        last = math.ceil(end * length)
        if last - first < 16:
            first = max(0, min(length - 16, (first + last) // 2 - 8))
            last = min(length, first + 16)
        return first / length, last / length

    left, right = interval(box[0], box[2], width)
    top, bottom = interval(box[1], box[3], height)
    small = (box[2] - box[0]) * width < 16 or (box[3] - box[1]) * height < 16
    return (left, top, right, bottom), small


def _slices(box: Box, image: np.ndarray) -> tuple[slice, slice]:
    height, width = image.shape[:2]
    left = min(width - 1, round(box[0] * width))
    top = min(height - 1, round(box[1] * height))
    return (
        slice(top, max(top + 1, round(box[3] * height))),
        slice(left, max(left + 1, round(box[2] * width))),
    )


def _measure(
    image: np.ndarray,
    box: Box,
    weights: dict[str, float],
    components: dict[str, float],
    region: str,
    reason: str = "ok",
    gray: np.ndarray | None = None,
    previous_gray: np.ndarray | None = None,
    priority: int = 0,
) -> QualityResult:
    import cv2

    window, small = _window(box, image.shape[1], image.shape[0])
    pixels = (
        gray if window == _FULL and gray is not None else _preview(image[_slices(window, image)])
    )
    variance = float(cv2.Laplacian(pixels, cv2.CV_64F).var())
    components["sharpness"] = variance / (variance + 100.0)
    components["exposure"] = float(np.mean((pixels > 10) & (pixels < 245)))
    if gray is not None:
        stability = 0.5
        if previous_gray is not None and previous_gray.shape == gray.shape:
            bounds = _slices(window, gray)
            stability = 1.0 - float(cv2.absdiff(gray[bounds], previous_gray[bounds]).mean()) / 255
        components["stability"] = stability

    total = sum(weights.get(key, 0) for key in components)
    if not total:
        return QualityResult(None, components, region, "no_weighted_components", gray)
    score = sum(weights.get(key, 0) * value for key, value in components.items()) / total
    return QualityResult(
        score, components, region, "low_resolution" if small else reason, gray, priority
    )


def _motion_regions(packet: Packet, name: str, image: np.ndarray) -> tuple[list[Box], int, str]:
    motion = packet.payload.get("motion")
    if not isinstance(motion, dict):
        return [_FULL], 0, "no_motion"
    if not verified_motion_geometry(packet, name, image.shape[1], image.shape[0]):
        return [_FULL], 0, "unverified_motion"
    boxes = motion.get("bboxes01")
    if (
        not isinstance(boxes, (list, tuple))
        or len(boxes) > 512
        or not all(_valid_box(box) for box in boxes)
    ):
        return [_FULL], 0, "unverified_motion"
    priority = 1 if motion.get("hold_active") is True else 0
    if not boxes:
        return [_FULL], priority, "no_motion"
    ordered = nsmallest(8, (tuple(box) for box in boxes), key=lambda box: (-_area(box), box))
    return ordered, 2 if motion.get("active") is True else priority, "ok"


def _projection(packet: Packet, name: str, image: np.ndarray) -> tuple[Box | None, dict | None]:
    """Resolve the same crop and perspective mappings used by the object crop operator."""
    metadata = packet.artifacts[name].metadata
    geometry = metadata.get("image_geometry")
    height, width = image.shape[:2]
    if geometry is not None:
        matrix = geometry_matrix(geometry, width, height)
        if geometry.get("capture_evidence") != packet.payload.get("capture_evidence"):
            raise ValueError("Mismatched image capture")
        original_width, original_height = geometry["source_size"]
        if np.array_equal(matrix, np.eye(3)) and [width, height] == geometry["source_size"]:
            return None, None
        return None, {
            "homography": np.linalg.inv(matrix).tolist(),
            "source_frame_width": original_width,
            "source_frame_height": original_height,
            "dest_frame_width": width,
            "dest_frame_height": height,
        }

    crop = read_frame_crop_bbox01(packet, selected_artifact_name=name)
    warp = read_frame_warp(packet, selected_artifact_name=name, forward=True)
    for key, result in (("frame_crop", crop), ("frame_warp", warp)):
        transform = packet.payload.get(key)
        if (
            isinstance(transform, dict)
            and transform.get("output_artifact_name") == name
            and result is None
        ):
            raise ValueError("Invalid image transform")
    legacy_crop = packet.payload.get("frame_crop")
    if (
        isinstance(legacy_crop, dict)
        and legacy_crop.get("output_artifact_name") == name
        and "bbox01_total" not in metadata
        and not _valid_box(legacy_crop.get("bbox01"))
    ):
        raise ValueError("Invalid crop")
    if "bbox01_total" in metadata and not _valid_box(metadata["bbox01_total"]):
        raise ValueError("Invalid crop")
    if warp:
        if width != warp["dest_frame_width"] or height != warp["dest_frame_height"]:
            raise ValueError("Mismatched warp size")
        if (
            not np.isfinite(warp["homography"]).all()
            or abs(np.linalg.det(warp["homography"])) < 1e-12
        ):
            raise ValueError("Invalid warp")
    return crop, warp


def crop_eligibility_problem(
    packet: Packet, config: BestFrameConfig, requirements: tuple[object, ...]
) -> str | None:
    """Avoid advancing a passage record for an image its immediate crop would reject."""
    if config.policy != "improvement":
        return None
    name, image = resolve_image_artifact_for_data(
        packet, input_artifact_name=config.input_artifact_name
    )
    if not isinstance(image, np.ndarray) or image.ndim not in (2, 3):
        return None
    for requirement in requirements:
        if not isinstance(requirement, VisionCropObjectsConfig):
            continue
        if normalize_artifact_name(requirement.input_artifact_name) != name:
            continue
        try:
            plan = plan_object_crop(packet, name, image, requirement)
        except (TypeError, ValueError, ArithmeticError, np.linalg.LinAlgError):
            return "invalid_geometry"
        if plan is None:
            return "invalid_subject"
        if plan.bounds is None and not requirement.preserve_scene:
            return "crop_too_small"
    return None


def _object_regions(
    packet: Packet, name: str, image: np.ndarray, config: BestFrameConfig
) -> QualityResult:
    passage = config.strategy == "passage"
    region = "subject" if passage else "detection"
    if passage:
        subject = packet.payload.get("subject")
        context = packet.artifacts[name].metadata.get("subject_context")
        if context is not None and (
            not isinstance(context, dict)
            or not isinstance(subject, dict)
            or context.get("subject_id") != subject.get("id")
            or context.get("capture_evidence") != packet.payload.get("capture_evidence")
        ):
            return QualityResult(None, {}, region, "invalid_subject", None)
        objects = [subject]
    else:
        vision = packet.payload.get("vision")
        objects = vision.get("detections") if isinstance(vision, dict) else None
    if not isinstance(objects, list) or not objects:
        return QualityResult(None, {}, region, "no_detections", None)
    try:
        crop, warp = _projection(packet, name, image)
    except (ValueError, TypeError, OverflowError, np.linalg.LinAlgError):
        return QualityResult(None, {}, region, "invalid_geometry", None)

    best = None
    for candidate in objects[:512]:
        if not isinstance(candidate, dict) or not _valid_box(candidate.get("bbox01")):
            continue
        box = tuple(candidate["bbox01"])
        projected = project_stream_bbox_to_crop(box, crop) if crop else box
        if projected is not None and warp:
            projected = project_stream_bbox_to_warp(projected, warp)
        if projected is None or not all(math.isfinite(x) for x in projected):
            continue
        clipped = normalize_bbox01(projected)
        if _area(clipped) <= 0:
            continue
        components = {"size": math.sqrt(_area(box))}
        confidence = candidate.get("confidence" if passage else "score")
        if type(confidence) is int or (type(confidence) is float and math.isfinite(confidence)):
            components["confidence"] = float(max(0, min(1, confidence)))
        # An edge of a normalized input may have already been clipped upstream.
        if min(box) > 0 and max(box) < 1:
            components["visibility"] = clamp01(_area(clipped) / _area(projected))
        result = _measure(image, clipped, config.weights, components, region)
        if best is None or (
            result.quality is not None and (best.quality is None or result.quality > best.quality)
        ):
            best = result
    return best or QualityResult(
        None, {}, region, "invalid_subject" if passage else "no_detections", None
    )


def evaluate_frame(
    packet: Packet, config: BestFrameConfig, previous_gray: np.ndarray | None = None
) -> QualityResult:
    """Score a single candidate. The caller partitions history by capture and geometry."""
    name, image = resolve_image_artifact_for_data(
        packet, input_artifact_name=config.input_artifact_name
    )
    if image is None:
        return QualityResult(None, {}, "full", "image_unavailable", None)
    if (
        not isinstance(image, np.ndarray)
        or image.dtype != np.uint8
        or image.ndim not in (2, 3)
        or min(image.shape[:2]) < 2
        or image.shape[0] * image.shape[1] > 8192 * 8192
        or (image.ndim == 3 and image.shape[2] not in (3, 4))
    ):
        return QualityResult(None, {}, "full", "unsupported_image", None)
    if problem := image_provenance_problem(packet, name):
        return QualityResult(None, {}, "full", problem, None)
    if config.strategy != "visual":
        return _object_regions(packet, name, image, config)

    gray = _preview(image)
    boxes, priority, reason = ([_FULL], 0, "ok")
    if config.region == "auto":
        boxes, priority, reason = _motion_regions(packet, name, image)
    results = (
        _measure(
            image,
            box,
            config.weights,
            {},
            "full" if box == _FULL else "motion",
            reason,
            gray,
            previous_gray,
            priority,
        )
        for box in boxes
    )
    return max(results, key=lambda result: result.quality if result.quality is not None else -1)
