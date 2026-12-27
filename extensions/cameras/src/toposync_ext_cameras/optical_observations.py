"""Short-lived, in-process proof connecting a parking decision to its optical frame."""

from __future__ import annotations

import asyncio
import hashlib
import time
import uuid
from collections import OrderedDict
from copy import deepcopy
from dataclasses import dataclass
from threading import Lock

import cv2
import numpy as np
from fastapi import HTTPException

from toposync.runtime.pipelines.image_geometry import inspection_geometry
from toposync.runtime.pipelines.images import resolve_image_artifact_for_data
from toposync.runtime.pipelines.inspection import frame_reference
from toposync.runtime.pipelines.packet_contract import resolve_frame_freshness

from .optical_guards import ObservedView
from .panorama import _digest
from .panorama_capture import PanoramaCaptureError
from .processing.optical_framing import same_orientation, source_box
from .processing.panorama_mapping import _rotation_basis
from .processing.parking_reference import MAXIMUM_RETENTION_SECONDS, ParkingReference
from .visit_recovery import observed_box


_MAXIMUM_RETRY_DELAY = 2.5
_RETRYABLE_FAILURES = {"panorama_visual_localization_failed", "panorama_visual_support_insufficient"}


def parking_policy_digest(config):
    # Keep existing bindings valid when the optional policy is disabled.
    data = config.model_dump(mode="json")
    if not data.get("allow_boundary_fallback"):
        data.pop("allow_boundary_fallback", None)
    return _digest(data)


def area_revisions(config):
    return {area.id: area.region.geometry_key() for area in config.areas}


@dataclass(frozen=True)
class OpticalObservation:
    camera_id: str
    source_id: str
    pipeline_id: str
    model_id: str
    policy_digest: str
    episode_id: str
    target: dict
    reference: dict
    area_revisions: dict
    capture_evidence: dict
    motion_epoch: int
    geometry: dict
    located: dict
    base: tuple
    error_radians: float
    box: tuple
    image_box: tuple
    center: tuple
    corners: tuple
    image: np.ndarray
    expires_at: float
    subject_areas: tuple[str, ...] = ()


@dataclass
class _Frame:
    located: dict
    geometry: dict
    regions: list[str]
    evaluation: tuple | None = None


def _frame(packet, geometry, camera_id, source_id):
    reference = frame_reference(packet)
    name, image = resolve_image_artifact_for_data(packet, input_artifact_name=None)
    artifact = packet.artifacts.get(name)
    if (packet.metadata.get("replay") or not reference
            or reference["device_id"] != camera_id or reference["source_id"] != source_id
            or packet.payload.get("camera_id") != camera_id or artifact is None
            or not isinstance(image, np.ndarray) or image.dtype != np.uint8 or image.ndim != 3
            or image.shape[2] != 3 or not 0 < image.nbytes <= 50_000_000
            or not isinstance(geometry, dict) or geometry != artifact.metadata.get("image_geometry")
            or geometry.get("capture_evidence") != packet.payload["capture_evidence"]
            or inspection_geometry(geometry, image.shape[1], image.shape[0], reference) is None):
        raise ValueError("panorama_source_geometry_changed")
    pose = packet.payload.get("pan_tilt_zoom_state") or {}
    epoch = pose.get("motion_epoch")
    if (type(epoch) is not int or epoch < 0 or pose.get("move_status") == "moving"
            or pose.get("motion_state") == "moving"
            or pose.get("geometry_safe") is not True or packet.metadata.get("ptz_geometry_safe") is False
            or packet.metadata.get("ptz_motion_epoch", epoch) != epoch):
        raise ValueError("unverified_view")
    return image, epoch


def _verified_copy(image, digest):
    # Compare against the localizer's image_digest, including for another
    # tracklet from the same frame. A packet may reuse a writable decoder buffer.
    pixels = image.tobytes()
    if hashlib.blake2b(pixels, digest_size=16).hexdigest() != digest:
        raise ValueError("optical_image_changed")
    return np.frombuffer(pixels, dtype=np.uint8).reshape(image.shape)


