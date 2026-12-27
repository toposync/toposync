"""A single wide-lens direction for a subject framed by a second, fixed lens."""

from __future__ import annotations

import math
import time
from itertools import combinations

import cv2
import numpy as np

from .panorama_capture import PanoramaCaptureError
from .panorama_route_coverage import (
    LensAlignment, align_lenses, measure_coverage, pose_error_pixels, predicted_coverage, wide_pixels,
)
from .processing.panorama_localization import frame_identity
from .processing.panorama_mapping import (
    _rotation_basis, image_pixel_to_ray, ray_to_panorama_pixel,
)

REPETITIONS = 3
MAXIMUM_PAIR_AGE_SECONDS = 1.25


def return_magnification(alignment: LensAlignment) -> float:
    """Both view comparators normalize to the same analysis width.

    Convert the native wide-to-zoom transform into that common pixel space.
    A lower-magnification second lens never relaxes the wide return limit.
    """
    scale = float(np.linalg.norm(alignment.matrix[:, :2], ord=2))
    gain = scale * alignment.wide_size[0] / alignment.zoom_size[0]
    if not math.isfinite(gain) or gain <= 0:
        raise PanoramaCaptureError("zoom_alignment_unverified")
    return max(1., gain)


def require_optical_ray(localizer, ray):
    """Apply the same directional admission to a click and an observed subject."""
    mask = getattr(localizer, "coverage_mask", None)
    if not isinstance(mask, np.ndarray) or mask.ndim != 2 or not mask.size:
        raise PanoramaCaptureError("coverage_unavailable")
    u, v = ray_to_panorama_pixel(ray)
    height, width = mask.shape
    x, y = int(u * width) % width, min(height - 1, int(v * height))
    if not mask[y, x] or localizer.target_reference(ray) is None:
        raise PanoramaCaptureError("visual_target_unreachable")
    return u, v


def _require_margin(localizer, rotation, rays, radius):
    """Check the complete projected footprint, including holes and the horizontal seam."""
    lens = localizer.lens
    pixels = wide_pixels(rays, lens, rotation)
    vertices = [require_optical_ray(localizer, ray) for ray in rays]
    if radius > 0:
        corners = pixels[1:] if len(pixels) > 1 else pixels
        offsets = radius * np.array([[-1, -1], [1, -1], [1, 1], [-1, 1]])
        expanded = cv2.convexHull(np.float32(corners[:, None] + offsets).reshape(-1, 2)).reshape(-1, 2)
        for x, y in expanded:
            if not (0 <= x <= lens["width"] - 1 and 0 <= y <= lens["height"] - 1):
                raise PanoramaCaptureError("route_target_outside_view")
            ray = image_pixel_to_ray(x, y, lens, rotation_matrix=rotation)
            vertices.append(require_optical_ray(localizer, ray))
    if len(vertices) < 3:
        return
    mask = localizer.coverage_mask
    height, width = mask.shape
    uv = np.array(vertices)
    uv[:, 0] = (uv[:, 0] - uv[0, 0] + .5) % 1 - .5 + uv[0, 0]
    if np.ptp(uv[:, 0]) >= .5:
        raise PanoramaCaptureError("visual_target_unreachable")
    polygon = np.floor(uv * [width, height]).astype(np.int32)
    polygon[:, 1] = np.minimum(polygon[:, 1], height - 1)
    left, top = polygon.min(axis=0)
    right, bottom = polygon.max(axis=0)
    region = mask[top:bottom + 1, np.arange(left, right + 1) % width]
    if not region.all():
        footprint = np.zeros(region.shape, np.uint8)
        cv2.fillConvexPoly(footprint, cv2.convexHull(polygon - [int(left), int(top)]), 1)
        if np.any((footprint > 0) & (region == 0)):
            raise PanoramaCaptureError("visual_target_unreachable")


