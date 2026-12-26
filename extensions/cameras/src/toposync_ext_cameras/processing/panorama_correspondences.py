"""Image-space qualification shared by reconstruction and live localization."""
from __future__ import annotations

import numpy as np
import cv2

DISTRIBUTED_CONNECTION_MINIMUM_INLIERS = 24


def track_image_points(previous: np.ndarray, current: np.ndarray, points: np.ndarray,
                       maximum_error: float, *, large_displacement: bool = False) -> tuple[np.ndarray, np.ndarray]:
    """Bidirectional image measurements; never infer missing point positions."""
    source = np.asarray(points, np.float32).reshape(-1, 2)
    invalid = np.zeros(len(source), dtype=bool)
    if not len(source) or previous.shape != current.shape:
        return source.copy(), invalid
    level = 4 if large_displacement else 3
    # Temporal flow needs local context; wide-baseline anchors retain their coarse search.
    while not large_displacement and level and min(previous.shape[:2]) / 2**level < 2 * 21:
        level -= 1
    parameters = dict(winSize=(21, 21), maxLevel=level,
                      criteria=(cv2.TERM_CRITERIA_EPS | cv2.TERM_CRITERIA_COUNT, 30, 0.01))
    following, status, _ = cv2.calcOpticalFlowPyrLK(
        previous, current, source.reshape(-1, 1, 2), None, **parameters)
    if following is None or status is None:
        return source.copy(), invalid
    returning, back_status, _ = cv2.calcOpticalFlowPyrLK(
        current, previous, following, None, **parameters)
    if returning is None or back_status is None:
        return source.copy(), invalid
    target = following.reshape(-1, 2)
    height, width = previous.shape
    valid = (status.ravel().astype(bool) & back_status.ravel().astype(bool)
             & (np.linalg.norm(returning.reshape(-1, 2) - source, axis=1) <= maximum_error)
             & np.isfinite(target).all(axis=1)
             & (target[:, 0] >= 0) & (target[:, 0] < width)
             & (target[:, 1] >= 0) & (target[:, 1] < height))
    return target, valid


def stationary_overlay_points(first: np.ndarray, second: np.ndarray) -> np.ndarray:
    """Find screen-fixed features contradicted by nearby, coherently moving scene.

    Coordinates use the shared 960-pixel analysis scale. Neither a stationary
    camera nor a point near a rotation axis is sufficient evidence of an overlay.
    This test precedes pose estimation and never examines validation residuals.
    """
    vectors = second - first
    displacement = np.linalg.norm(vectors, axis=1)
    excluded = np.zeros(len(first), dtype=bool)
    if len(first) < 12 or np.median(displacement) <= 12:
        return excluded
    moving = np.flatnonzero(displacement > 12)
    for index in np.flatnonzero(displacement < 1.25):
        distances = np.linalg.norm(first[moving] - first[index], axis=1)
        neighbours = moving[np.argsort(distances, kind="stable")[:8]]
        neighbours = neighbours[np.linalg.norm(first[neighbours] - first[index], axis=1) < 240]
        if len(neighbours) < 6:
            continue
        local = vectors[neighbours]
        predicted = np.median(local, axis=0)
        magnitude = np.linalg.norm(predicted)
        excluded[index] = magnitude > 12 and np.percentile(
            np.linalg.norm(local - predicted, axis=1), 75
        ) < magnitude * 0.4
    return excluded


def deterministic_homography(
    source: np.ndarray, target: np.ndarray
) -> tuple[np.ndarray | None, np.ndarray | None]:
    """Estimate one reproducible robust model for identical correspondence input."""
    parameters = cv2.UsacParams()
    parameters.confidence = 0.999
    parameters.maxIterations = 10_000
    parameters.threshold = 2.5
    parameters.isParallel = False
    parameters.randomGeneratorState = 0
    parameters.sampler = cv2.SAMPLING_UNIFORM
    parameters.score = cv2.SCORE_METHOD_RANSAC
    parameters.loMethod = cv2.LOCAL_OPTIM_INNER_LO
    return cv2.findHomography(source, target, parameters)


