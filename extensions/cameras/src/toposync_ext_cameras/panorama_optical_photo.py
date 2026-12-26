"""Verify visibility in two stopped telephoto frames, independently of motor arrival."""

from __future__ import annotations

import asyncio
import time
from dataclasses import replace

import cv2
import numpy as np

from .panorama_capture import PanoramaCaptureError
from .panorama_route_coverage import MINIMUM_SCALE_GAIN, coverage_decision
from .panorama_scan import _finite
from .panorama_zoom import ZoomObserver, ZoomPhoto, _MAXIMUM_SAMPLE_GAP_SECONDS, _same_view
from .pipelines.operators import _bbox_iou01
from .processing.panorama_localization import frame_identity
from .processing.panorama_stability import StabilitySettings

DETECTOR_SERVICE = "vision.detector.analyze_images"
_MINIMUM_OVERLAP = .5
_SHARPNESS_FRACTION = StabilitySettings().minimum_sharpness_fraction


def _pixels(box, image: np.ndarray) -> np.ndarray:
    if (not isinstance(box, (tuple, list)) or len(box) != 4
            or not all(_finite(value) is not None for value in box)
            or not (0 <= box[0] < box[2] <= 1 and 0 <= box[1] < box[3] <= 1)):
        raise PanoramaCaptureError("zoom_subject_box_invalid")
    return np.asarray(box).reshape(2, 2) * image.shape[1::-1]


def _stopped_images(observer: ZoomObserver, photo: ZoomPhoto) -> tuple[np.ndarray, np.ndarray]:
    first, second = photo.frame, photo.comparison
    if second is None:
        raise PanoramaCaptureError(photo.details.get("comparison_reason") or "zoom_comparison_unavailable")
    identities = [frame_identity(frame["capture_evidence"]) for frame in (first, second)]
    a, b = identities
    if (photo.details.get("source_id") != observer.request.source_id
            or a is None or b is None or a[:2] != b[:2] or b[2] <= a[2]
            or (photo.details["generation"], photo.details["sequence"]) != a[1:]
            or not 0 < second["received_monotonic"] - first["received_monotonic"] <= _MAXIMUM_SAMPLE_GAP_SECONDS
            or not first["observed_at"] < second["observed_at"]):
        raise PanoramaCaptureError("zoom_frame_unverified")
    for frame in (first, second):
        if (frame["capture_evidence"]["published_at"] != frame["observed_at"]
                or frame["capture_evidence"]["received_monotonic"] != frame["received_monotonic"]
                or frame["image"].shape != (observer.height, observer.width, 3)
                or frame["image"].dtype != np.uint8):
            raise PanoramaCaptureError("zoom_frame_unverified")
    return first["image"], second["image"]


def _projection(view: dict, home: dict | None, subject: str, size: np.ndarray) -> np.ndarray:
    center = np.asarray(view["center_pixels"], dtype=float)
    corners = np.asarray(view["corners_pixels"], dtype=np.float32)
    error = _finite(view["error_pixels"])
    if (center.shape != (2,) or corners.shape != (4, 2) or len(view["scale"]) != 2
            or not np.isfinite(corners).all() or not np.isfinite(center).all()
            or not cv2.isContourConvex(corners) or cv2.pointPolygonTest(corners, tuple(center), False) < 0
            or error is None or error < 0 or np.any(np.minimum(center, size - center) < error)
            or not all(_finite(v) is not None for v in (*view["scale"], view["safe_margin_pixels"],
                                                       view["safe_fraction"]))
            or not 0 <= view["safe_fraction"] <= 1 or view["center_safe"] is not True):
        raise PanoramaCaptureError("invalid_framing_observation")
    if home is not None:
        if (_finite(home["fraction"]) is None or not 0 <= home["fraction"] <= 1
                or _finite(home["safe_margin_pixels"]) is None):
            raise PanoramaCaptureError("invalid_framing_observation")
        reason = coverage_decision(home, view, subject)
        if reason:
            raise PanoramaCaptureError(reason)
    elif view["safe_margin_pixels"] < 0:
        raise PanoramaCaptureError("zoom_home_cropped")
    if min(view["scale"]) < MINIMUM_SCALE_GAIN:
        raise PanoramaCaptureError("route_scale_gain_insufficient")
    return np.array([corners.min(axis=0), corners.max(axis=0)])


def _associate(image, detections, expected, *, subject, confidence, error):
    # A second plausible subject vetoes the photo even if the score is lower.
    plausible = []
    for detection in detections:
        score = _finite(detection["score"])
        if detection["label"] != subject or score is None or not confidence <= score <= 1:
            continue
        box = _pixels(detection["bbox01"], image)
        overlap = _bbox_iou01(box.ravel(), expected.ravel())
        center = box.mean(axis=0)
        if (np.all(center >= expected[0] - error) and np.all(center <= expected[1] + error)
                or overlap >= _MINIMUM_OVERLAP):
            plausible.append((detection, box, overlap))
    if len(plausible) > 1:
        raise PanoramaCaptureError("zoom_subject_ambiguous")
    if not plausible or plausible[0][2] < _MINIMUM_OVERLAP:
        raise PanoramaCaptureError("zoom_subject_unconfirmed")
    return plausible[0]


def _sharpness(image, box, resolution):
    (left, top), (right, bottom) = np.rint(box).astype(int)
    patch = image[top:bottom, left:right]
    if min(patch.shape[:2]) < 3 or min(resolution) < 3:
        raise PanoramaCaptureError("zoom_focus_unverified")
    # Compare detail at the same subject size. A native-resolution Laplacian
    # would penalize magnification even when more detail is resolved.
    gray = cv2.cvtColor(patch, cv2.COLOR_BGR2GRAY)
    resized = cv2.resize(gray, tuple(resolution), interpolation=cv2.INTER_AREA)
    return float(cv2.Laplacian(resized, cv2.CV_64F).var())


