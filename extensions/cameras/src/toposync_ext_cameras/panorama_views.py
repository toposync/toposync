"""Recognize a fixed view across lighting changes, independently of motor control."""

from __future__ import annotations

from dataclasses import dataclass
from functools import partial
import hashlib
from pathlib import Path

import cv2
import numpy as np

from .panorama_capture import PanoramaCaptureError
from .panorama_navigation import MAXIMUM_LIVE_CENTER_ERROR_PIXELS
from .panorama_scan import _finite_homography, _frame_features as _extract_features, _match_features, _return_confirmed, _write_image
from .processing.panorama_correspondences import frame_transform_metrics


# Clocks and captions remain fixed on the screen during a small PTZ change.
# Exclude their bands before matching. Keep the original coordinates, support
# requirements and displacement grid, including the edges of the frame.
_frame_features = partial(_extract_features, overlay_margin=.06)


@dataclass(frozen=True, slots=True)
class ViewAlignment:
    confirmed: bool
    displacement: float | None
    used_alternate: bool = False


def _aligned(result: dict) -> bool:
    return _return_confirmed(result, MAXIMUM_LIVE_CENTER_ERROR_PIXELS)


class ViewReference:
    """One optical source, one fixed origin and optionally one reviewed lighting variant."""

    def __init__(self, reference: np.ndarray, *, alternate: np.ndarray | None = None):
        self.shape = reference.shape
        self._origin = _frame_features(reference)
        self._alternate = None
        self._registration = None
        if alternate is not None:
            self._register(alternate)

    def _register(self, alternate):
        if alternate.shape != self.shape:
            raise ValueError("view_dimensions_changed")
        candidate = _frame_features(alternate)
        registration = _match_features(self._origin, candidate)
        matrix = _finite_homography(registration.get("homography"))
        if not _aligned(registration) or matrix is None:
            raise ValueError("alternate_view_unconfirmed")
        self._alternate = candidate
        self._registration = matrix

    def compare(self, image: np.ndarray, *, load_alternate=None) -> ViewAlignment:
        if image.shape != self.shape:
            return ViewAlignment(False, None)
        current = _frame_features(image)
        direct = _match_features(self._origin, current)
        # Lack of scene support can depend on lighting. A measured change of
        # position or invalid geometry must never be overridden by another view.
        if (direct.get("verified") or direct.get("code") not in
                {"insufficient_correspondences", "correspondences_not_distributed"}):
            return ViewAlignment(_aligned(direct), direct.get("displacement"))
        if self._alternate is None and load_alternate:
            alternate = load_alternate()
            if alternate is not None:
                self._register(alternate)
        if self._alternate is None:
            return ViewAlignment(False, direct.get("displacement"))
        local = _match_features(self._alternate, current)
        matrix = _finite_homography(local.get("homography"))
        if not _aligned(local) or matrix is None:
            return ViewAlignment(False, None, True)
        # Apply the original error budget once. Two individually acceptable
        # shifts can otherwise add up to a position outside the guard.
        combined = frame_transform_metrics(matrix @ self._registration, current.shape[::-1])
        return ViewAlignment(_aligned(combined), combined.get("displacement"), True)


class GuardViews:
    """Two fixed references, with at most one directly registered pair under different lighting."""

    def __init__(self, directory: Path):
        self.directory = directory

    def save(self, wide, zoom, *, alternate=False):
        self.directory.mkdir(exist_ok=True, parents=True, mode=0o700)
        prefix = "alternate-" if alternate else ""
        return {name: _write_image(self.directory / (prefix + name + ".jpg"), image,
                                   maximum_bytes=16 * 1024 * 1024)
                for name, image in (("wide", wide), ("zoom", zoom))}

    def _read(self, name, expected):
        try:
            data = (self.directory / (name + ".jpg")).read_bytes()
        except OSError:
            return None
        if hashlib.sha256(data).hexdigest() != expected:
            return None
        return cv2.imdecode(np.frombuffer(data, dtype=np.uint8), cv2.IMREAD_COLOR)

    def original(self, name, originals):
        image = self._read(name, originals.get(name))
        if image is None:
            raise PanoramaCaptureError("optical_guard_changed")
        return image

    def check(self, wide, zoom, *, originals, alternate=None):
        differences = []
        used = False
        for name, image in (("wide", wide), ("zoom", zoom)):
            saved = self.original(name, originals)
            if saved.shape != image.shape:
                raise PanoramaCaptureError("optical_guard_changed")
            alignment = ViewReference(saved).compare(
                image, load_alternate=lambda key=name: self._read("alternate-" + key, (alternate or {}).get(key)))
            if not alignment.confirmed:
                raise PanoramaCaptureError("optical_guard_changed")
            used |= alignment.used_alternate
            differences.append(abs(sum(cv2.mean(saved)[:3]) - sum(cv2.mean(image)[:3])) / 3)
        return dict(used_alternate=used, brightness_difference=min(differences))

    def review(self, wide, zoom, *, observation, previous):
        """Only after a supervised round trip confirmed in both lenses."""
        difference = observation["brightness_difference"]
        if observation["used_alternate"] or difference <= (previous or {}).get("brightness_difference", 0.):
            return None
        return dict(self.save(wide, zoom, alternate=True), brightness_difference=difference)
