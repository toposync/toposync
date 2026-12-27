"""Evidence for a stationary body and for a maneuver preceding a controller stop."""

from __future__ import annotations

import math
from dataclasses import dataclass

import cv2
import numpy as np

from ..pipelines.operators import _bbox_iou01
from .panorama_correspondences import track_image_points


@dataclass(slots=True)
class VehicleReference:
    """Crop from a measured box that passed the original fixed-anchor test."""

    size: tuple
    bounds: tuple
    gray: np.ndarray

    @staticmethod
    def _crop(image, bounds):
        left, top, right, bottom = bounds
        crop = image[top:bottom, left:right]
        scale = 320 / max(crop.shape[:2])
        if scale < 1:
            crop = cv2.resize(crop, (max(1, round(crop.shape[1] * scale)),
                                     max(1, round(crop.shape[0] * scale))), interpolation=cv2.INTER_AREA)
        return cv2.cvtColor(crop, cv2.COLOR_BGR2GRAY) if crop.ndim == 3 else crop.copy()

    @classmethod
    def create(cls, image, box):
        height, width = image.shape[:2]
        bounds = tuple(round(value * scale) for value, scale in zip(box, (width, height, width, height)))
        left, top, right, bottom = bounds
        if (min(right - left, bottom - top) < 48 or min(left, top, width - right, height - bottom) <= 0
                or image.dtype != np.uint8 or image.ndim not in (2, 3)
                or (image.ndim == 3 and image.shape[2] != 3)):
            return None
        return cls(image.shape, bounds, cls._crop(image, bounds))

    def stationary(self, image, anchor, box, aspect):
        # An opened hatch can move the top and one side, not the base and both sides.
        side = min(abs(anchor[i] - box[i]) for i in (0, 2))
        if (image is None or image.shape != self.size or image.dtype != np.uint8
                or math.hypot(side * aspect, anchor[3] - box[3]) > .008
                or _bbox_iou01(anchor, box) < .70):
            return False
        height, width = self.gray.shape
        mask = np.zeros_like(self.gray)
        mask[height // 4:height * 7 // 8, width // 6:width * 5 // 6] = 255
        points = cv2.goodFeaturesToTrack(self.gray, maxCorners=80, qualityLevel=.015, minDistance=5, mask=mask)
        if points is None or len(points) < 12:
            return False
        points = points.reshape(-1, 2)
        current = self._crop(image, self.bounds)
        target, valid = track_image_points(self.gray, current, points, .75)
        # Requiring distributed support rejects a single static patch exposed by occlusion.
        still = points[valid & (np.linalg.norm(target - points, axis=1) <= 2.)]
        return (len(still) >= max(12, .6 * len(points))
                and np.ptp(still[:, 0]) >= width / 3 and np.ptp(still[:, 1]) >= height / 5)


@dataclass(frozen=True, slots=True)
class ManeuverEvidence:
    """Carry only a witnessed maneuver, never a frame, permission or elapsed stop time."""

    timestamp: float
    seen: float
    epoch: int
    boxes: dict
    events: dict

    @classmethod
    def capture(cls, stops, pose, timestamp, now):
        epoch = pose.get("motion_epoch")
        if type(epoch) is not int or pose.get("geometry_safe") is not True or pose.get("motion_state") != "stable":
            return None
        events = {}
        boxes = {}
        for key, stop in stops.items():
            track = key[-1]
            boxes[track] = stop.boxes[-1]
            if (not stop.opened and stop.maneuver and stop.occupation.arrival and stop.measured_motion
                    and not stop.prior and not stop.parked_origin and stop.last_packet.payload.get("event_id")):
                events[track] = stop.last_packet.payload["event_id"]
        return cls(timestamp, now, epoch, boxes, events) if events else None

    def matches(self, cars, measurements, pose, timestamp, now, timeout):
        epoch = pose.get("motion_epoch")
        if (type(epoch) is not int or pose.get("geometry_safe") is not True or pose.get("motion_state") != "stable"
                or not 0 < timestamp - self.timestamp <= timeout or not 0 <= now - self.seen <= timeout):
            return {}
        if epoch == self.epoch and pose.get("move_status") == "IDLE":
            reason = "maneuver_after_observation_gap"
        elif epoch == self.epoch + 1 and pose.get("lease_expiry_stop") is True:
            reason = "maneuver_after_expiry_stop"
        else:
            return {}
        resumed = {}
        for track, event in self.events.items():
            if track not in cars or cars[track].payload.get("event_id") != event:
                continue
            box, measured = measurements[track]
            prior = self.boxes[track]
            if not measured or box is None or _bbox_iou01(prior, box) < .70:
                continue
            if (any(_bbox_iou01(box, other) >= .30 for key, other in self.boxes.items() if key != track)
                    or any(other is None or _bbox_iou01(prior, other) >= .30
                           for key, (other, _) in measurements.items() if key != track)):
                continue
            resumed[track] = reason
        return resumed