def _chosen(packet, config, decisions, revisions):
    payload = packet.payload
    activity = payload["parking_activity"]
    members = {item["role"]: item for item in activity["members"]}
    role = activity["target_member_role"]
    vehicle, subject = members["vehicle"], members[role]
    kind = "person_near_car" if role == "person" else "car_arrival"
    category = "person" if role == "person" else "car"
    decision = decisions.get(vehicle["tracklet_id"])
    index = config.resolve_area(decision["membership"]) if decision else None
    if not config.optical_point or index is None:
        raise ValueError("optical_area_unconfirmed")
    area = config.areas[index]
    reference = area.region.reference
    if (activity.get("reason") != "confirmed" or activity["area_id"] != area.id or payload.get("area_id") != area.id
            or activity["source_artifact_id"] != reference.artifact_id
            or activity["source_artifact_revision"] != reference.revision
            or activity["geometry_digest"] != reference.geometry_digest
            or activity["area_revision"] != revisions[area.id] or not activity["occupancy_id"]
            or any(activity[key] != decision[key] for key in ("base", "error_pixels", "error_radians"))
            or not payload["event_id"] or payload["event_id"] != payload["subject"]["id"]
            or payload["event_type"] != area.event_type(kind) or activity["kind"] != kind
            or role not in ("person", "vehicle") or vehicle["category"] != "car"
            or len(members) != len(activity["members"]) or len(members) != (2 if role == "person" else 1)
            or subject["category"] != category or payload["subject"]["category"] != category
            or subject["tracklet_id"] != payload["tracklet_id"]
            or tuple(subject["bbox01"]) != observed_box(packet)):
        raise ValueError("optical_subject_mismatch")
    return decision, {"observation_id": uuid.uuid4().hex, "occupancy_id": activity["occupancy_id"],
        "subject_id": subject["tracklet_id"], "subject_category": category, "area_id": area.id,
        "published_at": float(payload["capture_evidence"]["published_at"])}


