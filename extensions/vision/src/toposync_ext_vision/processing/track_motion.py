"""Short, capture-bound motion evidence. Never update from a tracker prediction."""

from __future__ import annotations

import math
from collections import deque
from dataclasses import dataclass, field, replace
from statistics import median

from toposync.runtime.pipelines.packet_contract import resolve_frame_freshness
from toposync_ext_cameras.processing.mapped_detection import mapped_detection


# These bounds limit the local estimate, not the dwell configured by the event.
MAX_GAP_SECONDS = 1.25
MIN_STABLE_SECONDS = 0.375
WORLD_JITTER_M = 0.035


def _vector(a, b):
    return (b[1][0] - a[1][0], b[1][1] - a[1][1])


def _velocity(samples):
    # Median pair slope limits the influence of an isolated bad support point.
    slopes = [
        (dx / (b[0] - a[0]), dy / (b[0] - a[0]))
        for i, a in enumerate(samples)
        for b in samples[i + 1 :]
        for dx, dy in [_vector(a, b)]
    ]
    return tuple(median(axis) for axis in zip(*slopes))


@dataclass
class TrackMotion:
    samples: deque = field(default_factory=lambda: deque(maxlen=128))
    scope: tuple = ()
    stable_since: float | None = None
    last_progress: float | None = None
    summary: dict = field(default_factory=dict)

    def observe(self, packet, reference, image_point):
        payload = packet.payload
        capture = payload.get("capture_evidence") or {}
        media = payload.get("media") or {}
        source = payload.get("source") or {}
        mapping = payload.get("mapping") or {}
        pose = payload.get("pan_tilt_zoom_state") or {}
        track = payload["vision"]["tracks"][0]
        if any(not isinstance(item, dict) for item in (media, source, mapping, pose)):
            self.samples.clear()
            self.stable_since = self.last_progress = None
            self.summary = dict(reference=reference, state="unknown", reason="invalid_observation")
            return
        clock = "media" if "ts" in media else "frame"
        now = media.get("ts", payload.get("frame_ts"))
        result = self.summary = dict(
            reference=reference, state="unknown", reason="insufficient_evidence"
        )

        def invalidate(reason):
            self.samples.clear()
            self.stable_since = self.last_progress = None
            result["reason"] = reason

        age = resolve_frame_freshness(packet).age_seconds
        if (
            type(now) not in (float, int)
            or not math.isfinite(now)
            or age is None
            or age > MAX_GAP_SECONDS
            or packet.metadata.get("ptz_geometry_safe") is False
            or (track.get("metadata") or {}).get("observation_state") != "detection_associated"
        ):
            return invalidate("invalid_observation")

        if reference == "world":
            if clock == "frame":
                packet = replace(packet, payload={**payload, "media": {**media, "ts": now}})
            measurement = mapped_detection(packet, mapping.get("composition_id"))
            if not measurement or not mapping.get("composition_id"):
                return invalidate("invalid_projection")
            point = (measurement.x, measurement.z)
            height = 1.0
            result["support_radius_m"] = measurement.radius
        else:
            if (
                image_point is None
                or mapping.get("move_status") == "moving"
                or (
                    (pose or packet.metadata.get("ptz_view_requires_qualification"))
                    and (
                        pose.get("geometry_safe") is not True
                        or pose.get("motion_state") != "stable"
                        or type(pose.get("motion_epoch")) is not int
                    )
                )
            ):
                return invalidate("unqualified_image")
            point, height = image_point["image_point"]
            if height < 16:
                return invalidate("insufficient_resolution")

        scope = (
            clock,
            image_point and image_point.get("source_size"),
            source.get("clock_domain"),
            source.get("source_id"),
            payload.get("camera_id"),
            capture["capture_instance"],
            capture["generation"],
            track["tracklet_id"],
            track["label"],
            pose.get("motion_epoch"),
            mapping.get("composition_id"),
            mapping.get("calibrated_view_id"),
            mapping.get("panorama_revision"),
            mapping.get("map_revision"),
            mapping.get("motion_epoch"),
            mapping.get("calibration_revision"),
            mapping.get("projection_model"),
        )
        result.update(
            observed_at=now,
            subject_id=payload["subject"]["id"],
            tracklet_id=track["tracklet_id"],
            source_stream_id=payload["source_stream_id"],
            camera_id=payload.get("camera_id"),
            capture_instance=capture["capture_instance"],
            generation=capture["generation"],
            sequence=capture["sequence"],
        )
        if scope != self.scope:
            invalidate("new_reference")
            self.scope = scope
        history = self.samples
        if history:
            dt = now - history[-1][0]
            if dt <= 0:
                return invalidate("non_increasing_time")
            recent = list(history)[-8:]
            intervals = [b[0] - a[0] for a, b in zip(recent, recent[1:])]
            if dt > min(MAX_GAP_SECONDS, 2.5 * median(intervals) if intervals else MAX_GAP_SECONDS):
                invalidate("observation_gap")
        history.append((now, point, height))
        while now - history[0][0] > 3.0:
            history.popleft()
        if len(history) < 2:
            return

        recent = list(history)[-9:]
        scale = median(s[2] for s in recent)
        if reference == "image" and abs(height - scale) > 0.2 * scale:
            return invalidate("scale_changed")
        # Temporal jitter is distinct from absolute calibration error.
        noise = WORLD_JITTER_M if reference == "world" else max(2.0, 0.045 * scale)
        previous = recent[-2]
        step = math.dist(point, previous[1])
        if reference == "world" and len(recent) >= 5:
            half = (len(recent) - 1) // 2
            segment = recent[-2 * half - 1 :]
            v0, v1 = _velocity(segment[: half + 1]), _velocity(segment[half:])
            elapsed = (now - segment[0][0]) / 2
            if math.dist(v1, v0) * elapsed > 2 * noise:
                result["acceleration_mps2"] = math.dist(v1, v0) / elapsed

        # Require progress over two separate intervals. A single jump, a return
        # or an alternating error cannot by itself constitute an arrival.
        progress = [sample for sample in history if now - sample[0] <= MAX_GAP_SECONDS]
        # At high frame rates keep a time baseline instead of treating tiny
        # per-frame displacements as evidence of rest.
        if len(progress) > 9:
            progress = [progress[round(i * (len(progress) - 1) / 8)] for i in range(9)]
        if len(progress) < 3:
            progress = recent[-3:]
        moving = False
        for count in range(3, len(progress) + 1, 2):
            a, b = progress[-count], progress[-(count // 2 + 1)]
            first, second = _vector(a, b), _vector(b, progress[-1])
            distance = math.dist(point, a[1])
            if (
                min(math.hypot(*first), math.hypot(*second)) <= noise / 4
                or sum(x * y for x, y in zip(first, second)) <= 0
            ):
                continue
            # A short but consistent drift can be resolved below the jitter
            # envelope. Require it to continue in the last interval as well.
            last = _vector(previous, recent[-1])
            if sum(x * y for x, y in zip(last, second)) <= 0:
                continue
            if distance > 2 * noise:
                moving = True
                break
            if reference == "world" and now - a[0] >= MIN_STABLE_SECONDS and distance > noise / 2:
                path = sum(
                    math.dist(x[1], y[1]) for x, y in zip(progress[-count:], progress[-count + 1 :])
                )
                if distance >= 0.95 * path:
                    moving = True
                    break
        if moving:
            self.last_progress = now
            self.stable_since = None
            result.update(state="moving", reason="progress")
        elif step > 2 * noise:
            self.stable_since = None
            result.update(reason="excursion")
        else:
            if self.stable_since is None:
                self.stable_since = previous[0]
            stable = [s for s in recent if s[0] >= self.stable_since]
            if len(stable) >= 3 and now - self.stable_since >= MIN_STABLE_SECONDS:
                result.update(state="stopped", reason="stable")
            else:
                result.update(state="possible_stop", reason="first_stable_interval")
            result["stable_since"] = self.stable_since
        if self.last_progress is not None:
            result["last_progress_at"] = self.last_progress
        if reference == "world" and (moving or self.stable_since is not None):
            result["speed_mps"] = math.hypot(*_velocity(recent if moving else stable))
