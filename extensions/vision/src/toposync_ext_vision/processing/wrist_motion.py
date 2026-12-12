"""Short-lived native-image evidence for a pose-reported wrist displacement."""

from __future__ import annotations

import math
from dataclasses import dataclass
from typing import NamedTuple

import numpy as np

from toposync.runtime.pipelines.image_geometry import inspection_geometry
from toposync.runtime.pipelines.images import resolve_image_artifact_for_data
from toposync.runtime.pipelines.inspection import frame_reference


class Motion(NamedTuple):
    start: object
    dx: float
    dy: float


@dataclass
class WristPatch:
    pixels: np.ndarray
    origin: tuple[int, int]
    center: tuple[int, int]
    radius: int
    capture: tuple
    motion: Motion


def native_image(packet):
    name, image = resolve_image_artifact_for_data(packet)
    if not isinstance(image, np.ndarray) or image.ndim != 3 or image.shape[2] != 3:
        return None
    height, width = image.shape[:2]
    reference = frame_reference(packet)
    if image.dtype != np.uint8 or not reference:
        return None
    geometry = inspection_geometry(
        packet.artifacts[name].metadata.get("image_geometry"), width, height, reference
    )
    if (
        not geometry
        or geometry["valid_domains"]
        or geometry["source_size"] != [width, height]
        or geometry["source_size"] != packet.payload["vision"].get("pose_source_size")
        or not np.array_equal(geometry["to_source"], np.eye(3))
    ):
        return None
    capture = (
        reference["capture_instance"],
        reference["generation"],
        width,
        height,
        reference["sequence"],
    )
    return image, capture


def _translation(cv2, previous, current, mask):
    points = cv2.goodFeaturesToTrack(previous, 32, 0.01, 3, mask=mask)
    if points is None or len(points) < 3:
        return None
    options = {"winSize": (15, 15), "maxLevel": 2}
    tracked, ok, _ = cv2.calcOpticalFlowPyrLK(previous, current, points, None, **options)
    returned, reverse_ok, _ = cv2.calcOpticalFlowPyrLK(current, previous, tracked, None, **options)
    reliable = (
        ok.ravel().astype(bool)
        & reverse_ok.ravel().astype(bool)
        & (np.linalg.norm((returned - points).reshape(-1, 2), axis=1) <= 1)
    )
    if reliable.sum() < 3:
        return None
    return np.median((tracked - points).reshape(-1, 2)[reliable], axis=0)


def _displacement(cv2, previous, image):
    x, y = previous.origin
    h, w = previous.pixels.shape
    current = cv2.cvtColor(image[y : y + h, x : x + w], cv2.COLOR_BGR2GRAY)
    mask = np.zeros((h, w), np.uint8)
    center = previous.center
    radius = previous.radius
    cv2.circle(mask, center, radius, 255, -1)
    wrist = _translation(cv2, previous.pixels, current, mask)
    if wrist is None:
        return None
    # Texture from the stationary background can surround an untextured wrist.
    # Motion within the one-pixel tracking tolerance of its surroundings is ambiguous.
    cv2.circle(mask, center, 3 * radius, 255, -1)
    cv2.circle(mask, center, 2 * radius, 0, -1)
    surroundings = _translation(cv2, previous.pixels, current, mask)
    if surroundings is None or np.linalg.norm(wrist - surroundings) <= 1:
        return None
    return wrist


def wrist_patches(source, points, previous):
    try:
        import cv2
    except ImportError:
        return {}
    image, capture = source
    height, width = image.shape[:2]
    torso = (
        np.subtract(points["left_shoulder"], points["left_hip"])
        + np.subtract(points["right_shoulder"], points["right_hip"])
    ) / 2
    scale = math.hypot(*torso)
    if scale < 4:
        return {}
    # At most 241 x 241 bytes per wrist at native resolution. Rescaling this
    # area can make rapid movements of large hands match the wrong features.
    radius = min(40, max(4, round(scale / 8)))
    margin = min(120, 5 * radius)
    patches = {}
    for side in ("left", "right"):
        if not all(f"{side}_{joint}" in points for joint in ("wrist", "elbow", "shoulder")):
            continue
        x, y = map(round, points[f"{side}_wrist"])
        left, top = max(0, x - margin), max(0, y - margin)
        previous_patch = previous.get(side)
        motion = Motion(object(), 0.0, 0.0)
        try:
            if (
                previous_patch
                and previous_patch.capture[:-1] == capture[:-1]
                and previous_patch.capture[-1] < capture[-1]
            ):
                shift = _displacement(cv2, previous_patch, image)
                if shift is not None:
                    old = previous_patch.motion
                    motion = Motion(old.start, old.dx + float(shift[0]), old.dy + float(shift[1]))
            pixels = cv2.cvtColor(
                image[top : min(height, y + margin + 1), left : min(width, x + margin + 1)],
                cv2.COLOR_BGR2GRAY,
            )
        except cv2.error:
            continue
        patches[side] = WristPatch(
            pixels, (left, top), (x - left, y - top), radius, capture, motion
        )
    return patches