def _sample(frame, now, wall_now):
    evidence = frame.get("capture_evidence") or {}
    image = frame.get("image")
    if not frame_identity(evidence) or not isinstance(image, np.ndarray) or image.dtype != np.uint8:
        raise PanoramaCaptureError("zoom_frame_unverified")
    received = evidence.get("received_monotonic", frame.get("received_monotonic"))
    published = evidence.get("published_at")
    captured = evidence.get("captured_monotonic") if evidence.get("physical_timestamp_verified") is True else None
    if (type(received) not in (int, float) or not 0 <= now - received < MAXIMUM_PAIR_AGE_SECONDS
            or type(published) not in (int, float) or not 0 <= wall_now - published < MAXIMUM_PAIR_AGE_SECONDS
            or (evidence.get("physical_timestamp_verified") is True
                and (type(captured) not in (int, float) or not now - MAXIMUM_PAIR_AGE_SECONDS < captured <= received))):
        raise PanoramaCaptureError("zoom_frame_unverified")
    if image.ndim == 3 and image.shape[2] == 3:
        image = cv2.cvtColor(image, cv2.COLOR_BGR2GRAY)
    if image.ndim != 2 or min(image.shape) < 2:
        raise PanoramaCaptureError("zoom_frame_unverified")
    return image, received, captured


def align_stopped_pair(*, wide: dict, zoom: dict, stable: bool, verified_alignment: LensAlignment | None = None) -> tuple[LensAlignment, dict]:
    """Fit current stopped samples off the event loop. Receipt time is not exposure time."""
    if stable is not True:
        raise PanoramaCaptureError("stop_unconfirmed")
    now, wall_now = time.monotonic(), time.time()
    first, first_received, first_capture = _sample(wide, now, wall_now)
    second, second_received, second_capture = _sample(zoom, now, wall_now)
    if frame_identity(wide["capture_evidence"]) == frame_identity(zoom["capture_evidence"]):
        raise PanoramaCaptureError("zoom_frame_unverified")
    if verified_alignment and (first.shape[::-1] != verified_alignment.wide_size
                               or second.shape[::-1] != verified_alignment.zoom_size):
        raise PanoramaCaptureError("zoom_frame_unverified")
    alignment = verified_alignment or align_lenses(first, second)
    physical = first_capture is not None and second_capture is not None
    return alignment, {
        "wide_size": list(alignment.wide_size), "zoom_size": list(alignment.zoom_size),
        "error_pixels": alignment.error_pixels, "timing_basis": "physical_capture" if physical else "local_observation",
        "received_skew_seconds": abs(first_received - second_received),
        "capture_skew_seconds": abs(first_capture - second_capture) if physical else None,
    }


def _axis_pixel(lens, alignment):
    if alignment.wide_size != (lens["width"], lens["height"]):
        raise PanoramaCaptureError("zoom_source_changed")
    matrix = np.asarray(alignment.matrix, dtype=float)
    if (matrix.shape != (2, 3) or not np.isfinite(matrix).all()
            or len(alignment.zoom_size) != 2 or any(type(n) is not int or n < 2 for n in alignment.zoom_size)
            or not math.isfinite(alignment.error_pixels) or alignment.error_pixels < 0):
        raise PanoramaCaptureError("zoom_alignment_unverified")
    linear = matrix[:, :2]
    scale = np.linalg.det(linear)
    if scale <= 1e-12 or not np.allclose(linear.T @ linear, scale * np.eye(2), atol=1e-9, rtol=1e-6):
        raise PanoramaCaptureError("zoom_alignment_unverified")
    pixel = np.linalg.solve(linear, np.array(alignment.zoom_size) / 2 - matrix[:, 2])
    if not np.all((pixel >= 0) & (pixel <= np.array(alignment.wide_size) - 1)):
        raise PanoramaCaptureError("zoom_alignment_unverified")
    return pixel


