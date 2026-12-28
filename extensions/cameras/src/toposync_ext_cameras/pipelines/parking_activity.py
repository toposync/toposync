"""Select one supported parking event from the complete, unthrottled tracking frame."""

from __future__ import annotations

import math
import time
import uuid
from dataclasses import replace

import numpy as np
from fastapi import HTTPException
from pydantic import BaseModel, ConfigDict, Field, model_validator

from toposync.runtime.pipelines.execution import TransformOperatorRuntime
from toposync.runtime.pipelines.images import resolve_image_artifact_for_data
from toposync.runtime.pipelines.packet_contract import resolve_frame_freshness, resolve_source_device_id, resolve_source_id
from toposync.runtime.pipelines.runtime import Lifecycle

from ..processing.mapped_detection import mapped_detection
from ..processing.optical_framing import same_orientation
from ..processing.parking_activity import ParkingScene, Position, base
from ..processing.parking_continuity import ManeuverEvidence
from ..processing.parking_footprint import parking_footprints
from ..processing.parking_reference import MAXIMUM_RETENTION_SECONDS
from ..visit_recovery import observed_box
from ..visual_region_models import MAXIMUM_VISUAL_AREAS, VisualRegionConfig


_REACQUIRE_SECONDS = 12.
_MINIMUM_OBSERVATION_CONFIDENCE = .32

# Only public reason codes may leave the localization service on the observation port.
_LOCALIZATION_FAILURES = frozenset({
    "capture_expired", "visual_region_busy", "panorama_visual_retry_deferred", "source_panorama_unavailable",
    "panorama_source_geometry_changed", "panorama_visual_support_insufficient",
    "panorama_visual_localization_failed", "panorama_visual_localization_ambiguous",
})


def _target_member(activity):
    return next(member for member in activity["members"] if member["role"] == activity["target_member_role"])


def _member_end(activity, packet):
    """Only the selected member can establish where the parking subject was lost."""
    target = _target_member(activity)
    ending = packet.payload.get("event_end")
    if (not isinstance(ending, dict) or packet.payload.get("event_id") != target["event_id"]
            or packet.payload.get("tracklet_id", target["tracklet_id"]) != target["tracklet_id"]
            or ending.get("event_id") != target["event_id"]
            or ending.get("cause") not in ("border", "interior", "unknown")):
        return "unknown", 0.
    seconds = ending.get("unobserved_seconds")
    if type(seconds) not in (int, float) or not math.isfinite(seconds) or seconds < 0:
        return "unknown", 0.
    return ending["cause"], seconds


def _full_source_size(geometry):
    if (not geometry.get("valid_domains") and geometry.get("source_size") == geometry.get("image_size")
            and geometry.get("to_source") == [[1, 0, 0], [0, 1, 0], [0, 0, 1]]):
        return tuple(geometry["source_size"])
    return None


def _missing_member(previous, packet, frame, timestamp):
    """A complete frame can lose the target before its tracker sends CLOSE.

    Only infer an edge on a stable, unchanged full source view. A dropped
    packet, an uncertain detection or a cropped edge cannot establish absence.
    """
    target = _target_member(previous.payload["parking_activity"])
    old, new = previous.payload, packet.payload
    first, last = old["capture_evidence"], new["capture_evidence"]
    poses = [data.get("pan_tilt_zoom_state") or {} for data in (old, new)]
    if (target["tracklet_id"] in frame or any(item.payload["event_id"] == target["event_id"] for item in frame.values())
            or any(pose.get("motion_state") != "stable" or pose.get("geometry_safe") is not True
                   or type(pose.get("motion_epoch")) is not int for pose in poses)
            or poses[0]["motion_epoch"] != poses[1]["motion_epoch"]
            or any(first[k] != last[k] for k in ("capture_instance", "generation"))
            or any(type(item.get("published_at")) not in (int, float) for item in (first, last))
            or first["sequence"] >= last["sequence"] or not first["published_at"] < last["published_at"]):
        return "unknown", 0.
    left, top, right, bottom = target["bbox01"]
    cause = "border" if min(left, top, 1 - right, 1 - bottom) <= .03 else "interior"
    return cause, timestamp - old["media"]["ts"]


class ParkingArea(BaseModel):
    model_config = ConfigDict(extra="forbid")
    id: str = Field(pattern=r"^[a-zA-Z0-9_-]{1,64}$")
    region: VisualRegionConfig
    fallback: bool = False
    maximum_base_angle_radians: float | None = Field(default=None, gt=0, lt=math.pi, allow_inf_nan=False,
        description="Measured separation limit for reacquiring this area's vehicle after a turn.")

    def event_type(self, kind):
        return f"{kind}.{self.id}"


