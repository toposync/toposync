"""Stationary car correspondence in a source panorama, independent of area admission."""

from __future__ import annotations

from dataclasses import dataclass
import math

import cv2
import numpy as np

from .panorama_localization import frame_identity
from .panorama_mapping import ray_to_image_pixel
from .visual_region import measured_source_shape, source_rays


@dataclass(frozen=True, slots=True)
class ParkingFootprint:
    """Directions on the unit sphere avoid a seam at the edge of a panorama."""

    base: tuple[float, float, float]
    width: float
    height: float
    error: float
    reference: tuple[str, int, int]
    relative_error: float
    direct: bool

    def comparison(self, other):
        if other is None:
            return False
        # Compare at the scale of the smaller detection. An uncertain neighbour
        # participates in ambiguity checks but cannot be accepted by itself.
        distance = math.dist(self.base, other.base)
        width = min(self.width, other.width)
        height = min(self.height, other.height)
        # In the very same reference raster the unknown global rotation
        # cancels. Only the two measured image-to-reference fits contribute.
        shared = self.reference == other.reference
        uncertainty = (self.relative_error + other.relative_error if shared else self.error + other.error)
        if distance > min(width, height) / 4 + uncertainty:
            return False
        if (distance > min(width, height) / 4 or distance + uncertainty > min(width, height) / 2
                or width < .7 * max(self.width, other.width)
                or height < .7 * max(self.height, other.height)):
            return None
        return True

    def in_view(self, located):
        try:
            return ray_to_image_pixel(self.base, located["lens"], rotation_matrix=located["rotation_matrix"]) is not None
        except (KeyError, ValueError, TypeError, cv2.error):
            return False


def vehicle_shape(packet):
    tracks = (packet.payload.get("vision") or {}).get("tracks") or []
    metadata = (tracks[0].get("metadata") or {}) if tracks else {}
    if "source_shape" not in metadata:
        return None, False
    return measured_source_shape(metadata["source_shape"], packet.payload.get("capture_evidence")), True


def parking_footprints(cars, bases, geometry, located):
    """Only use measured boxes from this capture. Never infer an area or a motor target here."""
    if ("homography" in located or not geometry.get("capture_evidence")
            or located.get("capture_evidence") != geometry["capture_evidence"]):
        return {}
    result = {}
    try:
        lens = located["lens"]
        width, height = geometry["source_size"]
        if [lens["width"], lens["height"]] != [width, height]:
            return {}
        relative = located.get("continuity_only")
        reference = frame_identity(located["reference_capture"] if relative else located["capture_evidence"])
        scale = width / float(located["analysis_width"])
        residual = float(located["validation_p95_pixels"]) * scale
        registration = float(located["relative_p95_pixels"]) * scale if relative else 0
        if not reference or not math.isfinite(residual) or not 0 <= registration <= residual:
            return {}
        for key in bases:
            packet = cars[key]
            shape, _ = vehicle_shape(packet)
            if shape is None or packet.payload.get("capture_evidence") != geometry["capture_evidence"]:
                continue
            polygon, base, _ = shape
            if polygon.min() <= .001 or polygon.max() >= .999:
                continue
            pixels = np.vstack((base, polygon)) * [width - 1, height - 1]
            # Measure the pose residual in the same local angular coordinates as the box.
            radius = max(1., residual)
            offsets = radius * np.array([[1, 0], [-1, 0], [0, 1], [0, -1]])
            rays = source_rays(np.vstack((pixels, pixels[0] + offsets)), located)
            rays /= np.linalg.norm(rays, axis=1, keepdims=True)
            if not np.isfinite(rays).all():
                continue
            edges = np.linalg.norm(rays[1:5] - np.roll(rays[1:5], 1, axis=0), axis=1)
            error = float(np.linalg.norm(rays[5:] - rays[0], axis=1).max())
            if edges.min() > 0:
                result[key] = ParkingFootprint(
                    tuple(map(float, rays[0])), float(min(edges[1::2])), float(min(edges[::2])),
                    error, reference, error * max(1., registration) / radius, not relative,
                )
    except (KeyError, TypeError, ValueError, ZeroDivisionError, cv2.error, np.linalg.LinAlgError):
        return {}
    return result
