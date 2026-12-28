"""One fixed-point round trip, with separate movement, media and recovery evidence."""

from __future__ import annotations

import asyncio
import math
import re
import time
from contextlib import asynccontextmanager

import numpy as np
from fastapi import HTTPException

from .panorama import _digest
from .panorama_capture import PanoramaCaptureError
from .panorama_navigation import MAXIMUM_LIVE_CENTER_ERROR_PIXELS
from .panorama_optical_bindings import (
    LEG_LIMIT, SCOPE, alignment_data, alignment_from, direct_duration, guard_pixel, qualified_marks,
)
from .panorama_optical_decision import (
    MAXIMUM_OBSERVATION_AGE, PHOTO_SECONDS, observed_rays, predict, project_observation, validate_direct_area, validate_observation,
)
from .panorama_optical_focus import OpticalFocus
from .panorama_optical_geometry import (
    MAXIMUM_PAIR_AGE_SECONDS, align_stopped_pair, optical_point, optical_view, require_optical_ray, return_magnification,
)
from .panorama_optical_navigation import PresetDispatchBlocked, borrowed_optical_navigation
from .panorama_optical_photo import verify_optical_photo
from .panorama_route_coverage import coverage_decision, pose_error_pixels, wide_pixels
from .panorama_scan import ATTEMPT_SECONDS, ENDPOINT_COMMIT_MAX_SECONDS
from .panorama_views import GuardViews, ViewReference
from .panorama_zoom import ZoomObserver
from .ptz_motion_log import reference as motion_reference
from .processing.panorama_localization import frame_identity
from .processing.panorama_mapping import panorama_pixel_to_ray


def failure_reason(error):
    if isinstance(error, TimeoutError):
        return "optical_visit_timeout"
    if isinstance(error, HTTPException):
        return "access_revoked" if error.status_code == 403 else (
            error.detail.get("code", "optical_visit_failed") if isinstance(error.detail, dict) else "optical_visit_failed")
    code = getattr(error, "code", str(error) if isinstance(error, ValueError) else "")
    return code if isinstance(code, str) and re.fullmatch(r"[a-z][a-z0-9_]{1,96}", code) else "optical_visit_failed"


def receipt(command_id, decision, reason="", *, event_focus_id=None):
    focus = {} if event_focus_id is None else dict(event_focus_id=event_focus_id, return_pending=False,
                                                   subject_verified=False)
    return dict(kind="optical_point", command_id=command_id, decision=decision, status="failed", reason=reason,
                physical_state="stopped", acknowledged_commands=0, commands=0, outbound_commands=0, return_commands=0, reservations=[],
                arrival_verified=False, movement_observed=False, photo_verified=False,
                return_verified=False, recovery_required=False, **focus)


def _photo_confirmed(photo):
    if photo.frame is None or photo.details.get("status") != "captured":
        raise PanoramaCaptureError(photo.details.get("reason") or "zoom_capture_failed")
    return photo


def _marker_error(lens, pose, alignment, center):
    point = wide_pixels([center], lens, pose["rotation_matrix"])[0]
    projected = alignment.matrix[:, :2] @ point + alignment.matrix[:, 2]
    return float(np.linalg.norm(projected - np.asarray(alignment.zoom_size) / 2))