class ParkingActivityConfig(BaseModel):
    model_config = ConfigDict(extra="forbid")
    composition_id: str = Field(default="", max_length=128)
    optical_point: bool = False
    allow_boundary_fallback: bool = Field(default=False, strict=True,
        description="Use the confirmed fallback when exactly one primary area is uncertain.")
    areas: list[ParkingArea] = Field(default_factory=list, max_length=MAXIMUM_VISUAL_AREAS)
    evidence_timeout_seconds: float = Field(default=1.25, gt=0, le=5)
    person_seconds: float = Field(default=2, ge=2, le=30)
    stop_seconds: float = Field(default=4, ge=4, le=60)
    arrival_seconds: float = Field(default=600, gt=4, le=600)
    retention_seconds: float = Field(default=MAXIMUM_RETENTION_SECONDS, ge=0, le=MAXIMUM_RETENTION_SECONDS)

    @model_validator(mode="after")
    def validate_areas(self):
        if self.optical_point and self.composition_id.strip():
            raise ValueError("Optical parking uses a source panorama without a floor map")
        if self.allow_boundary_fallback and not (
                self.optical_point and len(self.areas) > 1 and self.areas[-1].fallback):
            raise ValueError("Boundary fallback requires optical parking and a final fallback area")
        if not self.areas:
            return self
        first = self.areas[0].region
        if ((not self.optical_point and not self.composition_id.strip())
                or len({item.id for item in self.areas}) != len(self.areas)
                or any(item.fallback for item in self.areas[:-1])
                or self.stop_seconds >= self.arrival_seconds):
            raise ValueError("Parking requires an ordered area list and a valid arrival window")
        for item in self.areas:
            region = item.region
            region.require_region()
            if item.maximum_base_angle_radians is not None and not self.optical_point:
                raise ValueError("Angular recovery requires optical parking")
            if (region.camera_id != first.camera_id or region.source_id != first.source_id
                    or region.reference != first.reference or region.criterion != "base" or region.framing != "passive"):
                raise ValueError("Parking areas require passive base masks on one source panorama")
        return self

    def priority(self, index, kind):
        # All primary person cases precede primary arrivals. The optional remainder
        # follows both groups, even when it contains a person.
        group = 1 if kind == "car_arrival" else 2
        fallback = int(self.areas[-1].fallback)
        primary = len(self.areas) - fallback
        return group if self.areas[index].fallback else group * primary + 2 * fallback - index

    def event_policies(self):
        return sorted([{"event_type": area.event_type(kind), "priority": self.priority(index, kind)}
                       for index, area in enumerate(self.areas) for kind in ("person_near_car", "car_arrival")],
                      key=lambda item: -item["priority"])

    def classify_area(self, membership):
        """Return the authorized area and, only on fallback, the uncertain primary."""
        if not self.areas or len(membership) != len(self.areas):
            return None, None
        primary = [i for i, area in enumerate(self.areas) if not area.fallback and membership[i] is not False]
        fallback = len(self.areas) - 1 if self.areas[-1].fallback and membership[-1] is True else None
        if not primary:
            return fallback, None
        if len(primary) == 1:
            index = primary[0]
            if membership[index] is True:
                return index, None
            if self.allow_boundary_fallback and membership[index] is None and fallback is not None:
                return fallback, index
        return None, None

    def resolve_area(self, membership):
        return self.classify_area(membership)[0]


def _observations(frame, *, confidence_rejections=None):
    for track, packet in frame.items():
        subject = packet.payload.get("subject") or {}
        tracks = (packet.payload.get("vision") or {}).get("tracks") or []
        if not isinstance(tracks, list) or len(tracks) != 1 or not isinstance(tracks[0], dict):
            continue
        item = tracks[0]
        box = observed_box(packet)
        score = subject.get("confidence")
        if (box and min(box) >= 0 and max(box) <= 1 and type(score) in (int, float) and 0 <= score <= 1
                and item.get("label") == subject.get("category") and item.get("tracklet_id") == track
                and tuple(item.get("bbox01") or ()) == box
                and (item.get("metadata") or {}).get("observation_state") == "detection_associated"):
            if score < _MINIMUM_OBSERVATION_CONFIDENCE:
                if confidence_rejections is not None and subject.get("category"):
                    confidence_rejections[track] = {
                        "category": subject["category"], "confidence": score,
                        "minimum": _MINIMUM_OBSERVATION_CONFIDENCE,
                    }
                continue
            yield track, packet


