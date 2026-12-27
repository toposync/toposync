"""Predict telephoto framing from the stopped images of an approved route."""

from __future__ import annotations

from dataclasses import dataclass
from functools import lru_cache
from pathlib import Path

import cv2
import numpy as np

from .panorama_capture import PanoramaCaptureError
from .panorama_navigation import MAXIMUM_LIVE_CENTER_ERROR_PIXELS
from .processing.panorama_localization import ANALYSIS_WIDTH, _matching_descriptors
from .processing.panorama_mapping import ray_to_image_pixel

MINIMUM_SCALE_GAIN = 1.15


@dataclass(frozen=True)
class LensAlignment:
    wide_size: tuple[int, int]
    zoom_size: tuple[int, int]
    matrix: np.ndarray
    error_pixels: float


class _InsufficientSupport(PanoramaCaptureError):
    """Enough tentative matches, but too few independent or well-distributed points."""


def _features(image, *, grid, limit=1920):
    # Bound peak memory on 4K cameras. Return coordinates in native pixels.
    height, width = image.shape
    if max(width, height) > limit:
        scale = limit / max(width, height)
        image = cv2.resize(image, None, fx=scale, fy=scale, interpolation=cv2.INTER_AREA)
    # Preserve weaker shared features when the two lenses expose the scene differently.
    detector = cv2.SIFT_create(nfeatures=6000 // (grid * grid), contrastThreshold=.02)
    points, descriptors = [], []
    rows, columns = image.shape
    for row in range(grid):
        for column in range(grid):
            left, top = column * columns // grid, row * rows // grid
            tile = image[top:(row + 1) * rows // grid, left:(column + 1) * columns // grid]
            keypoints, features = detector.detectAndCompute(tile, None)
            if features is not None:
                points.extend((point.pt[0] + left, point.pt[1] + top) for point in keypoints)
                descriptors.append(features)
    if len(points) < 30:
        raise PanoramaCaptureError("zoom_alignment_unverified")
    native = (np.asarray(points) + .5) * (np.array([width, height]) / image.shape[::-1]) - .5
    return native, _matching_descriptors(np.concatenate(descriptors))


def align_lenses(wide: np.ndarray, zoom: np.ndarray) -> LensAlignment:
    """Fit a similarity on static features. Validate on separate image blocks."""
    try:
        return _fit_lenses(wide, zoom)
    except PanoramaCaptureError as error:
        if error.code != "zoom_alignment_unverified":
            raise
        # Redistribute the same feature budget only for insufficient support.
        # Matches still compete globally and use the same validation blocks.
        grid = 3 if isinstance(error, _InsufficientSupport) else 1
    contrast = cv2.createCLAHE(clipLimit=1.5, tileGridSize=(12, 8))
    enhanced = contrast.apply(wide), contrast.apply(zoom)
    try:
        return _fit_lenses(*enhanced, grid=grid)
    except _InsufficientSupport:
        if max(zoom.shape) <= 1280:
            raise
    # The telephoto can resolve texture absent in the wide view. Only change
    # descriptor scale. Fit and independent validation stay in native pixels.
    try:
        return _fit_lenses(wide, zoom, zoom_limit=1280)
    except _InsufficientSupport:
        # Features on a single edge cannot establish alignment. Give each
        # tile a share of the descriptor budget, still matching globally.
        return _fit_lenses(*enhanced, grid=3, zoom_limit=1280)


def _fit_lenses(wide: np.ndarray, zoom: np.ndarray, *, grid=1, zoom_limit=1920) -> LensAlignment:
    # For a high-resolution wide lens preserve native feature detail around
    # the optical axis. The fit must still satisfy the full zoom-image tests.
    height, width = wide.shape
    left, top = max(0, (width - 1920) // 2), max(0, (height - 1080) // 2)
    wide_points, wide_features = _features(wide[top:height-top, left:width-left], grid=grid)
    wide_points += [left, top]
    zoom_points, zoom_features = _features(zoom, grid=grid, limit=zoom_limit)
    pairs = [m for m, n in cv2.BFMatcher().knnMatch(zoom_features, wide_features, k=2)
             if m.distance < .74 * n.distance]
    if len(pairs) < 30:
        raise PanoramaCaptureError("zoom_alignment_unverified")
    source = wide_points[[match.trainIdx for match in pairs]]
    target = zoom_points[[match.queryIdx for match in pairs]]
    block = max(8, zoom.shape[1] // 15)
    held_out = (np.floor(target / block).sum(axis=1) % 3 == 0)
    if held_out.sum() < 10 or (~held_out).sum() < 20:
        raise _InsufficientSupport("zoom_alignment_unverified")
    tolerance = max(2., 4.5 * wide.shape[1] / 3840)
    matrix, mask = cv2.estimateAffinePartial2D(target[~held_out], source[~held_out], method=cv2.RANSAC,
                                               ransacReprojThreshold=tolerance)
    if matrix is None or mask is None or not np.isfinite(matrix).all():
        raise PanoramaCaptureError("zoom_alignment_unverified")
    if mask.sum() < 20:
        raise _InsufficientSupport("zoom_alignment_unverified")
    support = target[~held_out][mask.ravel() > 0]
    residuals = np.linalg.norm(target[held_out] @ matrix[:, :2].T + matrix[:, 2] - source[held_out], axis=1)
    accepted = residuals <= tolerance
    scale = np.linalg.norm(matrix[0, :2])
    if scale <= 0 or accepted.sum() < 10 or accepted.mean() < .60:
        raise PanoramaCaptureError("zoom_alignment_unverified")
    if np.any(np.ptp(support, axis=0) < np.array(zoom.shape[::-1]) / 3):
        raise _InsufficientSupport("zoom_alignment_unverified")
    return LensAlignment(wide.shape[::-1], zoom.shape[::-1], cv2.invertAffineTransform(matrix),
                         float(np.percentile(residuals[accepted], 95) / scale))


@lru_cache(maxsize=16)
def _alignment(wide: Path, zoom: Path, wide_version: int, zoom_version: int) -> LensAlignment:
    # Cache only the fitted numbers, never the two full-resolution images.
    images = [cv2.imread(str(path), cv2.IMREAD_GRAYSCALE) for path in (wide, zoom)]
    if any(image is None for image in images):
        raise PanoramaCaptureError("zoom_reference_unavailable")
    return align_lenses(*images)


def reference_alignment(wide: Path, zoom: Path) -> LensAlignment:
    return _alignment(wide, zoom, wide.stat().st_mtime_ns, zoom.stat().st_mtime_ns)


def _fraction(box, size, margin):
    window = np.float32([[margin, margin], [size[0] - margin, margin],
                         size - margin, [margin, size[1] - margin]])
    if np.any(size <= 2 * margin):
        return 0.
    area, _ = cv2.intersectConvexConvex(box, window)
    return float(np.clip(area / cv2.contourArea(box), 0, 1))


def _sides(box):
    midpoints = (box + np.roll(box, -1, axis=0)) / 2
    return np.linalg.norm(midpoints[[1, 2]] - midpoints[[3, 0]], axis=1)


def wide_pixels(rays, lens, rotation):
    pixels = [ray_to_image_pixel(ray, lens, rotation_matrix=rotation) for ray in rays]
    if None in pixels:
        raise PanoramaCaptureError("route_target_outside_view")
    return np.asarray(pixels)


def measure_coverage(rays, lens, rotation, alignment: LensAlignment, pose_error, original_size=None):
    if (lens["width"], lens["height"]) != alignment.wide_size:
        raise PanoramaCaptureError("zoom_source_changed")
    pixels = wide_pixels(rays, lens, rotation)
    matrix = alignment.matrix
    projected = pixels @ matrix[:, :2].T + matrix[:, 2]
    center, corners = projected[0], np.float32(projected[1:])
    if (not np.isfinite(projected).all() or not cv2.isContourConvex(corners)
            or cv2.contourArea(corners) < 1 or cv2.pointPolygonTest(corners, tuple(center), False) < 0):
        raise PanoramaCaptureError("invalid_framing_observation")
    size = np.array(alignment.zoom_size)
    # Include both endpoint tolerances in the same native telephoto pixel space.
    uncertainty = alignment.error_pixels + pose_error * np.linalg.norm(matrix[0, :2])
    margin = float(min(corners.min(), (size - corners).min()) - uncertainty)
    sides = _sides(pixels[1:]) if original_size is None else original_size
    if np.any(sides <= 0):
        raise PanoramaCaptureError("invalid_framing_observation")
    offset = center - size / 2
    return {"center_pixels": center.tolist(), "corners_pixels": projected[1:].tolist(),
            "offset_pixels": offset.tolist(), "center_error_pixels": float(np.linalg.norm(offset)),
            "fraction": _fraction(corners, size, 0), "safe_fraction": _fraction(corners, size, uncertainty),
            "safe_margin_pixels": margin, "center_safe": bool(np.all(np.minimum(center, size - center) >= uncertainty)),
            "scale": (_sides(corners) / sides).tolist(), "error_pixels": float(uncertainty)}, sides


def framing_veto(arrival: dict, subject: str) -> str:
    """Check whether the subject fits, independently of the gain over a previous view."""
    if not arrival["center_safe"]:
        return "route_target_off_center"
    if subject == "person" and arrival["safe_margin_pixels"] < 0:
        return "route_person_cropped"
    if subject == "car" and arrival["safe_fraction"] < .60:
        return "route_car_cropped"
    return ""


def coverage_decision(home: dict, arrival: dict, subject: str) -> str:
    """Return the first veto shared by prediction and dispatch, or no veto."""
    if home["safe_margin_pixels"] >= 0:
        return "route_home_already_covers"
    veto = framing_veto(arrival, subject)
    if veto:
        return veto
    if arrival["safe_fraction"] < home["fraction"] + .15:
        return "route_coverage_gain_insufficient"
    if min(arrival["scale"]) < MINIMUM_SCALE_GAIN:
        return "route_scale_gain_insufficient"
    return ""


def pose_error_pixels(lens, observation):
    # Include native preset repeatability and held-out localization error.
    # Older approved pairs without those measurements retain the full tolerance.
    width = lens["width"]
    if "validation_p95_pixels" not in observation:
        return MAXIMUM_LIVE_CENTER_ERROR_PIXELS * width / min(width, ANALYSIS_WIDTH)
    analysis_width = observation.get("analysis_width")
    error = observation["validation_p95_pixels"] + observation.get("center_error_pixels", 0)
    if not np.isfinite([analysis_width, error]).all() or analysis_width <= 0 or error < 0:
        raise PanoramaCaptureError("route_not_ready")
    return error * width / analysis_width


def predicted_coverage(subject, rays, lens, points, alignments, *, pose_errors=None):
    origin_error, destination_error = pose_errors or [pose_error_pixels(lens, point) for point in points]
    home, original_size = measure_coverage(rays, lens, points[0]["rotation_matrix"], alignments[0], 2 * origin_error)
    arrival, _ = measure_coverage(rays, lens, points[1]["rotation_matrix"], alignments[1],
                                  origin_error + destination_error, original_size)
    return {"home": home, "arrival": arrival, "reason": coverage_decision(home, arrival, subject),
            "partial_car": subject == "car" and arrival["safe_margin_pixels"] < 0,
            "subject_visibility_verified": False}