def match_frame_correspondences(
    source: np.ndarray, target: np.ndarray, size: tuple[int, int], *,
    minimum_inliers: int, minimum_occupied_cells: int, minimum_hull_fraction: float,
    localized_command_support: bool = False,
    source_features: int | None = None, target_features: int | None = None,
) -> dict:
    """Keep the same spatial gates and displacement metric across feature proposals."""
    width, height = size
    source, target = np.asarray(source, np.float32), np.asarray(target, np.float32)
    if (source.ndim != 2 or source.shape[1:] != (2,) or source.shape != target.shape
            or not np.isfinite(source).all() or not np.isfinite(target).all()
            or width <= 0 or height <= 0):
        return {"verified": False, "code": "invalid_correspondences"}
    if len(source) < minimum_inliers:
        return {"verified": False, "code": "insufficient_correspondences"}
    source_features = len(source) if source_features is None else source_features
    target_features = len(target) if target_features is None else target_features
    candidates = []
    for candidate in range(3):
        if len(source) < minimum_inliers:
            return {
                "verified": False,
                "code": "correspondences_not_distributed",
                "model_candidates": candidates,
            }
        homography, inliers = deterministic_homography(source, target)
        if homography is None or inliers is None or not np.isfinite(homography).all():
            return {
                "verified": False,
                "code": "correspondence_model_failed",
                "model_candidates": candidates,
            }
        inlier_mask = inliers.ravel().astype(bool)
        support = source[inlier_mask]
        cells = {(min(3, int(x * 4 / width)), min(2, int(y * 3 / height))) for x, y in support}
        supported_area = float(cv2.contourArea(cv2.convexHull(support))) if len(support) >= 3 else 0
        candidates.append(
            {
                "inliers": len(support),
                "occupied_cells": len(cells),
                "hull_fraction": supported_area / (width * height),
            }
        )
        if (
            len(support) >= minimum_inliers
            and len(cells) >= minimum_occupied_cells
            and supported_area >= width * height * minimum_hull_fraction
        ):
            # USAC selects the robust consensus; an ordinary least-squares fit
            # over that fixed inlier set removes seed-dependent model jitter
            # and gives static scenes a near-identity transform.
            refined, _ = cv2.findHomography(
                source[inlier_mask], target[inlier_mask], method=0
            )
            if refined is not None and np.isfinite(refined).all():
                homography = refined
            break
        # A distorted lens can produce a larger, spatially localized consensus
        # than the useful background. Remove only a spatially rejected consensus
        # and try at most two more candidates, retaining every original gate.
        source, target = source[~inlier_mask], target[~inlier_mask]
    else:
        return {
            "verified": False,
            "code": "correspondences_not_distributed",
            "model_candidates": candidates,
        }
    geometry = frame_transform_metrics(homography, (width, height))
    if not geometry["verified"]:
        return geometry
    return {
        **geometry,
        "support_scope": (
            "localized_command_transition"
            if localized_command_support
            else "distributed_scene"
        ),
        "source_features": source_features,
        "target_features": target_features,
        "inliers": len(support),
        "model_candidates": candidates,
    }


def frame_transform_metrics(homography: np.ndarray, size: tuple[int, int]) -> dict:
    """Measure a supported transform in the original analysis grid."""
    width, height = size
    if not np.isfinite(homography).all():
        return {"verified": False, "code": "correspondence_model_failed"}
    corners = np.float32([[0, 0], [width - 1, 0], [width - 1, height - 1], [0, height - 1]])
    transformed = cv2.perspectiveTransform(corners[None], homography)[0]
    if not np.isfinite(transformed).all() or not cv2.isContourConvex(transformed):
        return {"verified": False, "code": "correspondence_model_folded"}
    # OpenCV's convex intersection can lose most of an otherwise identical
    # polygon when floating-point homography noise puts one corner a few
    # femtopixels outside the frame. Snap only numerical boundary residue; real
    # out-of-frame geometry remains untouched.
    for coordinate, maximum in ((0, width - 1), (1, height - 1)):
        values = transformed[:, coordinate]
        values[np.abs(values) <= 1e-3] = 0
        values[np.abs(values - maximum) <= 1e-3] = maximum
    intersection, _ = cv2.intersectConvexConvex(corners, transformed)
    grid = np.float32([[width * x, height * y] for y in (0.2, 0.5, 0.8) for x in (0.2, 0.5, 0.8)])
    displaced = cv2.perspectiveTransform(grid[None], homography)[0] - grid
    return {
        "verified": True,
        "analysis_size": [width, height],
        "overlap": float(np.clip(intersection / (width * height), 0, 1)),
        "shift_x": float(np.median(displaced[:, 0])),
        "shift_y": float(np.median(displaced[:, 1])),
        "displacement": float(np.percentile(np.linalg.norm(displaced, axis=1), 95)),
        "homography": homography.tolist(),
    }