class ParkingActivityRuntime(TransformOperatorRuntime):
    def __init__(self, config, dependencies):
        self.config = ParkingActivityConfig.model_validate(config)
        self.dependencies = dependencies
        self.scene = ParkingScene(self.config)
        self.regions = [area.region for area in self.config.areas]
        self.area_revisions = [region.geometry_key() for region in self.regions]
        self.pending = {}
        self.stamp = self.scope = self.view = self.rotation = self.current = None
        self.timestamp = self.seen = -math.inf
        self.epoch = self.continuity_id = uuid.uuid4().hex
        self.after_movement = False
        self.sequence = 0
        self.pending_close = False
        self.holding = False
        self.focus_id = None
        self.reacquire_until = None
        self.person_before_move = 0.
        self.full_source_size = None
        self.maneuver_evidence = None

    def _close(self, reason, ending=("unknown", 0.)):
        if not self.current:
            return []
        packet, self.current = self.current, None
        self.pending_close = False
        self.holding = False
        self.focus_id = None
        self.reacquire_until = None
        self.person_before_move = 0.
        subject = packet.payload["subject"]
        payload = {**packet.payload,
                   "event_end": {"event_id": packet.payload["event_id"], "cause": ending[0],
                                 "unobserved_seconds": ending[1]},
                   "subject": {**subject, "lifecycle": Lifecycle.CLOSE.value,
                               "visit_update_sequence": subject["visit_update_sequence"] + 1},
                   "parking_activity": {**packet.payload["parking_activity"], "reason": reason}}
        return [replace(packet, payload=payload, lifecycle=Lifecycle.CLOSE,
                        metadata={**packet.metadata, "subject_lifecycle": Lifecycle.CLOSE.value},
                        packet_id=uuid.uuid4().hex, parent_packet_id=packet.packet_id)]

    def _reset_observation(self, reason, *, same_map=True):
        # A verified turn already begins a new orientation in the localizer.
        # Gaps and skipped frames must also break its temporary guard window.
        if self.config.optical_point and reason != "view_changed":
            self.continuity_id = uuid.uuid4().hex
        if not same_map or reason not in {"view_changed", "unverified_view", "evidence_gap"}:
            self.maneuver_evidence = None
        focused = None
        if self.current and reason in {"own_visit", "view_changed", "unverified_view", "ptz_moving"}:
            focused = self.current.payload["parking_activity"]["occupancy_id"]
        self.scene.interrupt(same_map=same_map, view_changed=reason in {"view_changed", "own_visit", "ptz_moving"},
                             unverified=reason == "unverified_view", focused_occupation=focused)
        self.pending.clear()

    def _interrupt(self, reason, *, same_map=True, close_reason=None):
        self._reset_observation(reason, same_map=same_map)
        if same_map and self._reacquiring() and (self.pending_close or close_reason == "ptz_status_gap"):
            return []
        return self._close(close_reason or reason)

    def _reacquiring(self):
        return self.reacquire_until is not None and time.monotonic() < self.reacquire_until

    def _waiting_for_status(self):
        # An owned visit may cross views. A status gap may only bridge
        # continuous detections of both original tracks in the same view.
        return self.reacquire_until is not None and not self.pending_close

    def _finish_visit(self):
        if self._reacquiring():
            return []
        if self._waiting_for_status():
            return self._close("ptz_status_gap")
        if not self.pending_close:
            return []
        return self._close("reacquire_timeout" if self.reacquire_until is not None else "visit_finished")

    async def _own_visit_active(self):
        """Freeze during our movement. On a stable focus resume observing the entire scene."""
        if not self.config.optical_point or not self.current:
            return False
        payload = self.current.payload
        activity = payload["parking_activity"]
        source = dict(camera_id=payload["camera_id"], source_id=payload["source"]["source_id"])
        services = self.dependencies.services
        was_holding = self.holding
        self.holding = False
        focus = None
        try:
            focus = (await services.call("cameras.panorama.optical_focus_state", **source)
                     if services.has("cameras.panorama.optical_focus_state") else None)
            if focus is not None:
                own = (isinstance(focus, dict) and focus.get("occupancy_id") == activity["occupancy_id"]
                       and focus.get("subject_id") == focus.get("event_id") == payload["event_id"])
                self.holding = (own and focus.get("phase") == "holding" and
                                (self.focus_id is None or focus.get("event_focus_id") == self.focus_id))
                if self.holding:
                    if not was_holding and activity["kind"] == "car_arrival":
                        self.scene.hold_arrival(activity["occupancy_id"])
                    if self.pending_close and self.reacquire_until is None:
                        self.reacquire_until = time.monotonic() + _REACQUIRE_SECONDS
                    return False
                active = own and focus.get("phase") in ("moving", "returning")
            else:
                active = await services.call("cameras.panorama.optical_visit_active", **source,
                    occupancy_id=activity["occupancy_id"], subject_id=payload["event_id"])
        except (KeyError, ValueError, RuntimeError, OSError, TypeError, HTTPException):
            active = False
        if active is not True:
            if self.pending_close:
                self.reacquire_until = None
            return False
        was_reacquiring = self.reacquire_until is not None
        self.reacquire_until = None
        if not self.pending_close or was_reacquiring:
            self.focus_id = focus.get("event_focus_id") if focus else None
            self.person_before_move = activity["observed_seconds"] if activity["target_member_role"] == "person" else 0.
            self._reset_observation("own_visit")
            self.pending_close = True
        return True

    async def on_idle(self, context):
        if await self._own_visit_active():
            return []
        if not self.pending_close and time.monotonic() - self.seen > self.config.evidence_timeout_seconds:
            return self._interrupt("evidence_gap")
        return self._finish_visit()

    async def run(self, context):
        try:
            await super().run(context)
        finally:
            for packet in self._close("pipeline_stopped"):
                await context.emit(packet, port="out")

    async def process_packet(self, packet, context):
        if await self._own_visit_active():
            return []
        outputs = self._finish_visit()
        return outputs + await self._process_frame_member(packet, context)

    async def _process_frame_member(self, packet, context):
        if not self.config.areas:
            return []
        region = self.config.areas[0].region
        payload = packet.payload
        if resolve_source_device_id(packet) != region.camera_id or resolve_source_id(packet) != region.source_id:
            return []
        if packet.lifecycle == Lifecycle.CLOSE:
            if self.current and (not self.pending_close or not self._reacquiring()):
                activity = self.current.payload["parking_activity"]
                if any(member["event_id"] == payload.get("event_id") for member in activity["members"]):
                    return self._close("subject_closed", _member_end(activity, packet))
            return []
        age = resolve_frame_freshness(packet).age_seconds
        if age is None or age > self.config.evidence_timeout_seconds:
            return self._interrupt("capture_expired")
        evidence = payload["capture_evidence"]
        stamp = (evidence["capture_instance"], evidence["generation"], evidence["sequence"])
        if self.stamp and stamp[0] == self.stamp[0] and stamp[1:] < self.stamp[1:]:
            return []
        tracks = payload.get("frame_tracks")
        track = payload.get("tracklet_id")
        timestamp = (payload.get("media") or {}).get("ts")
        if (not isinstance(payload.get("subject"), dict) or not isinstance(payload.get("vision"), dict)
                or not payload.get("event_id") or payload.get("camera_id") != region.camera_id
                or not isinstance(payload.get("source"), dict) or payload["source"].get("source_id") != region.source_id
                or not isinstance(tracks, list) or not 1 <= len(tracks) <= 128 or track not in tracks
                or not all(isinstance(item, str) and item for item in tracks) or len(set(tracks)) != len(tracks)
                or type(timestamp) not in (float, int) or not math.isfinite(timestamp)):
            return self._interrupt("invalid_frame")
        outputs = []
        if stamp != self.stamp:
            if self.pending:
                outputs += self._interrupt("incomplete_frame")
            self.stamp = stamp
        elif not self.pending:
            return []
        else:
            other = next(iter(self.pending.values())).payload
            if (other["capture_evidence"] != evidence or other["frame_tracks"] != tracks
                    or other["media"]["ts"] != timestamp or other.get("source_stream_id") != payload.get("source_stream_id")
                    or (other.get("mapping") or {}).get("visual_localization") !=
                       (payload.get("mapping") or {}).get("visual_localization")):
                return self._interrupt("inconsistent_frame")
        self.pending[track] = packet
        if len(self.pending) != len(tracks):
            return outputs
        frame, self.pending = self.pending, {}
        return outputs + await self._evaluate(frame, packet, stamp, timestamp, context)

    @staticmethod
    def _bases(cars, geometry, diagnostics):
        bases = {}
        for key, car in cars.items():
            box = observed_box(car)
            if min(box) <= .001 or max(box) >= .999:
                diagnostics[key] = "base_truncated"
                continue
            metadata = car.payload["vision"]["tracks"][0].get("metadata") or {}
            shape = metadata.get("source_shape")
            if isinstance(shape, dict) and shape.get("capture_evidence") == geometry["capture_evidence"]:
                point = shape.get("base01")
                if (isinstance(point, (list, tuple)) and len(point) == 2
                        and all(type(value) in (int, float) and 0 < value < 1 for value in point)):
                    bases[key] = point
            elif not shape and geometry.get("to_source") == [[1, 0, 0], [0, 1, 0], [0, 0, 1]]:
                bases[key] = base(box)
            if key not in bases:
                diagnostics[key] = "base_geometry_missing"
        return bases

    def _positions(self, cars, decisions, diagnostics):
        positions = {}
        for key, car in cars.items():
            result = decisions.get(key)
            if not result:
                diagnostics.setdefault(key, "area_unconfirmed")
                continue
            membership = result["membership"]
            area, boundary = self.config.classify_area(membership)
            if area is None:
                diagnostics[key] = ("area_boundary" if None in membership else
                                    "area_overlap" if any(membership) else "area_excluded")
                continue
            if boundary is not None:
                diagnostics[key] = "boundary_fallback"
            positions[key] = Position(area, result["base"], result["error_pixels"],
                None if self.config.optical_point else mapped_detection(car, self.config.composition_id),
                self.area_revisions[area], result.get("error_radians"),
                self.config.areas[area].maximum_base_angle_radians,
                boundary_revision=self.area_revisions[boundary] if boundary is not None else None)
        return positions

    def _decision(self, winner, diagnostics, bases, support_diagnostics, observations):
        candidates = []
        for item in self.scene.candidates:
            area = self.config.areas[item.position.area] if item.position else None
            candidates.append({"vehicle": item.vehicle, "person": item.person, "kind": item.kind,
                "vehicle_base01": bases.get(item.vehicle), "local_support": support_diagnostics.get(item.vehicle),
                "occupancy_id": item.occupation.id, "observed_seconds": item.observed_seconds,
                "stopped_at": item.occupation.stopped_at, "area_id": area.id if area else None,
                "area_confirmed": bool(area), "selected": item is winner,
                "reason": self.scene.reasons.get(item.person or item.vehicle, "confirmed")})
        occupations = {key[-1]: {"occupancy_id": stop.occupation.id,
                                 "observed_seconds": stop.occupation.observed,
                                 "stopped_at": stop.occupation.stopped_at,
                                 "resumptions": stop.occupation.resumptions}
                       for key, stop in self.scene.stops.items() if stop.opened}
        # The vehicle determines the area, but the person supplies the aim.
        # Include rejected people so an unexpected choice can be replayed from this frame.
        # Keep measured cars auditable through a pan even between events.
        # The observations loop excludes retained vehicles absent from this frame.
        vehicles = occupations.keys() | {item.vehicle for item in self.scene.candidates}
        subjects = {}
        for track, packet in observations.items():
            subject = packet.payload["subject"]
            if track in vehicles or subject["category"] == "person":
                subjects[track] = {"category": subject["category"], "confidence": subject["confidence"],
                                   "bbox01": list(observed_box(packet))}
        return {"occupations": occupations, "discarded": self.scene.reasons, "areas": diagnostics, "candidates": candidates,
                "observed_subjects": subjects,
                "reappearances": list(self.scene.reappearances),
                "selected": (winner.person or winner.vehicle) if winner else None}

    async def _emit_decision(self, packet, context, decision):
        if self._waiting_for_status():
            decision["pair_reacquisition"] = "waiting"
        decision["evidence_age_seconds"] = resolve_frame_freshness(packet).age_seconds
        await context.emit(replace(packet, payload={**packet.payload, "parking_decision": decision}),
                           port="observations")

    def _pair_visible(self, frame):
        activity = self.current.payload["parking_activity"]
        if activity["target_member_role"] != "person" or not activity.get("optical_observation"):
            return False
        observations = dict(_observations(frame))
        return all(member["tracklet_id"] in observations
                   and observations[member["tracklet_id"]].payload["event_id"] == member["event_id"]
                   for member in activity["members"])

    async def _reject_frame(self, packet, context, reason, *, same_map=True, detail=None, frame=None):
        """Report a complete frame once, without carrying candidates from an earlier view."""
        # Never localize or count an unsafe frame. Keep only the identity of a
        # continuously visible pair until a fresh stop, association and proof.
        close_reason = None
        if detail == "ptz_moving":
            close_reason, reason = reason, detail
        if self.config.optical_point and self.current and detail in ("ptz_settling", "ptz_unknown"):
            previous = self.current.payload.get("pan_tilt_zoom_state") or {}
            current = packet.payload.get("pan_tilt_zoom_state") or {}
            epoch = previous.get("motion_epoch")
            if (previous.get("geometry_safe") is True and type(epoch) is int
                    and type(current.get("motion_epoch")) is int and current["motion_epoch"] == epoch):
                close_reason = "ptz_status_gap"
                if (not self.pending_close and not self.holding and self.reacquire_until is None
                        and frame and self._pair_visible(frame)):
                    self.reacquire_until = time.monotonic() + _REACQUIRE_SECONDS
                    self.person_before_move = self.current.payload["parking_activity"]["observed_seconds"]
        outputs = self._interrupt(reason, same_map=same_map, close_reason=close_reason)
        if context is not None:
            await self._emit_decision(packet, context, {
                "rejection_reason": detail or reason, "selected": None, "candidates": [],
                "occupations": {}, "areas": {}, "discarded": {}, "reappearances": [], "observed_subjects": {},
                "continuity_only": False,
            })
        return outputs

    async def _localize(self, packet, geometry, mapping, reference):
        payload = packet.payload
        try:
            if self.config.optical_point:
                after_movement, self.after_movement = self.after_movement, False
                located = await self.dependencies.services.call("cameras.visual_region.localize_parking",
                    after_movement=after_movement,
                    packet=packet, geometry=geometry, regions=self.regions, continuity_id=self.continuity_id,
                    evidence_timeout_seconds=self.config.evidence_timeout_seconds)
                if not isinstance(located, dict):
                    return None, "unverified_view"
                if (located.get("source_artifact_id") != reference.artifact_id
                        or located.get("source_artifact_revision") != reference.revision
                        or located.get("geometry_digest") != reference.geometry_digest):
                    return None, "source_or_map_changed"
            else:
                located = mapping.get("visual_localization") or {}
                if (mapping.get("composition_id") != self.config.composition_id
                        or mapping.get("pose_evidence") != "visual_frame_rotation"
                        or located.get("revision") != mapping.get("panorama_revision")):
                    return None, "unverified_view"
            if not isinstance(located, dict):
                return None, "unverified_view"
            rotation = np.asarray(located.get("rotation_matrix"), dtype=float)
            if (rotation.shape != (3, 3) or not np.isfinite(rotation).all()
                    or located.get("capture_evidence") != payload["capture_evidence"]):
                return None, "unverified_view"
        except (KeyError, ValueError, RuntimeError, OSError, TypeError, HTTPException, np.linalg.LinAlgError) as error:
            if isinstance(error, ValueError):
                if str(error) == "source_panorama_changed":
                    return None, "source_or_map_changed"
                if str(error) in _LOCALIZATION_FAILURES:
                    return None, str(error)
            return None, "unverified_view"
        return located, None

    async def _evaluate(self, frame, packet, stamp, timestamp, context):
        payload = packet.payload
        mapping = payload.get("mapping") or {}
        reference = self.regions[0].reference
        binding = ((reference.artifact_id, reference.revision) if self.config.optical_point else
                   (mapping.get("calibrated_view_id"), mapping.get("panorama_revision")))
        scope = (*stamp[:2], payload.get("source_stream_id"), *binding)
        if not all(binding):
            return await self._reject_frame(packet, context, "unverified_view",
                                            same_map=self.scope is not None and scope[:3] == self.scope[:3])
        outputs = []
        if self.scope != scope:
            self.maneuver_evidence = None
            # Only a decoder restart on the very same stream and source map
            # can retain observations. A different binding invalidates them.
            reconnect = (self.config.optical_point and self.scope is not None
                         and bool(scope[2]) and self.scope[2:] == scope[2:])
            if reconnect and timestamp <= self.timestamp:
                return []
            outputs += self._interrupt("view_changed" if reconnect else "source_or_map_changed", same_map=reconnect)
            self.timestamp, self.scope, self.rotation = -math.inf, scope, None
        if timestamp <= self.timestamp:
            return outputs
        now = time.monotonic()
        if max(timestamp - self.timestamp, now - self.seen) > self.config.evidence_timeout_seconds:
            outputs += self._interrupt("evidence_gap")
        self.timestamp, self.seen = timestamp, now
        if self._waiting_for_status():
            if timestamp - self.current.payload["media"]["ts"] >= _REACQUIRE_SECONDS:
                outputs += self._close("ptz_status_gap")
            elif not self._pair_visible(frame):
                outputs += self._close("subject_changed")
        pose = payload.get("pan_tilt_zoom_state") or {}
        if (str(pose.get("move_status")).lower() == "moving" or mapping.get("move_status") == "moving"
                or pose.get("motion_state") == "moving"):
            self.after_movement = True
            self.maneuver_evidence = None
            return outputs + await self._reject_frame(packet, context, "unverified_view", detail="ptz_moving")
        if pose.get("geometry_safe") is False or any(
                item.metadata.get("ptz_geometry_safe") is False for item in frame.values()):
            motion = pose.get("motion_state")
            if motion == "settling":
                self.after_movement = True
            detail = f"ptz_{motion}" if motion in ("settling", "unknown") else "ptz_geometry_unsafe"
            return outputs + await self._reject_frame(packet, context, "unverified_view", detail=detail, frame=frame)
        name, image = resolve_image_artifact_for_data(packet, input_artifact_name=None)
        artifact = packet.artifacts.get(name)
        geometry = artifact.metadata.get("image_geometry") if artifact else None
        if (not isinstance(geometry, dict) or geometry.get("capture_evidence") != payload["capture_evidence"]
                or image is None or list(image.shape[1::-1]) != geometry.get("image_size")
                or any(name not in item.artifacts or item.artifacts[name].metadata.get("image_geometry") != geometry
                       for item in frame.values())):
            return outputs + await self._reject_frame(packet, context, "missing_geometry")

        located, failure = await self._localize(packet, geometry, mapping, reference)
        # A reservation can start while the localizer is working off-thread.
        if await self._own_visit_active():
            return outputs
        outputs.extend(self._finish_visit())
        if failure:
            # Keep the existing continuity and close semantics independent of diagnostic detail.
            changed = failure == "source_or_map_changed"
            return outputs + await self._reject_frame(packet, context,
                "source_or_map_changed" if changed else "unverified_view", same_map=not changed, detail=failure)

        rotation = np.asarray(located["rotation_matrix"], dtype=float)
        epoch = (located.get("motion_epoch", mapping.get("motion_epoch")), pose.get("motion_epoch"))
        # External motion can fall between status samples. Neither signal identifies the operator.
        orientation_changed = self.rotation is not None and not same_orientation(self.rotation, rotation)
        epoch_changed = self.rotation is not None and self.view != epoch
        if orientation_changed:
            self.maneuver_evidence = None
        if self.rotation is None or epoch_changed or orientation_changed:
            outputs += self._interrupt("view_changed")
            self.rotation, self.view = rotation, epoch
        confidence_rejections = {}
        observations = dict(_observations(frame, confidence_rejections=confidence_rejections))
        cars = {key: item for key, item in observations.items() if item.payload["subject"]["category"] == "car"}
        people = {key: item for key, item in observations.items() if item.payload["subject"]["category"] == "person"}
        cycles = [observed_box(item) for item in observations.values()
                  if item.payload["subject"]["category"] in {"motorcycle", "bicycle"}]
        diagnostics = {}
        support_diagnostics = {} if context is not None else None
        car_bases = self._bases(cars, geometry, diagnostics)
        bases = dict(car_bases)
        if self.config.optical_point and people:
            bases.update(self._bases(people, geometry, diagnostics))
        if located.get("continuity_only"):
            decisions, visible = {}, set()
            diagnostics.update({key: "relative_view_only" for key in bases})
        else:
            try:
                decisions, visible = await self.dependencies.services.call("cameras.visual_region.evaluate_bases",
                    regions=self.regions, geometry=geometry, located=located, bases=bases, diagnostics=diagnostics,
                    support_diagnostics=support_diagnostics,
                    **({"project_fallback": True} if self.config.allow_boundary_fallback else {}),
                    previous={stop.occupation.id: stop.occupation.position.base
                              for stop in (*self.scene.retained.values(), *self.scene.stops.values())
                              if (stop.opened or stop.detached) and stop.occupation.position})
            except (KeyError, ValueError, RuntimeError, OSError, TypeError, HTTPException, np.linalg.LinAlgError):
                # The frame pose is verified. Keep observed time but revoke all area decisions.
                decisions, visible = {}, set()
                diagnostics.update({key: "area_unavailable" for key in bases})
        if await self._own_visit_active():
            return outputs
        outputs.extend(self._finish_visit())
        age = resolve_frame_freshness(packet).age_seconds
        if age is None or age > self.config.evidence_timeout_seconds:
            return outputs + await self._reject_frame(packet, context, "capture_expired")
        positions = self._positions(cars, decisions, diagnostics)
        footprints = {}
        if self.config.optical_point:
            # previous_segment qualifies a visual view by its confirmed source mask.
            # This metadata is local to the stop history, never a floor projection.
            for key, position in positions.items():
                car = cars[key]
                cars[key] = replace(car, payload={**car.payload, "region_observation": {
                    "geometry_key": position.area_revision, "classification": "inside"}})
            footprints = parking_footprints(cars, car_bases, geometry, located)
            # Keep rejected measurements out of the admitted observations and all event decisions.
            rejected_cars = [track for track, rejection in confidence_rejections.items()
                             if rejection["category"] == "car"]
            rejected_footprints = parking_footprints(frame, rejected_cars, geometry, located) if rejected_cars else {}
            visible = set(visible)
            for stop in (*self.scene.retained.values(), *self.scene.stops.values()):
                occupation = stop.occupation
                if ((stop.opened or stop.detached) and not occupation.calibrated and occupation.footprint
                        and occupation.footprint.in_view(located)):
                    if rejected_footprints and stop.vacancy_uncertain(rejected_footprints, timestamp, now):
                        visible.discard(occupation.id)
                    else:
                        visible.add(occupation.id)
        before = self.scene.winner
        width, height = geometry["source_size"]
        current = self.current.payload["parking_activity"] if self.holding and self.current else None
        focus = (current["occupancy_id"], current["kind"]) if current else None
        direct = self.config.optical_point and not located.get("continuity_only") and _full_source_size(geometry)
        # Only the first newly localized frame after an interruption can
        # reconnect a witnessed approach. A turn cleared its evidence above.
        evidence = self.maneuver_evidence if direct and not self.scene.stops else None
        winner = self.scene.observe(cars, people, positions, timestamp=timestamp, now=now,
                                    aspect=width / height, visible=visible, cycles=cycles, area_reasons=diagnostics,
                                    footprints=footprints, focus=focus, image=image if direct else None,
                                    pose=pose, maneuver_evidence=evidence)
        self.maneuver_evidence = (ManeuverEvidence.capture(self.scene.stops, pose, timestamp, now)
                                  if direct else None)
        resuming = self._reacquiring()
        if resuming and winner and not self._same_focus(winner, frame):
            outputs.extend(self._close("superseded"))
            resuming = False
        elif not resuming and before != self.scene.winner:
            reason = "superseded" if winner else "unconfirmed"
            ending = ("unknown", 0.)
            if self.current and not winner:
                activity = self.current.payload["parking_activity"]
                vehicle = next(item["tracklet_id"] for item in activity["members"] if item["role"] == "vehicle")
                reason = diagnostics.get(vehicle, reason)
                # A measured departure ends this stop. Only missing observations
                # may keep a pending click alive at the last known location.
                if any(change["vehicle"] == vehicle and change["previous_occupancy_id"] == activity["occupancy_id"]
                       and change["reason"] in {"box_displaced", "maneuver"} for change in self.scene.transitions):
                    reason = "stop_ended"
                if (reason == "unconfirmed" and not located.get("continuity_only")
                        and self.full_source_size and self.full_source_size == _full_source_size(geometry)):
                    ending = _missing_member(self.current, packet, frame, timestamp)
            outputs.extend(self._close(reason, ending))
        rechecking_pair = self._waiting_for_status()
        published = False
        if winner:
            event = self._event(frame, winner, timestamp)
            if self.config.optical_point:
                await self._remember(event, context, located, geometry, bases, decisions)
            if resuming:
                if await self._own_visit_active():
                    return outputs
                outputs.extend(self._finish_visit())
            if not resuming or self._reacquiring() and self._fresh_reunion(event):
                self.pending_close = False
                self.reacquire_until = None
                self.current = replace(event, artifacts={})
                self.full_source_size = _full_source_size(geometry)
                outputs.append(event)
                published = True
        if context is not None:
            decision = self._decision(winner, diagnostics, bases, support_diagnostics, observations)
            if rechecking_pair and published:
                decision["pair_reacquisition"] = "confirmed"
            if self.scene.lost_occupations:
                decision["lost_occupations"] = list(self.scene.lost_occupations)
            if self.scene.transitions:
                decision["vehicle_transitions"] = [
                    {**change, "bbox01": list(observed_box(cars[change["vehicle"]])),
                     "base01": bases.get(change["vehicle"])}
                    for change in self.scene.transitions
                ]
            if orientation_changed or epoch_changed:
                decision["view_change"] = {"orientation_changed": orientation_changed,
                                           "motion_epoch_changed": epoch_changed}
            if confidence_rejections:
                decision["confidence_rejections"] = confidence_rejections
                decision["discarded"] = {**decision["discarded"],
                                         **dict.fromkeys(confidence_rejections, "below_parking_confidence")}
            decision["continuity_only"] = bool(located.get("continuity_only"))
            if published and self.config.optical_point:
                activity = event.payload["parking_activity"]
                proof = activity.get("optical_observation")
                if proof and "analysis_width" in located and "validation_p95_pixels" in located:
                    # Join a simulated focus to the measured pose of that exact frame.
                    # Keep photographs and movement plans out of diagnostics.
                    subject = decision["selected"]
                    measurement = decisions.get(subject) or {}
                    decision["optical_frame"] = {
                        "observation_id": proof["observation_id"],
                        "subject_base01": bases.get(subject),
                        "subject_base_panorama01": measurement.get("base"),
                        "subject_error_pixels": measurement.get("error_pixels"),
                        "subject_membership": {area.id: inside for area, inside in
                                               zip(self.config.areas, measurement.get("membership", ()))},
                        "subject_local_support": support_diagnostics.get(subject),
                        "geometry_digest": activity["geometry_digest"],
                        "rotation_matrix": rotation.tolist(),
                        "analysis_width": located["analysis_width"],
                        "validation_p95_pixels": located["validation_p95_pixels"],
                        **{key: located[key] for key in ("validation_matches", "inlier_fraction") if key in located},
                    }
            await self._emit_decision(packet, context, decision)
        return outputs

    def _same_focus(self, winner, frame):
        activity = self.current.payload["parking_activity"]
        if (winner.occupation.id != activity["occupancy_id"] or winner.kind != activity["kind"]
                or winner.position.area_revision != activity["area_revision"]
                or self.config.areas[winner.position.area].id != activity["area_id"]):
            return False
        if not winner.person:
            return True
        # A car can match across track changes. Its occupants and bystanders cannot.
        target = _target_member(activity)
        previous = self.current.payload["capture_evidence"]
        current = frame[winner.person].payload
        return (target["tracklet_id"] == winner.person and current["event_id"] == target["event_id"]
                and all(previous[k] == current["capture_evidence"][k] for k in ("capture_instance", "generation"))
                and sum(bool(item.person) and item.occupation.id == winner.occupation.id
                        for item in self.scene.candidates) == 1)

    def _fresh_reunion(self, event):
        activity = event.payload["parking_activity"]
        proof = activity.get("optical_observation") or {}
        previous = self.current.payload
        original = previous["parking_activity"].get("optical_observation") or {}
        age = resolve_frame_freshness(event).age_seconds
        return (age is not None and age <= self.config.evidence_timeout_seconds
                and proof.get("observation_id") != original.get("observation_id")
                and proof.get("occupancy_id") == activity["occupancy_id"]
                and proof.get("subject_id") == _target_member(activity)["tracklet_id"]
                and proof.get("area_id") == activity["area_id"]
                and proof.get("subject_category") == event.payload["subject"]["category"]
                and event.payload["capture_evidence"]["published_at"] > previous["capture_evidence"]["published_at"]
                and proof.get("published_at") == event.payload["capture_evidence"]["published_at"])

    async def _remember(self, event, context, located, geometry, bases, decisions):
        activity = event.payload["parking_activity"]
        occurrences = (getattr(context, "stats_node_occurrences", None)
                       or getattr(context, "inspection_occurrences", None))
        pipeline_id = (occurrences[0][0] if occurrences and len(occurrences) == 1
                       else getattr(context, "pipeline_name", ""))
        try:
            observation = await self.dependencies.services.call(
                "cameras.visual_region.remember_parking", packet=event, config=self.config,
                located=located, geometry=geometry, bases=bases, decisions=decisions, pipeline_id=pipeline_id)
            if not isinstance(observation, dict) or not observation.get("observation_id"):
                raise ValueError("optical_observation_unavailable")
            activity["optical_observation"] = observation
        except (KeyError, ValueError, RuntimeError, OSError, TypeError, HTTPException):
            activity["reason"] = "optical_observation_unavailable"

    def _event(self, frame, winner, timestamp):
        vehicle = frame[winner.vehicle]
        packet = frame[winner.person or winner.vehicle]
        area = self.config.areas[winner.position.area]
        current = winner.occupation
        if self.current is None:
            identity, lifecycle, started, sequence = uuid.uuid4().hex, Lifecycle.OPEN, timestamp, 1
            self.sequence += 1
        else:
            previous = self.current.payload["subject"]
            identity, lifecycle = previous["id"], Lifecycle.UPDATE
            started, sequence = previous["started_ts"], previous["visit_update_sequence"] + 1
        subject = {**packet.payload["subject"], "type": "event", "id": identity, "started_ts": started,
                   "lifecycle": lifecycle.value, "lifecycle_epoch": self.epoch, "lifecycle_sequence": self.sequence,
                   "visit_update_sequence": sequence, "observation_state": "observing"}
        members = [{"role": role, "category": frame[key].payload["subject"]["category"], "tracklet_id": key,
                    "event_id": frame[key].payload["event_id"], "bbox01": frame[key].payload["subject"]["bbox01"]}
                   for role, key in (("vehicle", winner.vehicle), ("person", winner.person)) if key]
        world = winner.position.world
        activity = {"occupancy_id": current.id, "area_id": area.id, "kind": winner.kind,
                    "vehicle_observed_seconds": current.observed, "resumptions": current.resumptions,
                    "target_member_role": "person" if winner.person else "vehicle", "members": members,
                    "area_revision": winner.position.area_revision,
                    "base": winner.position.base, "error_pixels": winner.position.error_pixels,
                    "observed_seconds": winner.observed_seconds + self.person_before_move, "stopped_at": current.stopped_at,
                    "expires_at": current.stopped_at + self.config.arrival_seconds if not winner.person else None,
                    "reason": "confirmed" if self.config.optical_point or world else "world_anchor_unavailable"}
        if self.config.optical_point:
            reference = area.region.reference
            activity.update(source_artifact_id=reference.artifact_id, source_artifact_revision=reference.revision,
                geometry_digest=reference.geometry_digest, error_radians=winner.position.error_radians)
        else:
            activity.update(panorama_id=vehicle.payload["mapping"]["calibrated_view_id"],
                            panorama_revision=vehicle.payload["mapping"]["panorama_revision"])
        payload = {**packet.payload, "event_id": identity, "correlation_id": identity, "subject": subject,
                   "event_type": area.event_type(winner.kind), "parking_activity": activity,
                   "area_id": area.id, "area_label": area.region.name}
        for field in ("world", "world_anchor", "world_envelope", "ptz_attention", "event_end"):
            payload.pop(field, None)
        if world:
            # The event is located by the vehicle. A partially hidden person can
            # still supply the framing box without having a ground projection.
            payload["mapping"] = vehicle.payload["mapping"]
            payload["world_anchor"] = {"x": world.x, "z": world.z}
        metadata = {**packet.metadata, "event_id": identity, "subject_id": identity,
                    "subject_lifecycle": lifecycle.value}
        event = replace(packet, lifecycle=lifecycle, stream_id=f"parking:{identity}", payload=payload,
                        metadata=metadata, parent_packet_id=packet.packet_id, packet_id=uuid.uuid4().hex)
        return event