def _rotation_for_subject(lens, rotation, alignment, subject_ray):
    """Compose local rotations, preserving the panorama's camera-to-reference convention."""
    pixel = _axis_pixel(lens, alignment)
    basis = _rotation_basis(rotation)
    axis = basis.T @ image_pixel_to_ray(*pixel, lens, rotation_matrix=rotation)
    target = basis.T @ subject_ray
    cross = np.cross(axis, target)
    sine, cosine = np.linalg.norm(cross), axis @ target
    if sine < 1e-10:
        if cosine < 0:
            raise PanoramaCaptureError("visual_target_unreachable")
        return np.asarray(rotation, dtype=float)
    correction, _ = cv2.Rodrigues(cross * (math.atan2(sine, cosine) / sine))
    return np.asarray(rotation) @ correction


def _validated(rays, pose, count):
    try:
        rays = np.asarray(rays, dtype=float)
        if (rays.shape != (count, 3) or not np.isfinite(rays).all()
                or np.any(np.abs(np.linalg.norm(rays, axis=1) - 1) > 1e-6)
                or "validation_p95_pixels" not in pose or "analysis_width" not in pose):
            raise ValueError
        _rotation_basis(pose["rotation_matrix"])
    except (KeyError, TypeError, ValueError):
        raise PanoramaCaptureError("invalid_framing_observation") from None
    return rays


def optical_view(*, localizer, subject, rays, pose, alignment: LensAlignment, origin=None):
    """Project onto the measured zoom image. Geometry alone cannot verify subject identity."""
    if subject not in ("person", "car"):
        raise PanoramaCaptureError("invalid_framing_observation")
    rays = _validated(rays, pose, 5)
    lens = localizer.lens
    axis_pixel = _axis_pixel(lens, alignment)
    rotation = pose["rotation_matrix"]
    axis = image_pixel_to_ray(*axis_pixel, lens, rotation_matrix=rotation)
    pose_error = pose_error_pixels(lens, pose)
    origin_error = pose_error if origin is None else pose_error_pixels(lens, origin)
    if "arrival_error_pixels" in pose:
        pose_error, _ = _projected_error(localizer, rays, pose, alignment, origin_error)
    original_size = None
    if origin is not None:
        _, original_size = measure_coverage(rays, lens, origin["rotation_matrix"], alignment, 0)
    view, _ = measure_coverage(rays, lens, rotation, alignment, origin_error + pose_error, original_size)
    return {**view, "axis_ray": list(axis), "subject_visibility_verified": False}


def optical_point(*, localizer, center_ray, origin, alignment: LensAlignment, arrival_error_pixels=0.):
    """A supervised static point has no subject box or predicted photo gain."""
    center = _validated([center_ray], origin, 1)[0]
    if (type(arrival_error_pixels) not in (int, float) or not math.isfinite(arrival_error_pixels)
            or arrival_error_pixels < 0):
        raise PanoramaCaptureError("invalid_arrival_limit")
    lens = localizer.lens
    rotation = _rotation_for_subject(lens, origin["rotation_matrix"], alignment, center)
    ray = _rotation_basis(rotation)[:, 2]
    margin = (pose_error_pixels(lens, origin) + arrival_error_pixels
              + alignment.error_pixels / np.linalg.norm(alignment.matrix[0, :2]))
    _require_margin(localizer, rotation, [center], margin)
    _require_margin(localizer, rotation, [ray], margin)
    pixel = wide_pixels([center], lens, rotation)[0]
    projected = alignment.matrix[:, :2] @ pixel + alignment.matrix[:, 2]
    error = float(np.linalg.norm(projected - np.array(alignment.zoom_size) / 2))
    if error > .01:
        raise PanoramaCaptureError("zoom_alignment_unverified")
    return {"ray": ray.tolist(), "rotation_matrix": rotation.tolist(), "center_error_pixels": error}


def require_alignment_match(lens, reference, other):
    """Repeated acquisitions at *one* position must agree over the entire telephoto field."""
    _axis_pixel(lens, reference)
    _axis_pixel(lens, other)
    if other.zoom_size != reference.zoom_size:
        raise PanoramaCaptureError("zoom_source_changed")
    size = np.array(reference.zoom_size)
    corners = np.array([[0, 0], [size[0], 0], size, [0, size[1]]])
    inverse = cv2.invertAffineTransform(reference.matrix)
    original = corners @ inverse[:, :2].T + inverse[:, 2]
    residual = np.linalg.norm(original @ other.matrix[:, :2].T + other.matrix[:, 2] - corners, axis=1)
    if residual.max() > reference.error_pixels + other.error_pixels + 1e-6:
        raise PanoramaCaptureError("zoom_transfer_unverified")


