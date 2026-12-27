"""Canonical mask projection and conservative, frame-bound region decisions."""

from __future__ import annotations

import cv2
import numpy as np

from toposync.runtime.pipelines.image_geometry import geometry_matrix, source_pixels

from .panorama_mapping import _calibrated_pixels, _lens_arrays, _rotation_basis


def observed_pixels(pixels, geometry):
    valid = np.ones(len(pixels), dtype=bool)
    domains = [{"size": geometry["image_size"], "matrix": np.eye(3)},
               {"size": geometry["source_size"], "matrix": geometry["to_source"]},
               *geometry.get("valid_domains", [])]
    for domain in domains:
        points = source_pixels(pixels, np.asarray(domain["matrix"]))
        width, height = domain["size"]
        valid &= ((points[:, 0] >= 0) & (points[:, 0] <= width - 1)
                  & (points[:, 1] >= 0) & (points[:, 1] <= height - 1))
    return valid


def rasterize_region(strokes, width, height, *, wrap=False):
    if not (2 <= width <= 8192 and 2 <= height <= 4096):
        raise ValueError("visual_region_dimensions_invalid")
    mask = np.zeros((height, width), dtype=np.uint8)
    for stroke in strokes:
        points = np.asarray(stroke.points01, dtype=float) * [width - 1, height - 1]
        thickness = max(1, round(stroke.diameter01 * min(width, height)))
        color = 255 if stroke.op == "paint" else 0
        previous = points[0]
        segments = [(previous, previous)]
        for point in points[1:]:
            adjusted = point.copy()
            if wrap:
                adjusted[0] = previous[0] + (point[0] - previous[0] + width / 2) % width - width / 2
            segments.append((previous, adjusted))
            previous = adjusted
        for first, second in segments:
            # Repeat only the local unwrapped segment, not a line across the seam.
            offsets = [0] if not wrap else range(
                int(np.floor(-max(first[0], second[0]) / width)),
                int(np.ceil((width - min(first[0], second[0])) / width)) + 1,
            )
            for offset in offsets:
                a, b = np.rint(first + [offset * width, 0]).astype(int), np.rint(second + [offset * width, 0]).astype(int)
                cv2.line(mask, tuple(a), tuple(b), color, thickness, cv2.LINE_8)
                cv2.circle(mask, tuple(a), max(1, thickness // 2), color, -1)
                cv2.circle(mask, tuple(b), max(1, thickness // 2), color, -1)
    if not mask.any():
        raise ValueError("visual_region_empty")
    return mask


def source_rays(original, located):
    """Map source pixels into the shared panorama basis."""
    matrix, distortion, _, _ = _lens_arrays(located["lens"])
    ideal = _calibrated_pixels(original, matrix, distortion)
    return np.column_stack((ideal, np.ones(len(ideal)))) @ _rotation_basis(located["rotation_matrix"]).T


def frame_to_reference(pixels, located, geometry, reference_size):
    original = source_pixels(pixels, np.asarray(geometry["to_source"], dtype=float))
    if "homography" in located:
        return (source_pixels(original, np.asarray(located["homography"]))
                * (np.asarray(reference_size) - 1) / (np.asarray(located["reference_size"]) - 1))
    rays = source_rays(original, located)
    u = (np.arctan2(rays[:, 1], rays[:, 0]) / (2 * np.pi) + .5) % 1
    v = .5 - np.arctan2(rays[:, 2], np.hypot(rays[:, 0], rays[:, 1])) / np.pi
    return np.column_stack((u, v)) * (np.asarray(reference_size) - 1)


def _reference_rays(uv):
    pan, tilt = (uv[:, 0] * 2 - 1) * np.pi, (.5 - uv[:, 1]) * np.pi
    return np.column_stack((np.cos(tilt) * np.cos(pan), np.cos(tilt) * np.sin(pan), np.sin(tilt)))


def reference_to_frame(pixels, located, geometry, reference_size):
    if "homography" in located:
        reference = pixels * (np.asarray(located["reference_size"]) - 1) / (np.asarray(reference_size) - 1)
        original = source_pixels(reference, np.linalg.inv(located["homography"]))
        valid = np.ones(len(pixels), dtype=bool)
    else:
        uv = pixels / (np.asarray(reference_size) - 1)
        local = _reference_rays(uv) @ _rotation_basis(located["rotation_matrix"])
        matrix, distortion, _, _ = _lens_arrays(located["lens"])
        original = cv2.projectPoints(local, np.zeros(3), np.zeros(3), matrix, distortion)[0].reshape(-1, 2)
        valid = local[:, 2] > 1e-6
    current = source_pixels(original, np.linalg.inv(geometry["to_source"]))
    width, height = geometry["image_size"]
    source_width, source_height = geometry["source_size"]
    valid &= ((current[:, 0] >= 0) & (current[:, 0] <= width - 1)
              & (current[:, 1] >= 0) & (current[:, 1] <= height - 1)
              & (original[:, 0] >= 0) & (original[:, 0] <= source_width - 1)
              & (original[:, 1] >= 0) & (original[:, 1] <= source_height - 1))
    return current, valid & observed_pixels(current, geometry)


def reference_mask_points(mask, pixels):
    """Sample a fixed alignment mask; outside points never provide support."""
    valid = np.isfinite(pixels).all(axis=1) & (pixels >= 0).all(axis=1)
    valid &= (pixels[:, 0] <= mask.shape[1] - 1) & (pixels[:, 1] <= mask.shape[0] - 1)
    points = np.rint(pixels[valid]).astype(np.int64)
    selected = np.zeros(len(pixels), dtype=bool)
    selected[valid] = mask[points[:, 1], points[:, 0]] > 0
    return selected


def canonical_region(image, mask, coverage, located, geometry, *, maximum_side=256, wrap=False):
    """Resample only fully observed region pixels into an immutable reference grid."""
    if (not isinstance(image, np.ndarray) or image.dtype != np.uint8 or image.ndim != 3
            or image.shape[2] != 3 or image.shape[0] * image.shape[1] > 4_000_000
            or type(maximum_side) is not int or not 32 <= maximum_side <= 512):
        raise ValueError("visual_region_image_invalid")
    geometry_matrix(geometry, image.shape[1], image.shape[0])
    if located.get("status") != "localized" or located.get("capture_evidence") != geometry.get("capture_evidence"):
        raise ValueError("visual_region_localization_unverified")
    if (not isinstance(mask, np.ndarray) or mask.dtype != np.uint8 or mask.ndim != 2
            or not 2 <= mask.shape[1] <= 8192 or not 2 <= mask.shape[0] <= 4096
            or not isinstance(coverage, np.ndarray) or coverage.shape != mask.shape):
        raise ValueError("visual_region_dimensions_invalid")
    count = np.count_nonzero(mask)
    if not 1 <= count <= 1_000_000:
        raise ValueError("visual_region_pixel_limit")
    if np.any((mask > 0) & (coverage == 0)):
        raise ValueError("visual_region_outside_reference_coverage")
    ys, xs = np.nonzero(mask)
    points = np.column_stack((xs, ys)).astype(float)
    observed, valid = reference_to_frame(points, located, geometry, mask.shape[1::-1])
    if not valid.all():
        raise ValueError("visual_region_outside" if not valid.any() else "visual_region_partial")
    support = np.asarray(located.get("support_pixels", []), dtype=float)
    if support.ndim != 2 or support.shape[1] != 2 or len(support) < 3 or not np.isfinite(support).all():
        raise ValueError("visual_region_local_support_missing")
    support = source_pixels(support, np.linalg.inv(geometry["to_source"]))
    hull = cv2.convexHull(support.astype(np.float32))
    boundary = cv2.convexHull(observed.astype(np.float32)).reshape(-1, 2)
    if any(cv2.pointPolygonTest(hull, tuple(map(float, point)), False) < 0 for point in boundary):
        raise ValueError("visual_region_local_support_missing")
    columns = np.unique(xs)
    start, width = int(xs.min()), int(xs.max() - xs.min() + 1)
    if wrap:
        gaps = np.diff(np.r_[columns, columns[0] + mask.shape[1]])
        gap = int(np.argmax(gaps))
        start = int(columns[(gap + 1) % len(columns)])
        width = int(mask.shape[1] - gaps[gap] + 1)
    top, height = int(ys.min()), int(ys.max() - ys.min() + 1)
    scale = min(1, maximum_side / max(width, height))
    output_width, output_height = max(1, round(width * scale)), max(1, round(height * scale))
    x = (start + (np.arange(output_width) + .5) * width / output_width - .5) % mask.shape[1]
    y = top + (np.arange(output_height) + .5) * height / output_height - .5
    grid_x, grid_y = np.meshgrid(x, y)
    grid = np.column_stack((grid_x.ravel(), grid_y.ravel()))
    current, valid = reference_to_frame(grid, located, geometry, mask.shape[1::-1])
    selected = reference_mask_points(mask, grid)
    if not selected.any() or not valid[selected].all():
        raise ValueError("visual_region_partial")
    output = cv2.remap(image, current[:, 0].reshape(output_height, output_width).astype(np.float32),
                       current[:, 1].reshape(output_height, output_width).astype(np.float32), cv2.INTER_LINEAR)
    output[~selected.reshape(output_height, output_width)] = 0
    output.flags.writeable = False
    return output


def project_region(mask, coverage, located, geometry):
    width, height = geometry["image_size"]
    geometry_matrix(geometry, width, height)
    reference_size = [mask.shape[1], mask.shape[0]]
    if not isinstance(coverage, np.ndarray) or coverage.shape != mask.shape or np.any((mask > 0) & (coverage == 0)):
        raise ValueError("visual_region_outside_reference_coverage")
    projected = np.zeros((height, width), dtype=np.uint8)
    valid = np.zeros_like(projected)
    for start in range(0, height, 128):
        ys, xs = np.mgrid[start:min(height, start + 128), :width]
        pixels = np.column_stack((xs.ravel(), ys.ravel())).astype(float)
        mapped = frame_to_reference(pixels, located, geometry, reference_size)
        optical = observed_pixels(pixels, geometry).reshape(xs.shape)
        mx, my = mapped[:, 0].reshape(xs.shape).astype(np.float32), mapped[:, 1].reshape(xs.shape).astype(np.float32)
        projected[start:start + len(xs)] = cv2.remap(mask, mx, my, cv2.INTER_NEAREST)
        valid[start:start + len(xs)] = cv2.remap(coverage, mx, my, cv2.INTER_NEAREST) * optical
    projected[valid == 0] = 0
    visible, total = 0, int(np.count_nonzero(mask))
    for start in range(0, mask.shape[0], 128):
        y, x = np.nonzero(mask[start:start + 128])
        if len(x):
            _, observed = reference_to_frame(np.column_stack((x, y + start)), located, geometry, reference_size)
            visible += int(observed.sum())
    state = "outside" if visible == 0 else "full" if visible == total else "partial"
    return projected, valid, {"state": state, "visible_fraction": visible / total}


def local_support_error(tested, located, geometry, *, diagnostics=None):
    """Return a conservative frame-space error only within nearby held-out matches."""
    support = np.asarray(located.get("support_pixels", []), dtype=float)
    if diagnostics is not None:
        diagnostics["matches"] = len(support)
    if len(support) < 3:
        if diagnostics is not None:
            diagnostics["reason"] = "insufficient_matches"
        return None
    support = source_pixels(support, np.linalg.inv(geometry["to_source"]))
    hull = cv2.convexHull(support.astype(np.float32))
    for point in tested:
        coordinates = tuple(map(float, point))
        if cv2.pointPolygonTest(hull, coordinates, False) < 0:
            if diagnostics is not None:
                diagnostics.update(reason="outside_hull",
                                   hull_gap_frame_pixels=-cv2.pointPolygonTest(hull, coordinates, True))
            return None
    original_tested = source_pixels(tested, np.asarray(geometry["to_source"]))
    original_support = np.asarray(located["support_pixels"])
    nearest = np.linalg.norm(original_tested[:, None] - original_support[None, :], axis=2).min(axis=1)
    limit = .2 * min(geometry["source_size"])
    if diagnostics is not None:
        diagnostics.update(nearest_source_pixels=float(nearest.max()), limit_source_pixels=limit)
    if np.any(nearest > limit):
        if diagnostics is not None:
            diagnostics["reason"] = "nearest_too_far"
        return None
    source_error = located["validation_p95_pixels"] * geometry["source_size"][0] / located["analysis_width"]
    displaced = np.concatenate([original_tested + offset for offset in
                               ([source_error, 0], [-source_error, 0], [0, source_error], [0, -source_error])])
    mapped = source_pixels(displaced, np.linalg.inv(geometry["to_source"]))
    error = max(1, int(np.ceil(np.linalg.norm(mapped - np.tile(tested, (4, 1)), axis=1).max())))
    return error


def measured_source_shape(shape, evidence):
    """Read the detector's source geometry only for the capture that produced it."""
    if not evidence or not isinstance(shape, dict) or shape.get("capture_evidence") != evidence:
        return None
    try:
        polygon = np.asarray(shape["polygon01"], dtype=float)
        base = np.asarray(shape["base01"], dtype=float)
        center = np.asarray(shape["center01"], dtype=float)
    except (KeyError, TypeError, ValueError, OverflowError):
        return None
    if polygon.shape != (4, 2) or base.shape != (2,) or center.shape != (2,):
        return None
    coordinates = np.concatenate((polygon.ravel(), base, center))
    if not np.isfinite(coordinates).all() or np.any(coordinates < 0) or np.any(coordinates > 1):
        return None
    return polygon, base, center


def evaluate_detection(config, detection, mask, valid, located, geometry, evidence):
    unknown = {"classification": "indeterminate", "reason": "visual_region_detection_geometry_missing"}
    if not isinstance(detection, dict):
        return unknown
    metadata = detection.get("metadata") or {}
    if not isinstance(metadata, dict):
        return unknown
    source_shape = metadata.get("source_shape")
    bbox = detection.get("bbox01")
    try:
        box = np.asarray(bbox, dtype=float)
        if box.shape != (4,) or not np.isfinite(box).all() or np.any(box < 0) or np.any(box > 1):
            return unknown
        left, top, right, bottom = box
        if left >= right or top >= bottom:
            return unknown
        if source_shape:
            shape = measured_source_shape(source_shape, evidence)
            if shape is None:
                return unknown
            polygon, base, center = shape
        else:
            # Unknown transforms must not turn their bounding envelope into a precise contour.
            if geometry["to_source"] != [[1, 0, 0], [0, 1, 0], [0, 0, 1]]:
                return unknown
            polygon = np.array([[left, top], [right, top], [right, bottom], [left, bottom]])
            base, center = [(left+right)/2, bottom], [(left+right)/2, (top+bottom)/2]
        scale = np.asarray(geometry["source_size"]) - 1
        polygon = source_pixels(polygon * scale, np.linalg.inv(geometry["to_source"]))
        anchor = source_pixels(np.asarray([base if config.criterion == "base" else center]) * scale,
                               np.linalg.inv(geometry["to_source"]))[0]
        tested = [anchor] if config.criterion in {"base", "center"} else polygon
        error = local_support_error(tested, located, geometry)
        if error is None:
            return {**unknown, "reason": "visual_region_local_support_missing"}
        width, height = geometry["image_size"]
        # Conservative boundary band; empirical residuals are not a physical accuracy certificate.
        distance_inside = cv2.distanceTransform((mask > 0).astype(np.uint8), cv2.DIST_L2, 5)
        distance_outside = cv2.distanceTransform((mask == 0).astype(np.uint8), cv2.DIST_L2, 5)
        if config.criterion in {"base", "center"}:
            x, y = np.rint(anchor).astype(int)
            if not (0 <= x < width and 0 <= y < height) or valid[y, x] == 0:
                return {**unknown, "reason": "visual_region_detection_unobserved"}
            inside = mask[y, x] > 0
            if (distance_inside if inside else distance_outside)[y, x] <= error:
                return {**unknown, "reason": "visual_region_boundary_uncertain"}
            return {"classification": "inside" if inside else "outside", "reason": "confirmed"}
        if np.any(polygon < 0) or np.any(polygon[:, 0] >= width) or np.any(polygon[:, 1] >= height):
            return {**unknown, "reason": "visual_region_detection_truncated"}
        object_mask = np.zeros_like(mask)
        cv2.fillPoly(object_mask, [np.rint(polygon).astype(np.int32)], 255)
        selected = object_mask > 0
        total = int(selected.sum())
        if not total or np.any(valid[selected] == 0):
            return {**unknown, "reason": "visual_region_detection_unobserved"}
        lower = float(np.count_nonzero(selected & (distance_inside > error)) / total)
        upper = float(np.count_nonzero(selected & (distance_outside <= error)) / total)
        threshold = 1 if config.criterion == "whole" else config.minimum_overlap
        result = "inside" if lower >= threshold else "outside" if upper < threshold else "indeterminate"
        return {"classification": result, "reason": "visual_region_boundary_uncertain" if result == "indeterminate" else "confirmed",
                "overlap_bounds": [lower, upper]}
    except (ValueError, TypeError, KeyError, AttributeError, IndexError, cv2.error, np.linalg.LinAlgError):
        return unknown


def evaluate_mapped_bases(masks, coverage, geometry, located, bases, previous, *,
                          diagnostics=None, support_diagnostics=None, project_fallback=False):
    """Project only the observed bases and their error margins into shared source masks."""
    width, height = geometry["image_size"]
    geometry_matrix(geometry, width, height)
    if (coverage is None or any(mask.shape != coverage.shape for mask in masks)
            or not geometry.get("capture_evidence")
            or located.get("capture_evidence") != geometry["capture_evidence"]):
        raise ValueError("visual_region_unavailable")
    size = coverage.shape[1::-1]
    scale = np.asarray(size) - 1
    inverse = np.linalg.inv(geometry["to_source"])

    def classify(pixel, key=None):
        def unavailable(reason):
            if diagnostics is not None and key is not None:
                diagnostics[key] = reason
            return None

        support = {} if support_diagnostics is not None and key is not None else None
        error = local_support_error([pixel], located, geometry, diagnostics=support)
        if support is not None:
            support_diagnostics[key] = support
        projected = error is None
        if projected:
            # A parked car can hide the very landmarks at its feet. For a
            # confirmed spherical view use the full error envelope, and only
            # accept it wholly inside the configured fallback mask below.
            if not (project_fallback and key is not None and located.get("parking_frame_id")
                    and located.get("status") == "localized" and not located.get("continuity_only")
                    and "rotation_matrix" in located and "homography" not in located
                    and geometry["source_size"] == geometry["image_size"]
                    and np.array_equal(geometry["to_source"], np.eye(3))
                    and located.get("validation_matches", 0) >= 12
                    and .55 <= located.get("inlier_fraction", 0) <= 1
                    and 0 < located.get("analysis_width", 0)
                    and 0 <= located.get("validation_p95_pixels", -1) * width / located["analysis_width"] <= 32):
                return unavailable("local_support_missing")
            error = 32
        if error > 32:
            return unavailable("localization_error_excessive")
        # Bound work and check the entire error band, including holes in coverage.
        offsets = np.arange(-error, error + 1)
        points = np.stack(np.meshgrid(offsets, offsets), axis=-1).reshape(-1, 2) + pixel
        if not observed_pixels(points, geometry).all():
            return unavailable("base_truncated")
        mapped = frame_to_reference(points, located, geometry, size)
        if not reference_mask_points(coverage, mapped).all():
            return unavailable("coverage_missing")
        membership = []
        for mask in masks:
            inside = reference_mask_points(mask, mapped)
            membership.append(True if inside.all() else None if inside.any() else False)
        if projected:
            if not membership or membership[-1] is not True:
                return unavailable("local_support_missing")
            if support is not None:
                support["projection"] = "spherical_fallback"
        normalized = mapped / scale
        center = normalized[len(normalized) // 2]
        result = {"membership": membership, "base": tuple(center), "error_pixels": error}
        if "rotation_matrix" in located and "homography" not in located:
            # The same error band used for area admission bounds the spherical
            # separation from its center, including wrap at the panorama seam.
            rays = _reference_rays(normalized)
            cosine = rays @ rays[len(rays) // 2]
            result["error_radians"] = float(np.arccos(np.clip(cosine.min(), -1, 1)))
        return result

    observations = {}
    for key, point in bases.items():
        pixel = source_pixels(np.asarray([point]) * (np.asarray(geometry["source_size"]) - 1), inverse)[0]
        observations[key] = classify(pixel, key)
    visible = set()
    if previous:
        pixels, valid = reference_to_frame(np.asarray(list(previous.values())) * scale, located, geometry, size)
        for key, pixel, observed in zip(previous, pixels, valid):
            if observed and classify(pixel) is not None:
                visible.add(key)
    return observations, visible
