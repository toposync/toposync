"""Internal, lease-bound use of a supervised, approved pair of presets."""

from __future__ import annotations

import asyncio
import math
import time
from collections.abc import Awaitable, Callable
from copy import deepcopy
from dataclasses import dataclass

import cv2
import numpy as np
from fastapi import HTTPException

from .panorama import PanoramaService, _digest, _pending_return
from .panorama_capture import PanoramaCaptureError
from .panorama_navigation import MAXIMUM_LIVE_CENTER_ERROR_PIXELS
from .panorama_route_coverage import LensAlignment, pose_error_pixels, predicted_coverage, reference_alignment
from .panorama_routes import (
    _MAX_OUTBOUND_SECONDS, _REQUIRED_PASSES, AttentionRoutes, RouteRun, _points,
    _zoom_path, _zoom_proven,
)
from .processing.panorama_localization import frame_identity

_SCOPE = ("camera_id", "source_id", "composition_id", "element_id", "job_id", "route_id")
_REVISIONS = ("revision", "route_revision")


def _reason(error):
    if isinstance(error, HTTPException) and isinstance(error.detail, dict):
        return error.detail.get("code", "capture_failed")
    return getattr(error, "code", "capture_failed")


def _proof(service, job, route, lens):
    """Resolve only server-owned files. Never take calibration or photos from the event."""
    source = route.get("zoom_source_id")
    trials = route["trials"]
    if (not source or not route.get("zoom_gain_confirmed") or not route.get("_navigation_binding")
            or len(trials) != _REQUIRED_PASSES or route["consecutive_passes"] < _REQUIRED_PASSES):
        raise PanoramaCaptureError("route_not_ready")
    worst = 0.
    errors = [0., 0.]
    for trial in trials:
        duration = trial.get("outbound_seconds")
        if (trial["status"] != "passed" or trial.get("stop_confirmed") is not True
                or type(duration) not in (int, float) or not 0 < duration < _MAX_OUTBOUND_SECONDS
                or not _zoom_proven(trial, source)):
            raise PanoramaCaptureError("route_not_ready")
        arrival = trial["stages"][1]
        photo_time = arrival.get("photo_seconds", duration + arrival["zoom"].get("elapsed_seconds", 0))
        if type(photo_time) not in (int, float) or not duration <= photo_time < _MAX_OUTBOUND_SECONDS:
            raise PanoramaCaptureError("route_too_slow")
        worst = max(worst, photo_time)
        for command, stage in enumerate(trial["stages"]):
            error = stage.get("center_error_pixels")
            if (stage.get("commands") != command or type(error) not in (int, float)
                    or not 0 <= error <= MAXIMUM_LIVE_CENTER_ERROR_PIXELS):
                raise PanoramaCaptureError("route_not_ready")
            index = int(stage["stage"] == "arrival")
            errors[index] = max(errors[index], pose_error_pixels(lens, stage))
            if (stage["source_id"] != job["source_id"] or not _zoom_path(service, job, stage.get("image_url"))
                    or not _zoom_path(service, job, stage["zoom"]["image_url"])):
                raise PanoramaCaptureError("zoom_reference_unavailable")
    pairs = []
    for stage in trials[-1]["stages"][:2]:
        wide = _zoom_path(service, job, stage["image_url"])
        zoom = _zoom_path(service, job, stage["zoom"]["image_url"])
        if not wide or not zoom:
            raise PanoramaCaptureError("zoom_reference_unavailable")
        alignment = reference_alignment(wide, zoom)
        if (list(alignment.zoom_size) != route.get("_zoom_dimensions")
                or alignment.wide_size != (lens["width"], lens["height"])):
            raise PanoramaCaptureError("zoom_source_changed")
        pairs.append(alignment)
    return worst, pairs, errors


