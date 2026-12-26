"""A short-lived optical reference for parking history only."""

from __future__ import annotations

from dataclasses import dataclass

import cv2
import numpy as np

from .panorama_correspondences import track_image_points
from .panorama_localization import _gray, fit_frame_rotation


MAXIMUM_RETENTION_SECONDS = 120


@dataclass(frozen=True, slots=True)
class ParkingReference:
    """Always compare to a directly localized raster. Never chain inferred poses."""

    gray: np.ndarray
    points: np.ndarray
    rotation: list
    lens: dict
    residual: float
    origin: dict

    @property
    def published_at(self):
        return self.origin["published_at"]

    @classmethod
    def create(cls, image, located):
        lens = located["lens"]
        if (located.get("status") != "localized" or located.get("continuity_only")
                or image.shape[:2] != (lens["height"], lens["width"])
                or "validation_p95_pixels" not in located or "analysis_width" not in located):
            return None
        gray = _gray(image)
        if gray.shape[1] != located["analysis_width"]:
            return None
        points = cv2.goodFeaturesToTrack(gray, maxCorners=750, qualityLevel=.01, minDistance=12)
        if points is None:
            return None
        return cls(gray, points.reshape(-1, 2), located["rotation_matrix"], lens,
                   located["validation_p95_pixels"], dict(located["capture_evidence"]))

    def measure(self, image, evidence):
        if image.shape[:2] != (self.lens["height"], self.lens["width"]):
            return None
        gray = _gray(image)
        current, valid = track_image_points(self.gray, gray, self.points, .75, large_displacement=True)
        scale = np.array(image.shape[1::-1]) / gray.shape[1::-1]
        fit = fit_frame_rotation((current[valid] + .5) * scale - .5,
                                 (self.points[valid] + .5) * scale - .5, self.lens, self.rotation)
        if fit is None:
            return None
        # Carry both residuals. Relative support cannot approve a region or a guard.
        return {"continuity_only": True, "lens": self.lens, "rotation_matrix": fit["rotation_matrix"],
                "analysis_width": fit["analysis_width"], "capture_evidence": evidence,
                "reference_capture": self.origin, "relative_p95_pixels": fit["validation_p95_pixels"],
                "validation_p95_pixels": self.residual + fit["validation_p95_pixels"]}