def parking_activity_diagnostics(config, context):
    from toposync.runtime.pipelines.operator_registry import OperatorDiagnostic
    from .visual_region import visual_region_diagnostics

    parsed = ParkingActivityConfig.model_validate(config)
    if not parsed.areas:
        return [OperatorDiagnostic(severity="error", code="parking_areas_required",
            message="Parking requires at least one area on the saved panorama.",
            suggestion="Add ordered base regions before running the pipeline.")]
    errors = visual_region_diagnostics(parsed.areas[0].region.model_dump(), context)
    upstream = context.get("upstream_nodes") or []
    for node in upstream:
        settings = node.get("normalized_config", {})
        if node.get("operator_id") == "vision.track" and (
                settings.get("default_interval_seconds", .2) or any(settings.get("category_intervals_seconds", {}).values())):
            errors.append(OperatorDiagnostic(severity="error", code="parking_unthrottled_tracks_required",
                message="Parking compares all tracks from one frame.",
                suggestion="Set tracking intervals to zero and limit the rate before detection."))
        if not parsed.optical_point and node.get("operator_id") == "camera.camera_mapping" and (
                not settings.get("attach_region_support") or settings.get("composition_id") != parsed.composition_id):
            errors.append(OperatorDiagnostic(severity="error", code="parking_region_support_required",
                message="Parking requires local visual support from the configured map.",
                suggestion="Enable region support on the upstream camera mapping and select the same composition."))
    return errors


def register_parking_activity_operator(registry):
    registry.register_operator(operator_id="camera.parking_activity",
        description="Select one newly parked car or lingering person near a car in ordered panorama regions.",
        config_model=ParkingActivityConfig, defaults=ParkingActivityConfig().model_dump(),
        inputs=[{"name": "in", "required": True}], outputs=[{"name": "out"}, {"name": "observations"}],
        capabilities=["camera", "tracking"], execution_mode="in_event_loop", max_concurrency=1,
        requires_payload_keys=["subject", "vision"], produces_payload_keys=["subject", "parking_activity", "event_type"],
        state_kind="stateful_per_stream", ordering="strict", share_strategy="never", owner="com.toposync.cameras",
        diagnostics_factory=parking_activity_diagnostics,
        runtime_factory=lambda config, dependencies: ParkingActivityRuntime(config, dependencies))
