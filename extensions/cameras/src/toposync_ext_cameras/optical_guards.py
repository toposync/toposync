"""Recognize a sustained change of view without changing the approved guard."""

from __future__ import annotations

import time
from copy import deepcopy
from dataclasses import dataclass

from .panorama_capture import PanoramaCaptureError
from .panorama_navigation import MAXIMUM_LIVE_CENTER_ERROR_PIXELS, VisualNavigator, localized_axis_measurement
from .panorama_optical_decision import MAXIMUM_OBSERVATION_AGE
from .processing.optical_framing import same_orientation
from .processing.panorama_mapping import _rotation_basis

STABILITY_SECONDS = 120.


@dataclass(frozen=True)
class ObservedView:
    """No pixels, detector boxes or ownership guesses survive in the stability window."""

    reference: dict
    continuity: tuple
    sequence: int
    started: tuple[float, float]
    latest: tuple[float, float]
    timeout: float
    anchor: list
    pose: dict
    ray: tuple
    epoch: int

    @classmethod
    def observe(cls, previous, *, reference, located, continuity_id, timeout):
        capture = located["capture_evidence"]
        epoch = located["motion_epoch"]
        continuity = (continuity_id, epoch, capture["capture_instance"], capture["generation"])
        sequence = capture["sequence"]
        timeout = min(timeout, MAXIMUM_OBSERVATION_AGE)
        latest = time.monotonic(), capture["published_at"]
        if not 0 <= time.time() - latest[1] < timeout:
            return None
        # Validate the current image independently. A localization veto says
        # nothing about whether the camera moved or who commanded it.
        lens = located["lens"]
        rotation = located["rotation_matrix"]
        ray = tuple(map(float, _rotation_basis(rotation)[:, 2]))
        if not localized_axis_measurement(ray, lens, located):
            return None
        pose = {key: deepcopy(located[key]) for key in (
            "rotation_matrix", "lens", "analysis_width", "validation_matches",
            "validation_p95_pixels", "inlier_fraction")}
        anchor, started = pose["rotation_matrix"], latest
        if (previous and previous.reference == reference and previous.continuity == continuity
                and previous.pose["lens"] == lens and previous.timeout == timeout):
            if sequence == previous.sequence and latest[1] == previous.latest[1]:
                # Multiple consumers may encounter the same capture. Re-reading
                # it cannot extend its freshness or contribute any observed time.
                return previous if previous.pose == pose else None
            if (sequence > previous.sequence and same_orientation(previous.anchor, rotation)
                    and all(0 < new - old < timeout for new, old in zip(latest, previous.latest))):
                anchor, started = previous.anchor, previous.started
        return cls(reference, continuity, sequence, started, latest, timeout, anchor, pose, ray, epoch)

    def fresh(self, reference):
        return (reference == self.reference and 0 <= time.monotonic() - self.latest[0] < self.timeout
                and 0 <= time.time() - self.latest[1] < self.timeout)

    @property
    def stable_seconds(self):
        return min(end - start for end, start in zip(self.latest, self.started))

    def confirms(self, reference, guard_ray, epoch, frame):
        """Reuse observed stability only for the same decoder, epoch and guard."""
        from .processing.panorama_localization import frame_identity

        current = frame_identity(frame.get("capture_evidence"))
        if (not self.fresh(reference) or self.epoch != epoch or self.stable_seconds < .8
                or not current or current[:2] != self.continuity[2:] or current[2] < self.sequence
                or not 0 <= time.monotonic() - frame.get("received_monotonic", 0.) < self.timeout):
            return False
        for rotation in (self.anchor, self.pose["rotation_matrix"]):
            position = localized_axis_measurement(guard_ray, self.pose["lens"], {**self.pose, "rotation_matrix": rotation})
            if not position or position["center_error_pixels"] > MAXIMUM_LIVE_CENTER_ERROR_PIXELS:
                return False
        return True

    def temporary_guard(self, reference, guard_ray):
        """Return an unqualified candidate, never a command or a new return authorization."""
        if not self.fresh(reference):
            return None
        try:
            approved = VisualNavigator._reference_target(guard_ray)
        except (ValueError, TypeError, OverflowError, PanoramaCaptureError):
            return None
        # The current axis passed the localization gates in observe(). A valid
        # approved direction may now project completely outside this image.
        for rotation in (self.anchor, self.pose["rotation_matrix"]):
            position = localized_axis_measurement(approved, self.pose["lens"], {**self.pose, "rotation_matrix": rotation})
            if position and position["center_error_pixels"] <= MAXIMUM_LIVE_CENTER_ERROR_PIXELS:
                return None
        seconds = self.stable_seconds
        ready = seconds >= STABILITY_SECONDS
        return {"status": "ready" if ready else "settling", "seconds": min(STABILITY_SECONDS, seconds),
                "origin": "unknown", "ray": self.ray if ready else None, "epoch": self.epoch if ready else None}
