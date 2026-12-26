"""Frame-bound extent and optical directions shared by mapped and source-only events."""

from __future__ import annotations

from dataclasses import dataclass

import numpy as np

from toposync.runtime.pipelines.image_geometry import source_pixels

from .panorama_mapping import image_pixel_to_ray


def same_orientation(first, second) -> bool:
    """Compare against a fixed orientation so gradual drift cannot accumulate."""
    return bool(np.linalg.norm(np.asarray(second) - np.asarray(first)) <= .012)


@dataclass(frozen=True)
class SourceBox:
    bbox01: tuple[float, float, float, float]
    boundary_contact: bool
    pixels: np.ndarray

    def evidence(self, geometry, camera_id, source_id, capture):
        width, height = geometry["source_size"]
        return {
            "camera_id": camera_id, "source_id": source_id,
            "capture_instance": capture["capture_instance"], "generation": capture["generation"],
            "sequence": capture["sequence"], "published_at": float(capture["published_at"]),
            "source_width": width, "source_height": height,
            "bbox01": list(self.bbox01), "boundary_contact": self.boundary_contact,
        }

    def rays(self, geometry, located):
        lens = located["lens"]
        rotation = located["rotation_matrix"]
        if rotation is None or [lens["width"], lens["height"]] != geometry["source_size"]:
            raise ValueError("panorama_source_geometry_changed")
        # Keep the projected centre and actual corners, not the enclosing rectangle.
        return tuple(image_pixel_to_ray(*pixel, lens, rotation_matrix=rotation) for pixel in self.pixels)


def source_box(geometry, bbox) -> SourceBox:
    """Project one box through all valid domains, without clipping missing extent."""
    width, height = geometry["image_size"]
    x1, y1, x2, y2 = bbox
    if not (0 <= x1 < x2 <= 1 and 0 <= y1 < y2 <= 1):
        raise ValueError("invalid_observed_box")
    corners = np.array([[x1, y1], [x2, y1], [x2, y2], [x1, y2]]) * [width - 1, height - 1]
    center = np.array([(x1 + x2) / 2, (y1 + y2) / 2]) * [width - 1, height - 1]
    boundary_contact = min(x1, y1, 1 - x2, 1 - y2) <= 1e-6
    domains = [*geometry.get("valid_domains", ()),
               {"size": geometry["source_size"], "matrix": geometry["to_source"]}]
    for domain in domains:
        matrix = np.asarray(domain["matrix"])
        denominators = np.column_stack((corners, np.ones(4))) @ matrix[2]
        if not (np.all(denominators > 1e-8) or np.all(denominators < -1e-8)):
            raise ValueError("projective_support_missing")
        pixels = source_pixels([center, *corners], matrix)
        normalized = pixels[1:] / (np.asarray(domain["size"]) - 1)
        if np.any(normalized < -1e-6) or np.any(normalized > 1 + 1e-6):
            raise ValueError("projective_support_missing")
        boundary_contact |= bool(np.any(normalized <= 1e-6) or np.any(normalized >= 1 - 1e-6))
    normalized = np.clip(normalized, 0, 1)  # Numerical boundary tolerance only.
    lower, upper = normalized.min(axis=0), normalized.max(axis=0)
    return SourceBox(tuple(map(float, (*lower, *upper))), boundary_contact, pixels)