@dataclass
class _Plan:
    service: PanoramaService
    job: dict
    route: dict
    points: tuple[dict, dict]
    lens: dict
    alignments: list[LensAlignment]
    duration: float
    pose_errors: list[float]

    def coverage(self, target):
        if not isinstance(target, dict):
            raise PanoramaCaptureError("attention_interest_expired")
        point, subject = target.get("world_anchor"), target.get("subject_type")
        if (subject not in ("person", "car") or not isinstance(point, dict)
                or any(type(point.get(key)) not in (int, float) or not math.isfinite(point[key]) for key in ("x", "z"))):
            raise PanoramaCaptureError("invalid_target")
        self.service._target(self.job, point)
        region = np.float32([[v["x"], v["z"]] for v in self.route["region"]])
        if cv2.pointPolygonTest(region, (float(point["x"]), float(point["z"])), False) <= 0:
            raise PanoramaCaptureError("route_target_outside_region")
        framing = target.get("framing")
        rays = self.service._attention_framing_rays(self.job, framing)
        if framing.get("boundary_contact") is not False:
            raise PanoramaCaptureError("route_framing_incomplete")
        if not 0 <= time.time() - framing["published_at"] < 1.25:
            raise PanoramaCaptureError("route_observation_expired")
        return predicted_coverage(subject, rays, self.lens, self.points, self.alignments,
                                  pose_errors=self.pose_errors)

    def check(self, target):
        coverage = self.coverage(target)
        if coverage["reason"]:
            raise PanoramaCaptureError(coverage["reason"])
        return coverage

    def destination(self):
        ray = np.asarray(self.points[1]["ray"], dtype=float)
        if ray.shape != (3,) or not np.isfinite(ray).all() or abs(np.linalg.norm(ray) - 1) > 1e-6:
            raise PanoramaCaptureError("route_points_changed")
        return {"status": "ready", "attention_qualified": True, "job_id": self.job["id"],
                **{key: self.job[key] for key in ("camera_id", "source_id", "composition_id", "element_id", "revision")},
                "route_id": self.route["id"], "route_revision": self.route["revision"],
                "ray": ray.tolist(), "outbound_seconds": self.duration}


class _ApprovedRun(RouteRun):
    """Use the same two native recalls and final Stop proof as the supervised trial."""

    def __init__(self, plan, command_id, control, provider, original_valid, reservations):
        route = deepcopy(plan.route)
        route.setdefault("_zoom_reference_images", {
            stage["stage"]: stage["zoom"]["image_url"] for stage in route["trials"][-1]["stages"][:2]})
        route["trials"].append({"id": command_id, "reason": "", "stages": []})
        rays = [plan.service._target(plan.job, vertex)["ray"] for vertex in route["region"]]
        super().__init__(plan.service, None, plan.job, route, *plan.points, rays, started=time.monotonic())
        self.plan, self.control = plan, control
        self.provider, self.reservations = provider, reservations
        self.original_valid = original_valid
        self.observation = None
        self.target_evidence = None
        self.coverage = None
        self.blocked_command = None

    def _target(self):
        target = self.provider()
        self.coverage = self.plan.check(target)
        observed = frame_identity(target["framing"])
        if self.observation and (observed[:2] != self.observation[:2] or observed[2] < self.observation[2]):
            raise PanoramaCaptureError("tracking_capture_epoch_changed")
        if self.target_evidence and self.target_evidence["subject_type"] != target["subject_type"]:
            raise PanoramaCaptureError("route_subject_changed")
        self.observation = observed
        self.target_evidence = {key: target["framing"][key] for key in
                                ("camera_id", "source_id", "capture_instance", "generation", "sequence", "published_at")}
        self.target_evidence["subject_type"] = target["subject_type"]

    async def _verify_origin(self, navigator, origin):
        scanner = navigator.scanner
        if not await self.service._attention_stopped_control(self.job, self.control):
            raise PanoramaCaptureError("control_lost")
        await self._check_stop(scanner)
        before = frame_identity(scanner.last_frame["capture_evidence"])
        scanner.last_frame = await scanner.refresh_stopped_frame()
        evidence = await navigator.verify_stopped_view(origin["ray"], destination=origin["destination"], after=before)
        if not self._distinguishable("home" if origin is self.home else "arrival", evidence):
            raise PanoramaCaptureError("route_views_overlap")
        await self._check_stop(scanner)
        if origin is self.home:
            pose = evidence["frame_geometry"]
            self.plan.pose_errors[0] = max(self.plan.pose_errors[0], pose_error_pixels(self.plan.lens, {
                **pose, "center_error_pixels": evidence["measurement"]["center_error_pixels"]}))
        return scanner.last_frame["received_monotonic"]

    async def _visit(self, navigator, point):
        scanner = navigator.scanner
        returning = point is self.home
        # Recheck the stopped origin after photography. No recall is allowed to obtain it.
        observed_at = await self._verify_origin(navigator, self.sector if returning else self.home)
        if not returning:
            # A privacy revision or deletion during preparation revokes departure.
            # It can never prevent a safe return from a verified sector.
            try:
                valid = await self.original_valid()
            except Exception:
                valid = False
            if valid is not True:
                raise PanoramaCaptureError("route_evidence_expired")

        def dispatch():
            try:
                scanner._check()
                if not 0 <= time.monotonic() - observed_at <= 1:
                    raise PanoramaCaptureError("panorama_frame_not_recent")
                if self.job.get("_attention_routes", {}).get(self.route["id"]) != self.plan.route:
                    raise PanoramaCaptureError("route_points_changed")
                if not returning:
                    if not self.service._attention_qualified(self.job):
                        raise PanoramaCaptureError("attention_physical_qualification_required")
                    self._target()
                    current = frame_identity(scanner.last_frame.get("capture_evidence"))
                    if not current or current[:2] != self.observation[:2]:
                        raise PanoramaCaptureError("tracking_capture_epoch_changed")
            except Exception:
                self.blocked_command = 2 if returning else 1
                raise

        dispatch()
        # The navigator also checks during movement. Only the transport guard
        # may require the observation from before the same camera head moved.
        scanner.camera.dispatch_guard = dispatch
        navigator.command_reservation = self.reservations[int(returning)]
        # The scanner checks this exact verified frame against the last image
        # before issuing the command, including waits for native metadata.
        navigator.route_origin_frame = scanner.last_frame
        try:
            return await super()._visit(navigator, point)
        except PanoramaCaptureError as error:
            if error.code == "correction_precondition_changed":
                self.blocked_command = 2 if returning else 1
            raise
        finally:
            navigator.route_origin_frame = None

    async def run(self, navigator, navigation_binding):
        if self.route["_navigation_binding"] != navigation_binding:
            raise PanoramaCaptureError("return_binding_unverified")
        try:
            await super().run(navigator, navigation_binding)
        except BaseException:
            if not navigator.commands or self.blocked_command == 1:
                # A positively vetoed departure needs no recovery move.
                for key in ("route_id", "initial_path", "route_return_reserved"):
                    navigator.scanner.checkpoint.pop(key, None)
                await navigator.scanner._persist()
            raise