def _measure(images, batches, *, projected, view, subject, confidence, original_image, original_box, details):
    size = np.asarray(images[0].shape[1::-1])
    expected = np.clip(projected, 0, size)
    if len(batches) != len(images):
        raise PanoramaCaptureError("zoom_detector_failed")
    matches = [_associate(image, detections, expected, subject=subject, confidence=confidence,
                          error=view["error_pixels"]) for image, detections in zip(images, batches)]
    (item, first, overlap), (_, second, _) = matches
    temporal = _bbox_iou01(first.ravel(), second.ravel())
    details.update(subject_overlap=overlap, temporal_overlap=temporal,
                   subject_offset_pixels=(first.mean(axis=0) - view["center_pixels"]).tolist(),
                   subject_center_error_pixels=(first.mean(axis=0) - size / 2).tolist())
    if temporal < _MINIMUM_OVERLAP:
        raise PanoramaCaptureError("zoom_subject_changed")
    margin = min(min(box[0].min(), (size - box[1]).min()) for box in (first, second)) - view["error_pixels"]
    if subject == "person" and margin <= 0:
        raise PanoramaCaptureError("route_person_cropped")
    details["partial_car"] = subject == "car" and (margin <= 0 or view["safe_margin_pixels"] < 0)
    # A partially visible car must be compared with the same part of the wide frame.
    visible = (expected - projected[0]) / (projected[1] - projected[0])
    initial = original_box[0] + visible * (original_box[1] - original_box[0])
    original_size = initial[1] - initial[0]
    scale = np.minimum(first[1] - first[0], second[1] - second[0]) / original_size
    details["subject_scale"] = scale.tolist()
    if min(scale) < MINIMUM_SCALE_GAIN:
        raise PanoramaCaptureError("route_scale_gain_insufficient")
    resolution = np.rint(original_size).astype(int)
    initial_focus = _sharpness(original_image, initial, resolution)
    focus = [_sharpness(image, box, resolution) for image, box in zip(images, (first, second))]
    details.update(original_sharpness=initial_focus, subject_sharpness=focus)
    if min(focus) <= 0 or min(focus) < max(initial_focus, *focus) * _SHARPNESS_FRACTION:
        raise PanoramaCaptureError("zoom_focus_unverified")
    return item


async def verify_optical_photo(
    *, observer: ZoomObserver, photo: ZoomPhoto, subject: str, view: dict, home: dict | None,
    model_id: str, confidence: float, deadline: float, original_image: np.ndarray, original_bbox01,
) -> ZoomPhoto:
    """Keep the actual capture and separate its timestamp from proof of usefulness."""
    details = {**photo.details, "subject_visibility_verified": False}
    details.pop("source_bbox01", None)
    if photo.frame is None or details.get("status") != "captured":
        return replace(photo, details=details)
    started = time.monotonic()
    try:
        if _finite(deadline) is None or not started < deadline:
            raise PanoramaCaptureError("zoom_photo_deadline")
        if (subject not in ("person", "car") or not isinstance(original_image, np.ndarray)
                or original_image.dtype != np.uint8 or original_image.ndim != 3 or original_image.shape[2] != 3):
            raise PanoramaCaptureError("invalid_framing_observation")
        services = observer.dependencies.services if observer.dependencies is not None else None
        if (not services or not services.has(DETECTOR_SERVICE) or not isinstance(model_id, str) or not model_id.strip()
                or _finite(confidence) is None or not 0 <= confidence <= 1):
            raise PanoramaCaptureError("zoom_detector_unavailable")
        images = _stopped_images(observer, photo)
        details.update(comparison_sequence=photo.comparison["capture_evidence"]["sequence"],
                       comparison_gap_seconds=photo.comparison["received_monotonic"] - photo.frame["received_monotonic"])
        projected = _projection(view, home, subject, np.asarray(images[0].shape[1::-1]))
        original_box = _pixels(original_bbox01, original_image)
        async with asyncio.timeout(deadline - time.monotonic()):
            if await asyncio.to_thread(np.array_equal, *images):
                raise PanoramaCaptureError("zoom_frame_frozen")
            if not await asyncio.to_thread(_same_view, *images):
                raise PanoramaCaptureError("zoom_view_unconfirmed")
            try:
                batches = await services.call(DETECTOR_SERVICE, dependencies=observer.dependencies,
                                              images=images, category=subject, model_id=model_id,
                                              confidence_threshold=confidence)
            except Exception:
                raise PanoramaCaptureError("zoom_detector_failed") from None
            # A cancelled worker can finish later. Never let it mutate the receipt.
            metrics = {}
            try:
                item = await asyncio.to_thread(
                    _measure, images, batches, projected=projected, view=view, subject=subject, confidence=confidence,
                    original_image=original_image, original_box=original_box, details=metrics)
            finally:
                details.update(metrics)
        if time.monotonic() > deadline:
            raise PanoramaCaptureError("zoom_photo_deadline")
        details.update(subject_visibility_verified=True, source_bbox01=list(item["bbox01"]),
                       subject_confidence=float(item["score"]), reason="", validated_at=time.time())
    except PanoramaCaptureError as error:
        details["reason"] = error.code
    except TimeoutError:
        details["reason"] = "zoom_photo_deadline"
    except Exception:
        details["reason"] = "zoom_photo_unverified"
    details["validation_seconds"] = time.monotonic() - started
    return replace(photo, details=details)