class OpticalVisit:
    def __init__(self, owner, directory, record, zoom, localizer, path, digest, command_id, *,
                 plan=None, request=None, trial=None, control=None, target_provider=None,
                 original_valid=None, original=None, reservations=None, photo_deadline_monotonic=None,
                 event_focus_id=None, return_focus: OpticalFocus | None = None, observation=None):
        self.owner, self.service = owner, owner.panorama
        self.directory, self.record, self.zoom, self.localizer = directory, record, zoom, localizer
        self.path, self.digest, self.command_id = path, digest, command_id
        self.plan, self.trial, self.request = plan, trial, request
        self.control, self.callbacks = control, reservations
        self.target_provider, self.original_valid, self.original = target_provider, original_valid, original
        self.camera_id, self.source_id = record["camera_id"], record["source_id"]
        self.recovery = self.owner._recovery(self.camera_id)
        self.started = time.monotonic()
        self.deadline = self.started + (min(PHOTO_SECONDS, self.plan.destination["expires_at"] - time.time()) if plan else 60.)
        if plan and photo_deadline_monotonic is not None:
            if (type(photo_deadline_monotonic) not in (int, float) or not math.isfinite(photo_deadline_monotonic)
                    or photo_deadline_monotonic <= self.started):
                raise PanoramaCaptureError("optical_plan_expired")
            self.deadline = min(self.deadline, photo_deadline_monotonic)
        self.direct = bool((plan and plan.direct_area_ids) or (trial and trial.live_point))
        self.live_guard = self.direct or bool(trial and direct_duration(record) is not None)
        # The first command must still pass _revalidate against the photo
        # deadline. Do not cancel an in-flight live click at attachment expiry.
        self.motion_deadline = self.started + 30. if self.direct else self.deadline
        self.operation = _digest([self.digest, command_id])
        self.event_focus_id = event_focus_id
        self.return_focus = return_focus
        self.handoff = None
        self.decision = "return" if return_focus else plan.destination["decision"] if plan else "move" if trial else "recover"
        self.result = receipt(command_id, self.decision, event_focus_id=event_focus_id)
        if return_focus:
            self.result["physical_state"] = "unknown"
        self.reservations = self.result["reservations"]
        self.entry = dict(input=digest, command_id=command_id, binding_id=record["binding_id"],
                          revision=record["revision"], started_at=time.time(), checkpoints={},
                          origin="automatic" if plan or return_focus else "trial" if trial else "recovery")
        if event_focus_id:
            self.entry.update(event_focus_id=event_focus_id, decision=self.decision)
        self.pending = return_focus is not None
        self.returning = return_focus is not None
        self.recovering = None
        self.observation = observation
        self.nav = None
        self.alignment = None
        self.arrival_zoom = None
        self._last_guard_check = 0.
        self.guard_views = GuardViews(self.directory)
        self.guard_observation = None
        self.guard_files = (record.get("guard") or {}).get("images", {})

    def focus_state(self):
        if self.return_focus:
            return {**self.return_focus.state, "phase": "returning"}
        if not self.plan or not self.reservations:
            return None
        event = self.original["episode_id"]
        return dict(phase="returning" if self.returning else "moving", event_focus_id=self.event_focus_id,
                    occupancy_id=self.plan.subject[1], subject_id=event, event_id=event)

    def _mark(self, name, **evidence):
        self.entry["checkpoints"][name] = dict(seconds=time.monotonic() - self.started, **evidence)
        self.service._atomic(self.path, self.entry)
        log = getattr(self.service, "motion_log", None)
        if log is not None:
            details = {}
            if name == "finished" and "guard_projection" in self.entry:
                details["guard_projection"] = self.entry["guard_projection"]
            if name in {"home_failed", "arrival_failed"}:
                details.update({key: evidence[key] for key in ("phase", "reason", "timing") if key in evidence})
            if self.nav and name in {"home", "home_failed", "arrival", "arrival_failed", "return", "return_failed"}:
                # These are the scanner's existing readbacks, never an extra
                # request on the motor's critical path. Native units are not degrees.
                pose = self.nav.scanner.last_pose or {}
                details["readback"] = {key: pose[key] for key in ("pan", "tilt", "zoom", "native_pan", "native_tilt")
                                       if type(pose.get(key)) in (float, int) and math.isfinite(pose[key])}
                zoom = evidence.get("zoom") or {}
                details["zoom"] = {key: zoom[key] for key in (
                    "status", "sequence", "generation", "departure_comparison", "first_displacement_seconds",
                ) if key in zoom}
            log.record(
                "optical_visit", stage=name, operation_ref=motion_reference(self.operation),
                camera_id=self.camera_id, source_id=self.source_id, origin=self.entry["origin"],
                decision=self.decision, episode_ref=motion_reference((self.original or {}).get("episode_id")),
                session_ref=motion_reference(self.event_focus_id), binding_ref=motion_reference(self.record["binding_id"]),
                elapsed_seconds=self.entry["checkpoints"][name]["seconds"],
                reservation=evidence.get("command"), leg=evidence.get("leg"),
                **details,
                **{key: evidence[key] for key in ("error_pixels", "tolerance_pixels", "departure_error_pixels")
                   if key in evidence},
                **{key: self.result[key] for key in (
                    "status", "reason", "movement_observed", "photo_verified", "return_verified",
                    "return_reason", "recovery_required", "acknowledged_commands",
                ) if name == "finished" and key in self.result},
            )

    def _authorize(self):
        if self.request is not None:
            self.owner._authorize(self.request, self.camera_id)

    async def _current(self):
        self._authorize()
        record, _, _ = await self.owner.current({key: self.record[key] for key in SCOPE})
        if record != self.record:
            raise PanoramaCaptureError("optical_binding_changed")
        self._authorize()

    def _latest(self):
        target = self.target_provider()
        # A direct move consumes a fresh observation once, like a panorama click.
        # Only this visit can reuse that exact target until its plan expires.
        accepted = self.observation if self.direct and self.decision == "move" else None
        if accepted and target == accepted.target and _digest(target) == _digest(accepted.target):
            observation = accepted
        else:
            observation = self.owner.visual.parking.require(
                camera_id=self.camera_id, source_id=self.source_id, optical_observation=target)
            validate_observation(self.record, observation)
        if (observation.episode_id != self.original.get("episode_id")
                or self.original.get("camera_id") != self.camera_id or self.original.get("source_id") != self.source_id
                or self.original.get("category") != observation.target["subject_category"]
                or self.original.get("capture_instance") != observation.target["capture_instance"]
                or self.original.get("capture_generation") != observation.target["generation"]
                or self.original.get("frame_sequence", 0) > observation.target["sequence"]):
            raise PanoramaCaptureError("optical_subject_changed")
        self.plan.validate(observation)
        if self.plan.direct_area_ids:
            validate_direct_area(self.record, observation, self.plan.direct_area_ids)
        if self.nav and self.nav.guard_epoch != observation.motion_epoch:
            raise PanoramaCaptureError("tracking_capture_epoch_changed")
        return observation

    async def _original(self):
        if self.plan and await self.original_valid() is not True:
            raise PanoramaCaptureError("route_evidence_expired")

    async def _before_departure(self):
        await self._current()
        await self._original()
        if self.plan:
            self._last_guard_check = time.monotonic()
        self._mark("before_departure")

    def _revalidate(self):
        self._authorize()
        if not self.plan:
            return
        if time.monotonic() - self._last_guard_check >= MAXIMUM_OBSERVATION_AGE:
            raise PanoramaCaptureError("route_evidence_expired")
        observation = self._latest()
        if (observation.target["sequence"] < self.observation.target["sequence"]
                or time.monotonic() + (self.proof.remaining_duration if self.proof else 0.) >= self.deadline):
            raise PanoramaCaptureError("optical_plan_expired")
        if self.plan.direct_area_ids:
            # Keep the original mapped point. A stale or different subject, camera
            # epoch or area has already been rejected by _latest.
            return
        # A fresh sample is allowed to veto the trip, but cannot change the destination.
        result, computed = predict(self.record, self.localizer, observation,
                                   pose=self.origin, alignment=self.alignment)
        if (result["decision"] != "move" or not computed or
                computed[1].samples != self.proof.samples):
            raise PanoramaCaptureError("optical_target_changed")
        home, expected = self._views(observation, self.aim, self.proof.destination_alignment)
        if coverage_decision(home, expected, observation.target["subject_category"]):
            raise PanoramaCaptureError("optical_target_changed")
        self.observation = observation

    def _reserve(self, leg):
        returning = leg == "return"
        key = "return_commands" if returning else "outbound_commands"
        # A native guard needs one recall. Keep the same total trip budget.
        native = self.record.get("guard_point") and (self.direct or self.trial)
        limit = 2 * LEG_LIMIT - 1 if native and not returning else LEG_LIMIT
        deadline = self.motion_deadline if self.result["outbound_commands"] else min(self.deadline, self.motion_deadline)
        if (leg not in ("outbound", "return") or self.result[key] >= limit
                or self.result["commands"] >= 2 * LEG_LIMIT
                or (not returning and (self.result["return_commands"] or time.monotonic() >= deadline))
                or (returning and not self.result["outbound_commands"] and not self.return_focus)):
            raise PanoramaCaptureError("visual_navigation_budget_exhausted")
        if self.return_focus and (not returning or self.service._read(self.recovery) != self.return_focus.pending):
            raise PanoramaCaptureError("return_reference_unavailable")
        if self.callbacks:
            reserved = self.callbacks[int(returning)]()
        else:
            reserved = dict(command=len(self.reservations) + 1, returning=returning)
        if (not reserved or type(reserved.get("command")) is not int or reserved["command"] < 1
                or reserved.get("returning") is not returning or reserved["command"] in self.reservations
                or self.return_focus and reserved["command"] in self.return_focus.reservations):
            raise PanoramaCaptureError("command_budget_unavailable")
        if not self.pending:
            self.dispatched_at = time.monotonic()
            return_ray = self.record["guard"]["ray"] if self.direct else self.nav.guard_ray
            self.service._atomic(self.recovery, dict(binding_id=self.record["binding_id"], operation=self.operation,
                                                     command_id=self.command_id, origin=self.entry["origin"],
                                                     images=self.guard_files,
                                                     **({"event_focus_id": self.event_focus_id} if self.event_focus_id else {}),
                                                     guard_ray=list(return_ray)))
            self.pending = True
        self.reservations.append(reserved["command"])
        self.result[key] += 1
        self.result["commands"] += 1
        self.entry["reservations"] = self.reservations
        self._mark(f"reserved_{len(self.reservations)}", leg=leg, command=reserved["command"])
        return reserved

    def _views(self, observation, destination, alignment):
        subject = observation.target["subject_category"]
        args = dict(localizer=self.localizer, subject=subject, rays=observed_rays(observation))
        home = optical_view(**args, pose=self.origin, alignment=self.alignment)
        arrival = optical_view(**args, pose=destination, alignment=alignment, origin=self.origin)
        return home, arrival

    async def _attach(self, photo):
        frame = photo.frame
        instance, generation, sequence = frame_identity(frame["capture_evidence"])
        box = photo.details["source_bbox01"]
        image = frame["image"]
        height, width = image.shape[:2]
        crop = image[int(height * box[1]):int(np.ceil(height * box[3])),
                     int(width * box[0]):int(np.ceil(width * box[2]))]
        capture = dict(camera_id=self.camera_id, source_id=self.zoom["id"], capture_instance=instance,
                       capture_generation=generation, frame_sequence=sequence,
                       observed_at=frame["observed_at"], source_bbox01=box)
        await self._original()
        linked = await self.service.services.call(
            "occurrences.attach_capture", reference=self.original["reference"],
            evidence={k: v for k, v in self.original.items() if k != "reference"},
            attempt_id=self.operation, capture=capture, image=crop.copy())
        if not linked:
            raise PanoramaCaptureError("optical_capture_unavailable")
        self._mark("attached", evidence_id=linked, sequence=sequence, generation=generation)

    async def _subject(self, photo, pose, alignment):
        observation = self.observation
        policy = self.record["policy"]
        home, current = self._views(observation, pose, alignment)
        verified = await verify_optical_photo(
            observer=self.observer, photo=photo, subject=observation.target["subject_category"],
            view=current, home=home if self.decision == "move" else None,
            model_id=policy["model_id"], confidence=policy["confidence"], deadline=self.deadline,
            original_image=observation.image, original_bbox01=observation.image_box)
        if verified.details.get("subject_visibility_verified") is not True:
            self._mark("subject_rejected", zoom=verified.details)
            raise PanoramaCaptureError(verified.details.get("reason") or "zoom_subject_unconfirmed")
        if time.monotonic() > self.deadline:
            raise PanoramaCaptureError("zoom_photo_deadline")
        await self.nav.confirm_stopped()
        if self.event_focus_id:
            self.result["subject_verified"] = True
        self._mark("subject_verified", zoom=verified.details)
        await self._attach(verified)
        self.result["photo_verified"] = True

    async def _pair(self, navigation, observed, label):
        wide = navigation.last_frame
        started = time.monotonic()
        photo = await self.observer.photo(
            label, stopped_at=observed["stopped_at"], collect_pair=bool(
                self.plan and (label == "arrival" or self.decision == "guard")))
        sampled = time.monotonic()
        timing = dict(wide_age_at_request=started - observed["stopped_at"],
                      zoom_wait_seconds=sampled - started, wide_age_seconds=sampled - observed["stopped_at"])
        if photo.frame is not None and (received := photo.frame.get("received_monotonic")) is not None:
            timing["zoom_age_seconds"] = sampled - received
        phase = "capture"
        try:
            _photo_confirmed(photo)
            if label == "home" and timing["wide_age_seconds"] >= MAXIMUM_PAIR_AGE_SECONDS:
                phase = "renew_guard"
                observed = await navigation.renew_guard()
                wide = navigation.guard_frame
                timing["renewed_wide_age_seconds"] = time.monotonic() - observed["stopped_at"]
            phase = "alignment"
            options = {}
            if label == "home" and self.live_guard and not self.direct and self.decision == "move":
                # The exact guard pair must match in both images in _home
                # before this alignment can be used for any motor command.
                options["verified_alignment"] = alignment_from(self.record["guard"]["alignment"])
            alignment, evidence = await asyncio.to_thread(
                align_stopped_pair, wide=wide, zoom=photo.frame, stable=True, **options)
            if options:
                evidence["guard_alignment_reused"] = True
            phase = "stop"
            # The zoom capture can outlast an idle sample. While preparing
            # home, allow the existing fenced recheck before any command.
            await navigation.confirm_stopped(preparing_guard=label == "home")
        except PanoramaCaptureError as error:
            self._mark(label + "_failed", phase=phase, reason=error.code, timing=timing)
            raise
        self._mark(label, pair=evidence, zoom=photo.details, commands=observed["commands"],
                   timing=timing, capture=frame_identity(wide["capture_evidence"]))
        return photo, alignment, observed["frame_geometry"]

    async def _guard_references(self):
        binding, _ = await self.owner.visual.reference(self.camera_id, self.source_id, request=self.request)
        return [await self.owner.bound_guard(self.record, binding, self.request)]

    async def _recall_guard(self, navigator, ray):
        point, = await self._guard_references()
        await self.nav.confirm_stopped()
        return await self.service.visit_reference(
            self.nav.camera, navigator, point, ray, "route", self._guard_references)

    async def _outbound_references(self):
        binding, _ = await self.owner.visual.reference(self.camera_id, self.source_id, request=self.request)
        if not self.owner.matches_selection(self.record, binding):
            raise PanoramaCaptureError("source_panorama_changed")
        return await self.service.prepared_references(self.request, self.camera_id, self.source_id, binding)

    async def _recall_outbound(self, navigator, point):
        purpose = "approach" if self.direct or self.trial else "route"
        return await self.service.visit_reference(
            self.nav.camera, navigator, point, point["ray"], purpose, self._outbound_references)

    def _direction_scope(self, epoch):
        return (self.record["binding_id"], self.record["revision"], self.nav.response_binding, epoch)

    def _retain_trial_directions(self):
        # Even a short leg may have measured the sign of the axis. Never
        # promote those measurements to a response, duration or qualified mark.
        result = self.result
        if (not (self.trial or self.direct) or not result["return_verified"] or result["recovery_required"]
                or result["physical_state"] != "stopped" or not result["commands"]
                or result["commands"] != result["acknowledged_commands"]
                or result["reason"] not in {"", "visual_navigation_budget_exhausted"}):
            return
        epoch = (self.nav.scanner.last_stop_receipt or {}).get("motion_epoch")
        evidence = self.nav.navigator.observed_probe_directions()
        if type(epoch) is int and evidence:
            self.owner.trial_directions[self.camera_id] = (self._direction_scope(epoch), evidence)
            self.entry["retained_trial_directions"] = len(evidence)

    async def _home(self):
        saved = self.record.get("guard")
        guard_ray = saved["ray"] if saved else self.record.get("candidate_ray")
        if (not saved and guard_ray and self.decision != "recover"
                and self.nav.guard_epoch != self.record["candidate_epoch"]):
            raise PanoramaCaptureError("optical_guard_changed")
        if self.decision == "recover":
            self.recovering = self.service._read(self.recovery)
            if not self.recovering or self.recovering.get("binding_id") != self.record["binding_id"]:
                raise PanoramaCaptureError("optical_recovery_unavailable")
            guard_ray = self.recovering["guard_ray"]
            self.guard_files = self.recovering["images"]
        stopped = await self.nav.prepare_guard(None if self.direct else guard_ray)
        self.home, self.alignment, self.origin = await self._pair(self.nav, stopped, "home")
        frames = self.nav.guard_frame["image"], self.home.frame["image"]
        if not self.direct and (saved or self.decision == "recover"):
            self.guard_observation = await asyncio.to_thread(
                self.guard_views.check, *frames, originals=self.guard_files, alternate=(saved or {}).get("alternate"))
            self._mark("guard_verified", **self.guard_observation)
        if self.decision == "recover":
            await self.nav.confirm_stopped()
            self.result["return_verified"] = True
            return
        if self.trial or self.direct:
            prior = self.owner.trial_directions.pop(self.camera_id, None)
            if prior and prior[0] == self._direction_scope(self.nav.guard_epoch):
                self.nav.navigator.prior_probe_observations = prior[1]
        if not saved:
            self.guard_files = await asyncio.to_thread(self.guard_views.save, *frames)
        if self.plan:
            latest = self._latest()
            if not self.direct or self.decision != "move":
                self.observation = latest
            if frame_identity(self.nav.guard_frame["capture_evidence"])[:2] != frame_identity(
                    self.observation.capture_evidence)[:2]:
                raise PanoramaCaptureError("tracking_capture_epoch_changed")
            result, computed = project_observation(
                self.record, self.localizer, self.observation, pose=self.origin,
                alignment=self.alignment, direct_area_ids=self.plan.direct_area_ids)
            if result["decision"] != self.decision:
                raise PanoramaCaptureError("optical_target_changed")
            if self.decision == "guard":
                await self._subject(self.home, self.origin, self.alignment)
                return
            self.aim, self.proof = computed
            if self.proof and not self.nav.use_response([s["response"] for s in self.proof.samples],
                                         qualified_target=self.aim["ray"]):
                raise PanoramaCaptureError("visual_response_unavailable")
        else:
            self.center = panorama_pixel_to_ray(self.trial.u, self.trial.v)
            require_optical_ray(self.localizer, self.center)
            self.aim = optical_point(localizer=self.localizer, center_ray=self.center,
                                     origin=self.origin, alignment=self.alignment)
            self.home_error = _marker_error(self.localizer.lens, self.origin, self.alignment, self.center)
            if self.home_error <= MAXIMUM_LIVE_CENTER_ERROR_PIXELS + self.alignment.error_pixels:
                raise PanoramaCaptureError("route_home_already_covers")
        if self.record.get("guard_point"):
            point, = await self._guard_references()
            calibration = alignment_from(saved["alignment"]) if self.direct else self.alignment
            await self.nav.prepare_preset(point, return_magnification(calibration),
                                          return_guard=saved if self.direct else None)
            if self.direct and self.plan:
                self.nav.plan_live_point(self.aim["ray"])
                self._mark("direct_point")
            elif self.plan and self.proof.uses_preset:
                for samples in qualified_marks(self.record):
                    if self.nav.prepare_refinement([sample["response"] for sample in samples]):
                        break
            if self.trial or self.plan.direct_area_ids or self.proof.uses_preset:
                self.nav.plan_preset(self.aim["ray"], await self._outbound_references(), self._recall_outbound)
        self.observer.begin_outbound(point=True)

    async def _arrival(self):
        try:
            arrived = await self.nav.outbound(self.aim["ray"])
        finally:
            self.result["movement_observed"] = self.nav.movement_observed
        self.result.update(arrival_verified=True, movement_observed=arrived["movement_observed"])
        self._mark("arrival_stopped", error=arrived["center_error_pixels"])
        photo, self.arrival_alignment, pose = await self._pair(self.nav, arrived, "arrival")
        self.photo_seconds = photo.frame["received_monotonic"] - self.started
        if self.plan:
            self.arrival_zoom = photo.frame["image"]
            await self._subject(photo, pose, self.arrival_alignment)
        else:
            error = _marker_error(self.localizer.lens, pose, self.arrival_alignment, self.center)
            self.error = pose_error_pixels(self.localizer.lens, {**pose,
                                          "center_error_pixels": arrived["center_error_pixels"]})
            tolerance = (self.error * np.linalg.norm(self.arrival_alignment.matrix[0, :2])
                         + self.arrival_alignment.error_pixels)
            confirmed = np.isfinite(error) and error <= tolerance and error + tolerance < self.home_error
            self._mark("marker_verified" if confirmed else "marker_rejected",
                       error_pixels=error if np.isfinite(error) else None,
                       tolerance_pixels=float(tolerance) if np.isfinite(tolerance) else None,
                       departure_error_pixels=self.home_error)
            if not confirmed:
                raise PanoramaCaptureError("zoom_point_unconfirmed")
            self.result["photo_verified"] = True

    def _return_images(self):
        return tuple(self.guard_views.original(name, self.guard_files) for name in ("wide", "zoom"))

    async def _return(self):
        self.returning = True
        if self.return_focus:
            await self.nav.resume_return(self.return_focus.reference)
            # A small movement through the device app may only be apparent on the telephoto.
            recent = _photo_confirmed(await self.observer.photo(
                "held", stopped_at=self.nav.last_frame["received_monotonic"]))
            reference = await asyncio.to_thread(ViewReference, self.return_focus.arrival_zoom)
            matched = await asyncio.to_thread(reference.compare, recent.frame["image"])
            if not matched.confirmed:
                raise PanoramaCaptureError("visual_origin_changed")
            magnification = self.return_focus.magnification
        else:
            magnification = return_magnification(self.alignment)
        if self.record.get("guard_point"):
            options = {}
            if self.direct or (self.return_focus and self.return_focus.reference.preset_return):
                guard = self.record["guard"]
                wide, zoom = await asyncio.to_thread(self._return_images)
                self.observer.return_reference = zoom
                options["preset_guard"] = (guard["ray"], wide)
            returned = await self.nav.return_to_guard(magnification=magnification, recall=self._recall_guard, **options)
        else:
            returned = await self.nav.return_to_guard(magnification=magnification)
        photo = await self.observer.photo("return", stopped_at=returned["stopped_at"])
        try:
            _photo_confirmed(photo)
        except PanoramaCaptureError:
            self._mark("return_failed", zoom=photo.details, displacement=returned.get("displacement"))
            raise
        await self.nav.confirm_stopped()
        if not returned["wide_return_confirmed"] or not photo.details.get("departure_view_confirmed"):
            raise PanoramaCaptureError("return_framing_unconfirmed")
        self._mark("return", zoom=photo.details, displacement=returned.get("displacement"))
        if self.return_focus:
            self.result["movement_observed"] = returned["movement_observed"]
        self.result["return_verified"] = True

    def _record_trial(self):
        guard = self.record.setdefault("guard", dict(ray=list(self.nav.guard_ray), images=self.guard_files,
            rotation_matrix=self.origin["rotation_matrix"], alignment=alignment_data(self.alignment)))
        point = [self.trial.u, self.trial.v]
        sample = dict(id=self.operation, point=point, response=self.nav.export_response(),
                      pixel=guard_pixel(self.localizer.lens, guard["rotation_matrix"], self.center),
                      photo_seconds=self.photo_seconds, error_pixels=self.error,
                      preparation_seconds=self.dispatched_at - self.started,
                      arrival_alignment=alignment_data(self.arrival_alignment))
        if self.guard_observation:
            alternate = self.guard_views.review(
                self.nav.guard_frame["image"], self.home.frame["image"], observation=self.guard_observation,
                previous=guard.get("alternate"))
            if alternate:
                guard["alternate"] = alternate
        self.record["trials"].append(sample)
        self.record["trials"] = self.record["trials"][-90:]
        self.service._atomic(self.directory / "binding.json", self.record)

    @asynccontextmanager
    async def _suspend_trial(self):
        if self.plan or self.return_focus:
            yield
            return
        state = await self.service.services.call("cameras.control.automation_suspension",
                                                 camera_id=self.camera_id, action="manual")
        try:
            yield
        finally:
            await self.service.services.call("cameras.control.automation_suspension",
                camera_id=self.camera_id, action="finish", revision=state["revision"],
                stopped=self.nav is not None and self.nav.scanner.physical_state == "stopped")

    async def _handoff(self):
        """The recovery marker was armed before motion. Extend it before releasing capture."""
        await self._current()
        await self._original()
        reference = await self.nav.detach_return()
        pending = self.service._read(self.recovery) or {}
        if pending.get("operation") != self.operation or pending.get("event_focus_id") != self.event_focus_id:
            raise PanoramaCaptureError("return_reference_unavailable")
        state = {**self.focus_state(), "phase": "holding"}
        pending.update(**state, revision=self.record["revision"], motion_epoch=reference.stop["motion_epoch"],
                       record_digest=_digest(self.record))
        handoff = OpticalFocus(
            {key: self.record[key] for key in SCOPE}, dict(self.control), pending, state, tuple(self.reservations),
            reference, self.home.frame["image"].copy(), self.arrival_zoom.copy(), self.arrival_alignment,
            return_magnification(self.alignment))
        self.service._atomic(self.recovery, pending)
        self._mark("holding", **state)
        self.handoff = handoff

    async def _outbound(self):
        try:
            async with asyncio.timeout_at(self.motion_deadline) as timeout:
                await self._home()
                if self.decision == "move":
                    # _reserve still closes outbound dispatch at the original deadline.
                    # A reserved move needs its bounded stop observation and final frame
                    # before the return can decide whether it still owns this view.
                    if self.direct:
                        timeout.reschedule(self.motion_deadline + ATTEMPT_SECONDS + ENDPOINT_COMMIT_MAX_SECONDS)
                    await self._arrival()
        except Exception as error:
            # Arrival on both lenses is independent of recognition and attachment.
            if not self.event_focus_id or self.arrival_zoom is None:
                raise
            self.result["photo_reason"] = failure_reason(error)
        if self.event_focus_id and self.arrival_zoom is not None:
            await self._handoff()

    @asynccontextmanager
    async def _observe_zoom(self, camera):
        self.observer = ZoomObserver(
            camera.capture_service, camera.dependencies, camera_id=self.camera_id,
            source_id=self.zoom["id"], owner_id="optical-point:" + self.operation,
            **({"return_reference": self.return_focus.departure_zoom} if self.return_focus else {}),
            width=self.zoom.get("width") or 0, height=self.zoom.get("height") or 0, fps=self.zoom.get("fps"))
        await self.observer.open()
        try:
            yield
        finally:
            await self.observer.close()

    async def _perform(self):
        _, camera, _ = await self.owner.visual.sources._context(self.camera_id, self.source_id, self.request)
        if self.trial and self.direct and direct_duration(self.record) is None:
            raise PanoramaCaptureError("attention_physical_qualification_required")
        if self.plan:
            await self._original()
            self.observation = self._latest()

        def prepared(stage):
            # Cumulative barriers, including any time waiting to join concurrent reads.
            self.entry.setdefault("preparation_seconds", {})[stage] = time.monotonic() - self.started

        def stable_guard(epoch, frame):
            view = self.owner.visual.parking.observed_view(self.camera_id, self.source_id)
            if not view:
                return False
            ray = view.ray if self.direct else self.record["guard"]["ray"]
            return view.confirms(self.record["reference"], ray, epoch, frame)

        async with self._suspend_trial(), borrowed_optical_navigation(
            self.service, camera_id=self.camera_id, source_id=self.source_id, localizer=self.localizer,
            borrowed_control=self.control, job_id=self.operation, directory=self.path.parent / self.operation,
            camera_settings=camera, maximum_commands=2 * LEG_LIMIT, check_control=self._authorize,
            reserve=self._reserve, revalidate=self._revalidate, before_departure=self._before_departure,
            discovery_binding={key: self.record[key] for key in SCOPE},
            prefer_preset=bool(self.record.get("guard_point")) and not (self.plan and self.plan.prepare_pulse),
            observe_zoom=self._observe_zoom, prepared=prepared,
            read_departure_position=not (self.direct or self.return_focus),
            stable_guard=stable_guard if self.live_guard else None,
        ) as navigation:
            self.nav = navigation
            navigation.scanner.replay_storage_guard = lambda: self.service.replay_capacity(self.owner.root)
            try:
                if self.return_focus:
                    await self._return()
                else:
                    await self._outbound()
            except PresetDispatchBlocked:
                # Keep the reservation and marker until the scanner has drained
                # its Stop. A veto on the first recall has no endpoint to undo.
                if self.direct and self.event_focus_id and self.result["commands"] == 1 and not self.return_focus:
                    self.pending = False
                raise
            finally:
                if self.pending and not self.return_focus and not self.handoff:
                    # The photo deadline must never cancel a verified, still-owned return.
                    try:
                        await self._return()
                    except Exception as error:
                        self.result["return_reason"] = failure_reason(error)

    async def _confirm_recovery(self):
        # The supervised control lease must be closed before reconciling the automatic session.
        self._authorize()
        pending = self.recovering
        if (not pending or not self.result["return_verified"] or self.nav.scanner.physical_state != "stopped"
                or self.service._read(self.recovery) != pending):
            raise PanoramaCaptureError("optical_recovery_unavailable")
        if pending.get("origin") == "automatic":
            name = "ptz_attention.optical_recovery_confirmed"
            if not self.owner.services.has(name) or await self.owner.services.call(
                name, **{key: self.record[key] for key in SCOPE}, command_id=pending["command_id"],
                return_verified=True, physical_state="stopped",
            ) is not True:
                raise PanoramaCaptureError("return_cleanup_required")
        elif pending.get("origin") != "trial":
            raise PanoramaCaptureError("optical_recovery_unavailable")
        if self.service._read(self.recovery) != pending:
            raise PanoramaCaptureError("optical_recovery_unavailable")
        self.recovery.unlink()

    async def run(self):
        self._mark("requested")
        try:
            await self._perform()
            if self.pending and not self.result["return_verified"] and not self.handoff:
                raise PanoramaCaptureError(self.result.get("return_reason") or "route_return_unconfirmed")
            if self.handoff:
                self.result["return_pending"] = True
            if self.decision == "recover":
                await self._confirm_recovery()
            if self.trial and not self.direct:
                await asyncio.to_thread(self._record_trial)
            self.result["status"] = "completed"
        except Exception as error:
            self.result["reason"] = failure_reason(error)
            if (isinstance(error, PresetDispatchBlocked) and not self.pending and self.nav
                    and self.result["outbound_commands"] == 1 and not self.result["movement_observed"]
                    and self.nav.scanner.physical_state == "stopped"):
                self.result["departure_not_sent"] = True
        finally:
            if (self.result.get("departure_not_sent")
                    or self.pending and self.result["return_verified"] and self.nav.scanner.physical_state == "stopped"):
                marker = self.service._read(self.recovery) or {}
                if (marker == self.return_focus.pending if self.return_focus else marker.get("operation") == self.operation):
                    self.recovery.unlink(missing_ok=True)
            self.result["recovery_required"] = self.recovery.exists() and not self.result.get("return_pending")
            if self.nav:
                scanner = self.nav.scanner
                for key in ("preset_selection", "guard_projection"):
                    if "optical_" + key in scanner.checkpoint:
                        self.entry[key] = scanner.checkpoint["optical_" + key]
                self.result["physical_state"] = scanner.physical_state
                self.entry["observation_timings"] = [
                    {key: timing[key] for key in ("stage", "commands", "elapsed_seconds", "initial_frame_age_seconds",
                                                   "final_frame_age_seconds", "status", "reason") if key in timing}
                    for timing in scanner.checkpoint.get("navigation_observation_timings", ())
                ]
                attempts = scanner.checkpoint.get("diagnostics", {}).get("attempts", ())
                movements = [step for step in attempts if step.get("kind") == "movement"]
                if not movements:
                    movements = [dict(step.get("movement_observation") or {},
                                      motion_velocity_updates=step.get("velocity_updates", ()))
                                 for step in self.nav.navigator.trace]
                self.result["acknowledged_commands"] = sum(
                    int(step.get("command_outcome") == "accepted" and bool(step.get("command_receipt")))
                    + sum(update.get("acceptance_confirmed") is True
                          for update in step.get("motion_velocity_updates", ()))
                    for step in movements)
                self.entry["navigation"] = [
                    {key: step[key] for key in ("kind", "axis", "amount", "speed", "response_direction", "state",
                                                 "response_pixel_delta", "panorama_shift_radians",
                                                 "probe_direction_decision", "elapsed_seconds", "purpose",
                                                 "failure_code", "transition_observation_error", "arrival_verified")
                     if key in step} for step in self.nav.navigator.trace
                ]
                self._retain_trial_directions()
            self.result["elapsed_seconds"] = time.monotonic() - self.started
            self.entry["result"] = self.result
            self._mark("finished")
            if self.result.get("return_pending"):
                self.owner.holding[self.camera_id] = self.handoff
        return self.result