def _result(command_id, reason, *, run=None, stopped=False):
    stages = run.trial["stages"] if run else []
    trace = (run.job.get("_attention_navigation_trace") or {}) if run else {}
    trace = trace if trace.get("command_id") == command_id else {}
    steps = trace.get("navigation_commands", [])
    attempts = [attempt for attempt in trace.get("diagnostics", {}).get("attempts", [])
                if attempt.get("kind") == "movement"]
    # A persisted reservation is not a transport acknowledgement. Unknown
    # replies still count against the command limit and never permit retries.
    receipts = [{key: attempt[key] for key in ("command_outcome", "command_receipt", "command_failure_code")
                 if key in attempt} for attempt in attempts]
    count = max(len(steps), len(attempts), max((s["commands"] for s in stages), default=0))
    if run and run.blocked_command == count and (len(receipts) < count or not receipts[-1].get("command_receipt")):
        count -= 1
    pending = bool(run and _pending_return(run.job))
    arrival = any(stage["stage"] == "arrival" for stage in stages)
    returned = stopped and not pending and any(stage["stage"] == "return" for stage in stages)
    if not reason and (not arrival or not returned or count != 2):
        reason = "route_return_unconfirmed"
    if not reason and not _zoom_proven(run.trial, run.route["zoom_source_id"]):
        reason = "zoom_capture_failed"
    return {"command_id": command_id, "status": "failed" if reason else "completed",
            "reason": reason, "arrival_verified": arrival, "return_verified": returned,
            "commands": count, "command_evidence": receipts, "stages": stages,
            "coverage": run.coverage if run else None,
            "target_evidence": run.target_evidence if run else None,
            "physical_state": "stopped" if stopped else "unknown", "recovery_required": pending or not stopped}