def _transfer_model(lens, guard, visit, repeats):
    if not repeats:
        if visit is not guard:
            require_alignment_match(lens, guard, visit)
        return None
    samples = (*repeats, visit)
    if len(samples) != REPETITIONS or len({id(fit) for fit in (*samples, guard)}) != REPETITIONS + 1:
        raise PanoramaCaptureError("zoom_transfer_unverified")
    if visit.zoom_size != guard.zoom_size:
        raise PanoramaCaptureError("zoom_source_changed")
    differences = []
    for first, second in combinations(samples, 2):
        require_alignment_match(lens, first, second)
        differences.append((first.matrix - second.matrix).tolist())
    return {"displacement": (visit.matrix - guard.matrix).tolist(), "spread": differences,
            "residual": max(fit.error_pixels for fit in samples) - visit.error_pixels}


def _projected_error(localizer, rays, point, visit, origin_error):
    """Re-evaluate the full subject on the frozen rotation if the box changes before dispatch."""
    lens = localizer.lens
    transfer = point.get("transfer_model")
    transfer_error = 0.
    if transfer:
        pixels = wide_pixels(rays, lens, point["rotation_matrix"])
        homogeneous = np.column_stack((pixels, np.ones(len(pixels))))

        def maximum(difference):
            return float(np.linalg.norm(homogeneous @ np.asarray(difference).T, axis=1).max())

        transfer_error = (maximum(transfer["displacement"]) + max(map(maximum, transfer["spread"]))
                          + transfer["residual"])
    scale = np.linalg.norm(visit.matrix[0, :2])
    native_error = origin_error + point["arrival_error_pixels"] + transfer_error / scale
    if transfer:
        radius = native_error + visit.error_pixels / scale
        _require_margin(localizer, point["rotation_matrix"], rays, radius)
        _require_margin(localizer, point["rotation_matrix"], [point["ray"]], radius)
    return native_error, transfer_error


def optical_aim(*, localizer, subject, rays, origin, alignment: LensAlignment,
                arrival_error_pixels: float, visit_alignment: LensAlignment | None = None,
                arrival_repeats: tuple[LensAlignment, ...] = (), fixed_marker=None):
    """Return the wide axis for one frozen visit; arrival error is in native wide pixels."""
    if subject not in ("person", "car"):
        raise PanoramaCaptureError("invalid_framing_observation")
    rays = _validated(rays, origin, 5)
    lens = localizer.lens
    _axis_pixel(lens, alignment)
    visit = visit_alignment or alignment
    transfer = _transfer_model(lens, alignment, visit, arrival_repeats)
    origin_error = pose_error_pixels(lens, origin)
    # A fixed preset aims at its tested marker. Coverage still uses the live subject.
    center = rays[0] if fixed_marker is None else fixed_marker
    point = optical_point(localizer=localizer, center_ray=center, origin=origin, alignment=visit,
                          arrival_error_pixels=arrival_error_pixels)
    point.update(analysis_width=origin["analysis_width"], validation_p95_pixels=origin["validation_p95_pixels"],
                 arrival_error_pixels=arrival_error_pixels, transfer_model=transfer)
    arrival_error, transfer_error = _projected_error(localizer, rays, point, visit, origin_error)
    coverage = predicted_coverage(subject, rays, lens, (origin, point), (alignment, visit),
                                  pose_errors=(origin_error, arrival_error))
    _require_margin(localizer, origin["rotation_matrix"], rays, origin_error)
    reason = coverage["reason"]
    decision = "home" if reason == "route_home_already_covers" else "reject" if reason else "move"
    return {**point, "decision": decision, "reason": reason, "transfer_error_pixels": transfer_error,
            "coverage": coverage, "transfer_verified": visit is not alignment}