class ParkingObservations:
    """Only the local operator may promote a localized, area-tested frame."""

    def __init__(self, visual_regions, compute):
        self.visual_regions = visual_regions
        self._compute = compute
        self._frames = OrderedDict()
        self._views = OrderedDict()
        # Diagnostic baselines survive a gap in localization, but may never
        # supply a pose to a decision, extend continuity or qualify the guard.
        self._reported_views = OrderedDict()
        self._references = OrderedDict()
        self._retries = OrderedDict()
        self._searching = set()
        self._observations = OrderedDict()
        self._lock = Lock()

    async def active_reference(self, camera_id, source_id, reference):
        from .panorama_optical_bindings import source_reference

        try:
            binding, paths = await self.visual_regions.reference(camera_id, source_id)
            active = source_reference(binding)
        except PanoramaCaptureError as error:
            raise ValueError(error.code) from error
        except (HTTPException, OSError) as error:
            raise ValueError("source_panorama_unavailable") from error
        if active != reference:
            raise ValueError("source_panorama_changed")
        return binding, paths

    def observed_view(self, camera_id, source_id):
        with self._lock:
            return self._views.get((camera_id, source_id))

    def temporary_guard(self, *, camera_id, source_id, reference, guard_ray):
        view = self.observed_view(camera_id, source_id)
        return view.temporary_guard(reference, guard_ray) if view else None

    def _record_view(self, source, view):
        log = getattr(getattr(self.visual_regions, "panorama", None), "motion_log", None)
        if log is None or view.started == view.latest:
            return
        previous = self._reported_views.get(source)
        same_reference = (previous and previous.reference == view.reference
                          and previous.pose["lens"] == view.pose["lens"])
        same_stream = same_reference and previous.continuity[2:] == view.continuity[2:]
        if same_stream and (view.sequence <= previous.sequence or view.latest[1] <= previous.latest[1]):
            return
        self._reported_views[source] = view
        self._reported_views.move_to_end(source)
        if len(self._reported_views) > 128:
            self._reported_views.popitem(last=False)
        if not same_reference or same_orientation(previous.anchor, view.anchor):
            return
        # An epoch counts local commands (including Stop), not physical turns.
        # Never infer a person from an unchanged epoch or a gap in observation.
        relation = "same_epoch" if previous.epoch == view.epoch else "epoch_changed"
        if not same_stream or previous.continuity[0] != view.continuity[0]:
            relation = "continuity_changed"
        log.record(
            "view_changed", camera_id=source[0], source_id=source[1], relation=relation,
            previous_epoch=previous.epoch, epoch=view.epoch, previous_at=previous.latest[1],
            observed_at=view.latest[1], first_seen_at=view.started[1], generation=view.continuity[3],
            sequence=view.sequence, previous_sequence=previous.sequence,
            gap_seconds=max(0., view.started[1] - previous.latest[1]),
            axis_delta_degrees=float(np.degrees(np.arccos(np.clip(np.dot(previous.ray, view.ray), -1., 1.)))),
            validation_matches=int(view.pose["validation_matches"]),
        )

    async def localize(self, *, packet, geometry, regions, continuity_id=None, evidence_timeout_seconds=None,
                       after_movement=False):
        first = regions[0]
        source = first.camera_id, first.source_id
        timeout = min(region.evidence_timeout_seconds for region in regions)
        if evidence_timeout_seconds is not None:
            timeout = min(timeout, evidence_timeout_seconds)
        geometry = deepcopy(geometry)
        stable = (packet.payload.get("pan_tilt_zoom_state") or {}).get("motion_state") == "stable"
        try:
            located = await self._locate(packet, geometry, first, timeout, after_movement)
        except (Exception, asyncio.CancelledError):
            with self._lock:
                self._views.pop(source, None)
            raise
        # The PTZ state reports stability, not the identity of the last owner.
        with self._lock:
            previous = self._views.pop(source, None)
            if located.get("continuity_only"):
                return located
            if stable:
                view = ObservedView.observe(previous, reference=first.reference.model_dump(),
                    located=located, continuity_id=continuity_id, timeout=timeout)
                if view:
                    self._record_view(source, view)
                    self._views[source] = view
                    while len(self._views) > 128:
                        self._views.popitem(last=False)
        token = located["parking_frame_id"]
        self._frames[token] = _Frame(deepcopy(located), geometry, [r.geometry_key() for r in regions])
        remaining = located["capture_evidence"]["published_at"] + timeout - time.time()
        asyncio.get_running_loop().call_later(remaining, self._frames.pop, token, None)
        while len(self._frames) > 16:
            self._frames.popitem(last=False)
        return located

    async def _parking_pose(self, packet, geometry, binding, paths, image, epoch, source, timeout, after_movement):
        """Throttle only parking recovery. Other users of the localizer remain independent."""
        evidence = geometry["capture_evidence"]
        key = (*source, binding["id"], binding["revision"], binding["geometry"]["model_digest"])
        full = (geometry.get("to_source") == [[1, 0, 0], [0, 1, 0], [0, 0, 1]]
                and geometry["source_size"] == geometry["image_size"])
        stable = (packet.payload.get("pan_tilt_zoom_state") or {}).get("motion_state") == "stable"
        view = (epoch, evidence["capture_instance"], evidence["generation"], tuple(geometry["image_size"]))
        retry = self._retries.get(key)
        if after_movement or not full or not stable or (retry and retry[0] != view):
            self._retries.pop(key, None)
            retry = None
        if retry and time.monotonic() < retry[1]:
            reference = self._references.get(key)
            if reference and 0 < evidence["published_at"] - reference.published_at <= MAXIMUM_RETENTION_SECONDS:
                measured = await self._compute(reference.measure, image, evidence)
                if measured:
                    return measured
            raise ValueError("panorama_visual_retry_deferred")

        located = await self.visual_regions.localize(*source, binding, paths, image, evidence, geometry)
        self._retries.pop(key, None)
        if full and stable and located.get("capture_evidence") == evidence:
            if located.get("reason") in _RETRYABLE_FAILURES:
                # A failed search may already have consumed the entire evidence lifetime.
                delay = min(timeout * (2 if retry else 1), _MAXIMUM_RETRY_DELAY)
                self._retries[key] = (view, time.monotonic() + delay)
                if len(self._retries) > 8:
                    self._retries.popitem(last=False)
                return located
            if located.get("status") == "localized":
                anchor = await self._compute(ParkingReference.create, image, located)
                if anchor:
                    self._references[key] = anchor
                    self._references.move_to_end(key)
                    if len(self._references) > 8:
                        self._references.popitem(last=False)
                    return located
        self._references.pop(key, None)
        return located

    async def _locate(self, packet, geometry, first, timeout, after_movement):
        source = first.camera_id, first.source_id
        camera_id, source_id = source
        image, epoch = _frame(packet, geometry, camera_id, source_id)
        evidence = geometry["capture_evidence"]
        age = resolve_frame_freshness(packet).age_seconds
        if age is None or age >= timeout:
            raise ValueError("capture_expired")
        if self.visual_regions.work.locked():
            raise ValueError("visual_region_busy")
        async with self.visual_regions.work:
            binding, paths = await self.active_reference(camera_id, source_id, first.reference.model_dump())
            # Recheck the binding even when the frame is only used for history.
            if source in self._searching:
                raise ValueError("visual_region_busy")
            self._searching.add(source)
            try:
                located = await self._parking_pose(packet, geometry, binding, paths, image, epoch, source, timeout, after_movement)
            except cv2.error as error:
                raise ValueError("panorama_visual_localization_failed") from error
            finally:
                self._searching.remove(source)
        if ((located.get("status") != "localized" and not located.get("continuity_only"))
                or located.get("capture_evidence") != evidence
                or [located["lens"]["width"], located["lens"]["height"]] != geometry["source_size"]):
            raise ValueError(located.get("reason", "panorama_visual_localization_failed"))
        _rotation_basis(located["rotation_matrix"])
        if not located.get("continuity_only"):
            located = {**located, "parking_frame_id": uuid.uuid4().hex}
        located = {**located, "motion_epoch": epoch, "camera_id": camera_id,
                   "source_id": source_id, "source_artifact_id": binding["id"],
                   "source_artifact_revision": binding["revision"], "geometry_digest": binding["geometry"]["model_digest"]}
        remaining = evidence["published_at"] + timeout - time.time()
        if not 0 < remaining <= timeout:
            raise ValueError("capture_expired")
        return located

    def evaluated(self, located, geometry, regions, bases, decisions):
        frame = self._frames.get(located["parking_frame_id"])
        if (not frame or frame.evaluation is not None or frame.located != located or frame.geometry != geometry
                or frame.regions != [region.geometry_key() for region in regions]):
            raise ValueError("optical_frame_mismatch")
        frame.evaluation = deepcopy((bases, decisions))

    async def remember(self, *, packet, config, located, geometry, bases, decisions, pipeline_id):
        frame = self._frames.pop(located["parking_frame_id"], None)
        revisions = area_revisions(config)
        if (not frame or frame.located != located or frame.geometry != geometry
                or frame.regions != list(revisions.values()) or frame.evaluation != (bases, decisions)):
            raise ValueError("optical_frame_mismatch")
        camera_id, source_id = located["camera_id"], located["source_id"]
        image, epoch = _frame(packet, geometry, camera_id, source_id)
        if epoch != located["motion_epoch"]:
            raise ValueError("unverified_view")
        decision, handle = _chosen(packet, config, decisions, revisions)
        tracks = packet.payload["vision"]["tracks"]
        if (len(tracks) != 1 or not tracks[0].get("model_id") or tracks[0]["tracklet_id"] != handle["subject_id"]
                or tracks[0]["label"] != handle["subject_category"]
                or tuple(tracks[0]["bbox01"]) != observed_box(packet)):
            raise ValueError("optical_subject_mismatch")
        image_box = observed_box(packet)
        box = source_box(geometry, image_box)
        if box.boundary_contact:
            raise ValueError("optical_subject_truncated")
        center, *corners = box.rays(geometry, located)
        evidence = frame.geometry["capture_evidence"]
        framing = box.evidence(geometry, camera_id, source_id, evidence)
        target = {**handle, **{key: framing[key] for key in ("capture_instance", "generation", "sequence")},
                  "event_type": packet.payload["event_type"], "framing": {**framing, "member_event_ids": []}}
        reference = config.areas[0].region.reference.model_dump()
        if self.visual_regions.work.locked():
            raise ValueError("visual_region_busy")
        async with self.visual_regions.work:
            pixels = await self._compute(_verified_copy, image, located["image_digest"])
        timeout = min(config.evidence_timeout_seconds, *(area.region.evidence_timeout_seconds for area in config.areas))
        expires = handle["published_at"] + timeout
        remaining = expires - time.time()
        if not 0 < remaining <= timeout:
            raise ValueError("capture_expired")
        # Check the person's own feet too. A nearby car cannot authorize a point on private property.
        subject = decisions.get(handle["subject_id"]) or {}
        areas = tuple(area.id for area, inside in zip(config.areas, subject.get("membership", ()))
                      if inside is True)
        observation = OpticalObservation(
            camera_id=camera_id, source_id=source_id, target=target, reference=reference,
            pipeline_id=pipeline_id, model_id=tracks[0]["model_id"], policy_digest=parking_policy_digest(config),
            episode_id=packet.payload["event_id"], image_box=image_box,
            area_revisions=revisions, capture_evidence=evidence, motion_epoch=epoch,
            located=frame.located, geometry=frame.geometry, base=decision["base"],
            error_radians=decision["error_radians"], box=box.bbox01, center=center, corners=tuple(corners),
            image=pixels, expires_at=expires, subject_areas=areas)
        with self._lock:
            self._observations[handle["observation_id"]] = observation
            while (len(self._observations) > 32 or
                   sum(item.image.nbytes for item in self._observations.values()) > 128 * 1024**2):
                self._observations.popitem(last=False)
        asyncio.get_running_loop().call_later(remaining, self._expire, handle["observation_id"])
        return handle

    def _expire(self, identifier):
        with self._lock:
            self._observations.pop(identifier, None)

    def require(self, *, camera_id, source_id, optical_observation):
        """Synchronous last-frame check before dispatch. Never accept caller rays."""
        token = optical_observation.get("observation_id") if isinstance(optical_observation, dict) else None
        with self._lock:
            item = self._observations.get(token) if isinstance(token, str) else None
        if item is None:
            raise ValueError("optical_observation_unavailable")
        # Keep booleans distinct from numbers even when Python's equality
        # would accept a false generation or a numeric boundary flag.
        if (item.camera_id != camera_id or item.source_id != source_id or item.target != optical_observation
                or _digest(item.target) != _digest(optical_observation)):
            raise ValueError("optical_observation_mismatch")
        if not item.target["published_at"] <= time.time() < item.expires_at:
            raise ValueError("capture_expired")
        # Detach mutable metadata. Pixel bytes are immutable and shared.
        return deepcopy(item, {id(item.image): item.image.view()})

    async def resolve(self, *, camera_id, source_id, optical_observation):
        item = self.require(camera_id=camera_id, source_id=source_id, optical_observation=optical_observation)
        try:
            await self.active_reference(camera_id, source_id, item.reference)
        except ValueError:
            self._expire(item.target["observation_id"])
            raise
        return self.require(camera_id=camera_id, source_id=source_id, optical_observation=optical_observation)