class ApprovedRoutes:
    def __init__(self, routes: AttentionRoutes):
        self.routes, self.service = routes, routes.service
        self._executing: set[str] = set()

    def _job(self, context):
        if (not isinstance(context, dict)
                or any(not isinstance(context.get(key), str) or not context[key].strip() for key in _SCOPE)
                or any(type(context.get(key)) is not int or context[key] < 1 for key in _REVISIONS)):
            raise PanoramaCaptureError("invalid_target")
        job = self.service._job(context["camera_id"], context["job_id"], context["revision"])
        if any(job.get(key) != context[key] for key in ("source_id", "composition_id", "element_id")):
            raise PanoramaCaptureError("panorama_reference_changed")
        return job

    async def _plan(self, context, job):
        if not self.service._attention_qualified(job):
            raise PanoramaCaptureError("attention_physical_qualification_required")
        refs = await self.routes._references(None, job)
        sources = await self.service.zoom_sources(job["camera_id"], job["source_id"])
        route = job.get("_attention_routes", {}).get(context["route_id"])
        if job["id"] not in self._executing and (_pending_return(job) or job.get("stop_confirmed") is not True):
            raise PanoramaCaptureError("return_cleanup_required")
        if (not route or route.get("status") != "approved" or route["revision"] != context["route_revision"]
                or not self.routes._current(route, job, refs, sources)):
            raise PanoramaCaptureError("route_not_ready")
        points = _points(route, refs)
        localizer = await self.service.reference_localizer(job["camera_id"], job["source_id"], job["source_panorama"])
        route = deepcopy(route)
        duration, pairs, errors = await asyncio.to_thread(_proof, self.service, job, route, localizer.lens)
        if (job.get("_attention_routes", {}).get(context["route_id"]) != route or self._job(context) is not job):
            raise PanoramaCaptureError("route_not_ready")
        return _Plan(self.service, job, route, points, localizer.lens, pairs, duration, errors)

    async def check(self, **context):
        """Check the approved proofs and warm optical calibration without granting any motion."""
        return await self._resolve(context, check_only=True)

    async def resolve(self, *, target, **context):
        return await self._resolve(context, target=target)

    async def _resolve(self, context, *, target=None, check_only=False):
        try:
            if context.keys() != set(_SCOPE + _REVISIONS):
                raise PanoramaCaptureError("invalid_target")
            job = self._job(context)
            # This read must remain available for newer observations while
            # the executor owns the reference lock and verifies the origin.
            plan = await self._plan(context, job)
            if check_only:
                return plan.destination()
            coverage = plan.coverage(target)
            if coverage["reason"]:
                return {"status": "unavailable", "reason": coverage["reason"], "coverage": coverage}
            return {**plan.destination(), "coverage": coverage}
        except (HTTPException, PanoramaCaptureError, OSError, ValueError, TypeError, KeyError, cv2.error) as error:
            return {"status": "unavailable", "reason": _reason(error)}

    async def execute(self, *, destination, lease_id, fence, command_id, target_provider,
                      original_valid: Callable[[], Awaitable[bool]],
                      command_reservation=None, return_command_reservation=None):
        reservations = command_reservation, return_command_reservation
        if (not isinstance(command_id, str) or not command_id.strip() or len(command_id) > 512
                or not isinstance(lease_id, str) or not lease_id.strip() or type(fence) is not int or fence < 1
                or not callable(target_provider) or not callable(original_valid)
                or (reservations != (None, None) and not all(map(callable, reservations)))):
            return _result(command_id, "invalid_target")
        control = {"lease_id": lease_id, "fence": fence}
        try:
            job = self._job(destination)
            async with self.routes._exclusive(job):
                path = self.service.attention_operation_path(job, command_id)
                digest = _digest({key: destination[key] for key in (*_SCOPE, *_REVISIONS, "ray")})
                if path.exists():
                    previous = self.service._read(path) or {}
                    if previous.get("entry", {}).get("route_digest") == digest and previous.get("result"):
                        return deepcopy(previous["result"])
                    return _result(command_id, "route_key_conflict")
                plan = await self._plan(destination, job)
                if not await self.service._attention_stopped_control(job, control):
                    return _result(command_id, "control_lost")
                if any(destination.get(key) != value for key, value in plan.destination().items()):
                    return _result(command_id, "panorama_reference_changed", stopped=True)
                run = _ApprovedRun(plan, command_id, control, target_provider, original_valid, reservations)
                entry = {"command_id": command_id, "started_at": time.time(), "route_digest": digest,
                         "route_id": plan.route["id"], "route_revision": plan.route["revision"]}
                job["_attention_entry_history"] = [*job.get("_attention_entry_history", []), entry][-8:]
                self.service._save(job)
                self._executing.add(job["id"])
                try:
                    return await self._execute(run, command_id)
                finally:
                    self._executing.remove(job["id"])
        except (HTTPException, PanoramaCaptureError, OSError, ValueError, TypeError, KeyError, cv2.error) as error:
            return _result(command_id, _reason(error))

    async def _execute(self, run, command_id):
        job = run.job
        reason = ""
        try:
            run._target()
            await self.service._visual_operation_with_pinned_reference(
                None, job, None, borrowed_control=run.control, attention_command_id=command_id,
                route_trial=run, maximum_commands=2)
            reason = run.trial["reason"]
        except asyncio.CancelledError:
            reason = "capture_cancelled"
            raise
        except Exception as error:
            reason = _reason(error)
        finally:
            if run.zoom is not None:
                try:
                    await run.zoom.close()
                except Exception:
                    reason = reason or "zoom_capture_failed"
            stopped = bool(job.get("stop_confirmed") and await self.service._attention_stopped_control(job, run.control))
            result = _result(command_id, reason, run=run, stopped=stopped)
            job["_attention_navigation_result"] = deepcopy(result)
            self.service._save(job)
        return result
