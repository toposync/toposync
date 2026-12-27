"""Opt-in optical attention and authenticated point trials on an active source panorama."""

from __future__ import annotations

import re
import time
import uuid
from collections import OrderedDict
from contextlib import asynccontextmanager
from copy import deepcopy

import cv2
from fastapi import HTTPException, Request

from .panorama import _digest, _error
from .panorama_capture import PanoramaCaptureError
from .panorama_navigation import select_prepared_preset
from .panorama_optical_bindings import (
    LEG_LIMIT, SCOPE, BindPoint, PointRevision, PointTrial, direct_duration, measured_marks, pipeline_binding, qualification, qualification_progress,
    same_pipeline_binding, source_reference,
)
from .panorama_optical_decision import (
    PHOTO_SECONDS, PointPlan, predict, same_subject, validate_observation_binding, validate_observation_freshness,
)
from .panorama_optical_focus import OpticalFocus
from .panorama_optical_navigation import stopped_epoch
from .panorama_optical_photo import DETECTOR_SERVICE
from .panorama_optical_visit import OpticalVisit, failure_reason, receipt
from .panorama_routes import _zoom_source

_PREFIX = "/api/cameras/cameras/{camera_id}/sources/{source_id}/optical-points"
_EXPECTED = (PanoramaCaptureError, HTTPException, KeyError, TypeError, ValueError, OSError, cv2.error)


def _control(lease_id, fence, command_id, event_focus_id):
    if (not isinstance(lease_id, str) or not lease_id or type(fence) is not int or fence < 1
            or not isinstance(command_id, str) or not 1 <= len(command_id) <= 512
            or event_focus_id is not None and (
                not isinstance(event_focus_id, str) or not 1 <= len(event_focus_id) <= 512)):
        raise PanoramaCaptureError("invalid_target")
    return dict(lease_id=lease_id, fence=fence)


def _focus_binding(record, binding):
    return isinstance(binding, dict) and bool(binding) and (record.get("policy") or {}).get("event_focus") == binding


def _selection(binding):
    """Bind to the exact geometry and crop, independent of a no-op crop save."""
    effective = dict(binding)
    effective.pop("crop_revision", None)
    if isinstance(effective.get("crop"), dict):
        effective["crop"] = {k: float(v) for k, v in effective["crop"].items()}
    return _digest(effective)


class OpticalPoints:
    def __init__(self, panorama, visual):
        self.panorama = panorama
        self.visual = visual
        self.services = panorama.services
        self.root = panorama.root.parent / "optical-points"
        self.running = {}
        self.holding: dict[str, OpticalFocus] = {}
        self.plans = OrderedDict()
        self.trial_directions: dict[str, tuple[tuple, list[dict]]] = {}

        self._legacy_selections = {}

    def matches_selection(self, record, binding):
        selection = record.get("selection")
        identity = _selection(binding)
        if selection == identity or selection == _digest(binding):
            return True
        if not selection or not binding.get("crop") or record["reference"] != source_reference(binding):
            return False
        # Legacy selections included crop_revision. Only an applied catalog
        # with an identical previous crop can supply that original fingerprint.
        key = record["camera_id"], record["source_id"], selection
        if self._legacy_selections.get(key) == identity:
            return True
        points = self.panorama.app.state.camera_panorama_points
        state = points.store.snapshot(record["camera_id"])
        for application in state.get("applications", {}).values():
            if application["source_id"] != record["source_id"] or application["status"] != "applied":
                continue
            previous = application["baseline_pointer"][application["selected"]]
            if (previous.get("artifact_id") != binding["id"] or previous.get("crop") != binding["crop"]
                    or application["crop"] != binding["crop"]):
                continue
            prior = dict(binding, crop=previous["crop"], crop_revision=previous["crop_revision"])
            if _digest(prior) == selection:
                self._legacy_selections[key] = identity
                return True
        return False

    def _directory(self, camera_id, source_id):
        return self.root / _digest([camera_id, source_id])

    def _record(self, camera_id, source_id, binding_id, revision):
        if (not isinstance(binding_id, str) or not re.fullmatch(r"[0-9a-f]{32}", binding_id)
                or type(revision) is not int or revision < 1):
            raise PanoramaCaptureError("invalid_target")
        path = self._directory(camera_id, source_id) / binding_id / "binding.json"
        data = self.panorama._read(path)
        if not data or (data["camera_id"], data["source_id"], data["binding_id"], data["revision"]) != (
                camera_id, source_id, binding_id, revision):
            raise PanoramaCaptureError("optical_binding_changed")
        return data

    async def _pipelines(self, camera_id, source_id, reference):
        choices = {}
        for item in await self.panorama.store.list_pipelines():
            try:
                value = pipeline_binding(item, camera_id, source_id, reference)
            except (KeyError, ValueError, TypeError, AttributeError):
                continue
            if value:
                choices[item.name] = (item.display_name or item.name, value)
        return choices

    def _authorize(self, request, camera_id, *, pipeline=False):
        principal = getattr(getattr(request.state, "auth_context", None), "principal", None)
        if getattr(principal, "is_agent", False):
            raise HTTPException(403, "Operation not available")
        self.visual.sources._authorize(request, camera_id, control=True)
        self.panorama.authorize(request, action="core:camera:configure",
                                resource_type="core:camera", resource_selector=camera_id)
        if pipeline:
            self.panorama.authorize(request, action="core:pipelines:read")

    def _recovery(self, camera_id):
        # A lost head cannot be released by creating a different source binding.
        return self.root / "recovery" / (_digest(camera_id) + ".json")

    def _blocked(self, record, *, direct_area_ids=()):
        if record["camera_id"] in self.holding:
            return "optical_focus_active"
        if self._recovery(record["camera_id"]).exists():
            return "return_cleanup_required"
        if not record.get("policy"):
            return "optical_parking_pipeline_required"
        if not all(self.services.has(k) for k in (DETECTOR_SERVICE, "occurrences.attach_capture")):
            return "optical_photo_unavailable"
        if direct_area_ids:
            if not set(direct_area_ids).issubset(record["policy"]["area_revisions"]):
                return "optical_area_unconfirmed"
            return "" if direct_duration(record) is not None else "attention_physical_qualification_required"
        if not qualification(record):
            return "attention_physical_qualification_required"
        return ""

    def _temporary_guard(self, record):
        if (record.get("guard") and record.get("policy") and record["camera_id"] not in self.running
                and record["camera_id"] not in self.holding):
            return self.visual.parking.temporary_guard(
                camera_id=record["camera_id"], source_id=record["source_id"],
                reference=record["reference"], guard_ray=record["guard"]["ray"])
        return None

    def _public(self, record):
        reason = self._blocked(record)
        temporary = self._temporary_guard(record)
        return {**({"guard_point": record["guard_point"]} if record.get("guard_point") else {}),
                **({"temporary_guard": {k: temporary[k] for k in ("status", "seconds", "origin")}}
                   if temporary else {}),
                "qualification_progress": qualification_progress(record),
                "marks": [dict(u=u, v=v, passes=len(attempts))
                          for (u, v), attempts in measured_marks(record).items()],
                **{k: record[k] for k in SCOPE}, "qualified": not reason, "reason": reason,
                "areas": (record.get("policy") or {}).get("areas", []),
                "recovery_required": record["camera_id"] not in self.holding and (
                    self.panorama._read(self._recovery(record["camera_id"])) or {}).get(
                    "binding_id") == record["binding_id"],
                "trials": len(record["trials"]), "reference": record["reference"]}

    async def catalog(self, request, camera_id, source_id):
        self._authorize(request, camera_id)
        binding, _ = await self.visual.reference(camera_id, source_id, request=request)
        reference = source_reference(binding)
        zooms = await self.panorama.zoom_sources(camera_id, source_id)
        try:
            self._authorize(request, camera_id, pipeline=True)
        except HTTPException:
            choices = {}
        else:
            choices = await self._pipelines(camera_id, source_id, reference)
        available = []
        for path in self._directory(camera_id, source_id).glob("*/binding.json"):
            entry = self.panorama._read(path)
            if not entry or not self.matches_selection(entry, binding):
                continue
            if not any(item["id"] == entry["zoom_source_id"] and item["_identity"] == entry["zoom_identity"]
                       for item in zooms):
                continue
            policy = entry.get("policy")
            if policy and not same_pipeline_binding(policy, choices.get(policy["pipeline_id"], (None, None))[1]):
                continue
            available.append(self._public(entry))
        self._authorize(request, camera_id)
        return dict(reference=reference, bindings=available, running=camera_id in self.running,
                    recovery_required=camera_id not in self.holding and self._recovery(camera_id).exists(),
                    zoom_sources=[dict(id=z["id"], name=z["name"]) for z in zooms],
                    pipelines=[dict(id=k, name=v[0]) for k, v in choices.items()])

    async def guard_reference(self, camera, source, binding, point, request=None):
        references = await self.panorama.prepared_references(request, camera, source, binding)
        reference = select_prepared_preset(references, point["id"], point["revision"])
        if reference is None:
            raise PanoramaCaptureError("route_points_changed")
        return reference

    async def bound_guard(self, record, binding, request=None):
        if not self.matches_selection(record, binding):
            raise PanoramaCaptureError("source_panorama_changed")
        point = await self.guard_reference(record["camera_id"], record["source_id"], binding,
                                           record["guard_point"], request)
        if _digest(point) != record["guard_digest"]:
            raise PanoramaCaptureError("route_points_changed")
        return point

    async def bind(self, request, camera_id, source_id, body):
        self._authorize(request, camera_id, pipeline=body.pipeline_id is not None)
        async with self.panorama.reference_coordinator.hold(camera_id, source_id):
            binding, _ = await self.visual.reference(camera_id, source_id, request=request)
            reference = source_reference(binding)
            if body.reference.model_dump() != reference:
                raise PanoramaCaptureError("source_panorama_changed")
            zoom = _zoom_source(await self.panorama.zoom_sources(camera_id, source_id), body.zoom_source_id)
            policy = None
            replacement = {}
            if body.replace_binding_id:
                self._authorize(request, camera_id, pipeline=True)
                current = self._record(camera_id, source_id, body.replace_binding_id, body.replace_revision)
                if (current["zoom_identity"] != zoom["_identity"] or current["zoom_source_id"] != zoom["id"]
                        or not self.matches_selection(current, binding) or self._recovery(camera_id).exists()):
                    raise PanoramaCaptureError("optical_binding_changed")
                choices = await self._pipelines(camera_id, source_id, reference)
                policy = current["policy"]
                if not policy or not same_pipeline_binding(policy, choices.get(policy["pipeline_id"], (None, None))[1]):
                    raise PanoramaCaptureError("optical_area_changed")
                service = "cameras.control.automation_suspension"
                state = (await self.services.call(service, camera_id=camera_id, action="status")
                         if self.services.has(service) else None)
                if (not isinstance(state, dict) or state.get("mode") != "active"
                        or state.get("blocked_reason") or state.get("manual_in_progress") is not False):
                    raise PanoramaCaptureError("optical_guard_unconfirmed")
                pose = self._temporary_guard(current)
                if not pose or pose["status"] != "ready":
                    raise PanoramaCaptureError("optical_guard_unconfirmed")
                replacement = dict(parent=current["binding_id"], candidate_ray=list(pose["ray"]),
                                   candidate_epoch=pose["epoch"], candidate_origin=pose["origin"])
            elif body.pipeline_id is not None:
                choices = await self._pipelines(camera_id, source_id, reference)
                if body.pipeline_id not in choices:
                    raise PanoramaCaptureError("optical_parking_pipeline_required")
                policy = choices[body.pipeline_id][1]
            self._authorize(request, camera_id, pipeline=policy is not None)
            entry = dict(camera_id=camera_id, source_id=source_id, zoom_source_id=zoom["id"],
                         zoom_identity=zoom["_identity"], selection=_selection(binding), reference=reference,
                         revision=1, policy=policy, trials=[], **replacement)
            if body.guard_point:
                point = body.guard_point.model_dump()
                guard = await self.guard_reference(camera_id, source_id, binding, point, request)
                entry.update(guard_point=point, guard_digest=_digest(guard))
            entry["binding_id"] = _digest(entry)[:32]
            path = self._directory(camera_id, source_id) / entry["binding_id"] / "binding.json"
            if path.exists():
                entry = self._record(camera_id, source_id, entry["binding_id"], 1)
            else:
                self.panorama._atomic(path, entry)
            return self._public(entry)

    async def current(self, context, *, require_policy=True):
        if (context.keys() != set(SCOPE)
                or any(not isinstance(context[k], str) or not context[k] for k in SCOPE if k != "revision")):
            raise PanoramaCaptureError("invalid_target")
        camera, source = context["camera_id"], context["source_id"]
        record = self._record(camera, source, context["binding_id"], context["revision"])
        if record["zoom_source_id"] != context["zoom_source_id"]:
            raise PanoramaCaptureError("zoom_source_changed")
        binding, paths = await self.visual.reference(camera, source)
        if not self.matches_selection(record, binding) or record["reference"] != source_reference(binding):
            raise PanoramaCaptureError("source_panorama_changed")
        zoom = _zoom_source(await self.panorama.zoom_sources(camera, source), record["zoom_source_id"])
        if record["zoom_identity"] != zoom["_identity"]:
            raise PanoramaCaptureError("zoom_source_changed")
        policy = record.get("policy")
        if record.get("guard_point") and require_policy:
            await self.bound_guard(record, binding)
        if policy and require_policy:
            choices = await self._pipelines(camera, source, record["reference"])
            if not same_pipeline_binding(policy, choices.get(policy["pipeline_id"], (None, None))[1]):
                raise PanoramaCaptureError("optical_area_changed")
        return record, zoom, await self.visual.localizer(camera, source, binding, paths)

    async def prepare(self, **context):
        camera = context["camera_id"]

        async def current():
            if camera in self.running or camera in self.holding or self._recovery(camera).exists():
                return False
            await self.current(context)
            return camera not in self.running and camera not in self.holding and not self._recovery(camera).exists()

        if not await current():
            return {"prepared": False}
        return await self.panorama.prepare_navigation_metadata(
            camera, context["source_id"], context["binding_id"], context, current)

    async def check(self, *, direct_area_ids=(), **context):
        try:
            record, _, _ = await self.current(context)
            reason = self._blocked(record, direct_area_ids=direct_area_ids)
            focus = (record.get("policy") or {}).get("event_focus") or {}
            return dict(**context, status="ready", commands_per_leg=LEG_LIMIT, reason=reason,
                        qualification_progress=qualification_progress(record),
                        attention_qualified=not reason, event_focus_profile_id=focus.get("profile_id"))
        except _EXPECTED as error:
            return dict(status="blocked", reason=failure_reason(error))

    def _observation(self, context, target):
        return self.visual.parking.require(
            camera_id=context["camera_id"], source_id=context["source_id"], optical_observation=target)

    async def resolve(self, *, target, direct_area_ids=(), **context):
        try:
            record, _, localizer = await self.current(context)
            observation = self._observation(context, target)
            result, computed = predict(record, localizer, observation, direct_area_ids=direct_area_ids)
            reason = self._blocked(record, direct_area_ids=direct_area_ids)
            focus = self.holding.get(context["camera_id"])
            if focus and focus.context == context:
                try:
                    result.update(focus.observe(localizer, observation))
                except PanoramaCaptureError as error:
                    result.update(decision="observe", outbound_seconds=0., reason=error.code)
            elif reason:
                result.update(decision="observe", reason=reason, outbound_seconds=0.)
            plan_id = uuid.uuid4().hex
            reference = record["reference"]
            dest = dict(**context, plan_id=plan_id, observation_id=target["observation_id"],
                        source_artifact_id=reference["artifact_id"], source_artifact_revision=reference["revision"],
                        geometry_digest=reference["geometry_digest"],
                        expires_at=target["published_at"] + PHOTO_SECONDS, attention_qualified=not reason, status="ready",
                        **result)
            if dest["decision"] in ("move", "guard"):
                # Private preparation hint only. The stopped pair must still
                # reproduce the target and its qualification before dispatch.
                self.plans[plan_id] = PointPlan(
                    deepcopy(dest), same_subject(target), observation.motion_epoch, target["sequence"],
                    direct_area_ids=tuple(direct_area_ids),
                    prepare_pulse=bool(computed and computed[1] and not computed[1].uses_preset),
                )
                while self.plans and (len(self.plans) > 256 or
                                      next(iter(self.plans.values())).destination["expires_at"] <= time.time()):
                    self.plans.popitem(last=False)
            return dest
        except _EXPECTED as error:
            return dict(status="blocked", reason=failure_reason(error))

    async def focus_state(self, *, camera_id, source_id):
        visit = self.running.get(camera_id)
        if visit and visit.source_id == source_id:
            return visit.focus_state()
        focus = self.holding.get(camera_id)
        if focus and focus.context["source_id"] == source_id:
            return dict(focus.state)
        return None

    async def active(self, *, camera_id, source_id, occupancy_id, subject_id):
        state = await self.focus_state(camera_id=camera_id, source_id=source_id)
        return bool(state and state["phase"] in ("moving", "returning")
                    and state["occupancy_id"] == occupancy_id and state["subject_id"] == subject_id)

    @asynccontextmanager
    async def _exclusive(self, context):
        camera = context["camera_id"]
        if camera in self.running or camera in self.panorama.busy:
            raise PanoramaCaptureError("camera_busy")
        self.running[camera] = None
        try:
            async with self.panorama.reference_coordinator.hold(camera, context["source_id"]):
                yield
        finally:
            self.running.pop(camera, None)

    async def execute(self, *, destination, lease_id, fence, command_id, target_provider, original_valid,
                      original, command_reservation, return_command_reservation, photo_deadline_monotonic=None,
                      event_focus_id=None, event_focus_binding=None):
        try:
            control = _control(lease_id, fence, command_id, event_focus_id)
            if ((event_focus_id is None) != (event_focus_binding is None)
                    or not all(map(callable, (target_provider, original_valid, command_reservation,
                                              return_command_reservation)))):
                raise PanoramaCaptureError("invalid_target")
            return await self._run({key: destination[key] for key in SCOPE}, command_id,
                                   destination=destination, control=control, event_focus_id=event_focus_id,
                                   event_focus_binding=event_focus_binding,
                                   target_provider=target_provider, original_valid=original_valid,
                                   original=original, photo_deadline_monotonic=photo_deadline_monotonic,
                                   reservations=(command_reservation, return_command_reservation))
        except _EXPECTED as error:
            result = receipt(command_id, destination.get("decision") if isinstance(destination, dict) else None,
                             failure_reason(error), event_focus_id=event_focus_id)
            camera = destination.get("camera_id") if isinstance(destination, dict) else None
            if (isinstance(camera, str) and camera not in self.holding and self._recovery(camera).exists()):
                result.update(recovery_required=True, physical_state="unknown")
            return result

    async def return_focus(self, *, event_focus_id, command_id, lease_id, fence, return_command_reservation, **context):
        try:
            control = _control(lease_id, fence, command_id, event_focus_id)
            if not event_focus_id or not callable(return_command_reservation):
                raise PanoramaCaptureError("invalid_target")
            return await self._run(context, command_id, returning=True, control=control, event_focus_id=event_focus_id,
                                   reservations=(None, return_command_reservation))
        except _EXPECTED as error:
            result = receipt(command_id, "return", failure_reason(error), event_focus_id=event_focus_id)
            result.update(recovery_required=True, physical_state="unknown")
            return result

    async def adopt_focus(self, *, event_focus_id, lease_id, fence, target, event_id, event_focus_binding, **context):
        """Change the observed subject only on an explicitly selected, still-covered event."""
        try:
            camera, source = context["camera_id"], context["source_id"]
            focus = self.holding.get(camera)
            if (not focus or camera in self.running or not focus.matches(context, event_focus_id)
                    or type(fence) is not int or focus.control != dict(lease_id=lease_id, fence=fence)):
                return False
            record, _, localizer = await self.current(context)
            if not _focus_binding(record, event_focus_binding) or _digest(record) != focus.pending["record_digest"]:
                return False
            snapshot = await self.services.call("cameras.control.snapshot", camera_id=camera, source_id=source,
                                                refresh_physical=True, include_readiness=False)
            if (not isinstance(snapshot, dict) or stopped_epoch(snapshot, focus.control) != focus.reference.stop["motion_epoch"]
                    or self.holding.get(camera) is not focus or camera in self.running
                    or self.panorama._read(self._recovery(camera)) != focus.pending):
                return False
            observation = self.visual.parking.require(camera_id=camera, source_id=source, optical_observation=target)
            if not event_id or observation.episode_id != event_id:
                return False
            predict(record, localizer, observation)
            if focus.observe(localizer, observation)["reason"] != "optical_focus_held":
                return False
            self.holding[camera] = focus.adopted(observation)
            return True
        except _EXPECTED:
            return False

    async def abandon_focus(self, *, event_focus_id, **context):
        """Manual takeover relinquishes authority. Only a verified recovery clears the marker."""
        camera = context.get("camera_id")
        focus = self.holding.get(camera)
        if not focus or camera in self.running or not focus.matches(context, event_focus_id):
            return False
        del self.holding[camera]
        return True

    async def prepare_trial(self, request, camera_id, source_id, binding_id, body):
        self._authorize(request, camera_id)
        record = self._record(camera_id, source_id, binding_id, body.revision)
        return await self.prepare(**{key: record[key] for key in SCOPE})

    async def supervised(self, request, camera_id, source_id, binding_id, body):
        self._authorize(request, camera_id)
        record = self._record(camera_id, source_id, binding_id, body.revision)
        return await self._run({k: record[k] for k in SCOPE}, getattr(body, "request_id", uuid.uuid4().hex),
                               request=request, trial=body if isinstance(body, PointTrial) else None)

    async def _run(self, context, command_id, *, request=None, destination=None, trial=None,
                   returning=False, event_focus_binding=None, **options):
        camera, source = context["camera_id"], context["source_id"]
        if (context.keys() != set(SCOPE) or not re.fullmatch(r"[0-9a-f]{32}", context["binding_id"])
                or type(context["revision"]) is not int):
            raise PanoramaCaptureError("invalid_target")
        async with self._exclusive(context):
            directory = self._directory(camera, source) / context["binding_id"]
            kind = "return" if returning else "automatic" if destination else "trial" if trial else "recovery"
            path = directory / "operations" / (_digest([kind, command_id]) + ".json")
            inputs = [context, destination, trial.model_dump(exclude_defaults=True) if trial else None, options.get("original")]
            focus_id = options.get("event_focus_id")
            if focus_id:
                inputs.extend((focus_id, event_focus_binding, options["control"]))
            digest = _digest(inputs)
            if path.exists():
                existing = self.panorama._read(path) or {}
                if existing.get("input") == digest and existing.get("result"):
                    return existing["result"]
                raise PanoramaCaptureError("optical_key_conflict")
            # Take the direct click under the source lock while the frame is fresh.
            # Guard I/O can take longer than the remaining lifetime of the frame.
            observation = None
            plan = self.plans.get(destination["plan_id"]) if destination else None
            if plan and plan.direct_area_ids and focus_id and plan.destination["decision"] == "move":
                observation = self._observation(context, options["target_provider"]())
                validate_observation_freshness(observation)
                accepted_at = time.time()
            # Disabling the event producer can end a focus. It must not disable its verified return.
            record, zoom, localizer = await self.current(context, require_policy=kind not in ("return", "recovery"))
            recovery = self._recovery(camera)
            if returning:
                focus = self.holding.get(camera)
                if (not focus or not focus.matches(context, focus_id) or focus.control != options["control"]
                        or _digest(record) != focus.pending["record_digest"]
                        or self.panorama._read(recovery) != focus.pending):
                    raise PanoramaCaptureError("return_reference_unavailable")
                options["return_focus"] = self.holding.pop(camera)
            elif camera in self.holding:
                raise PanoramaCaptureError("return_cleanup_required")
            elif kind == "recovery":
                if (self.panorama._read(recovery) or {}).get("binding_id") != record["binding_id"]:
                    raise PanoramaCaptureError("optical_recovery_unavailable")
            elif recovery.exists():
                raise PanoramaCaptureError("return_cleanup_required")
            if destination:
                if focus_id and not _focus_binding(record, event_focus_binding):
                    raise PanoramaCaptureError("optical_area_changed")
                if plan and plan.direct_area_ids and not focus_id:
                    raise PanoramaCaptureError("optical_area_unconfirmed")
                if not plan or self.plans.get(destination["plan_id"]) is not plan or any(
                        plan.destination.get(k) != v for k, v in destination.items()) or any(
                        k not in destination for k in ("observation_id", "expires_at", "decision", "outbound_seconds")):
                    raise PanoramaCaptureError("optical_plan_expired")
                if reason := self._blocked(record, direct_area_ids=plan.direct_area_ids):
                    raise PanoramaCaptureError(reason)
                if observation is not None:
                    validate_observation_binding(record, observation)
                del self.plans[destination["plan_id"]]
            visit = OpticalVisit(self, directory, record, zoom, localizer, path, digest, command_id,
                                 plan=plan, request=request, trial=trial, observation=observation, **options)
            if observation is not None:
                visit.entry["click_age_seconds"] = accepted_at - observation.target["published_at"]
                visit.entry["click_to_visit_seconds"] = visit.entry["started_at"] - accepted_at
            self.running[camera] = visit
            return await visit.run()


def register_optical_points(app, panorama, visual):
    points = OpticalPoints(panorama, visual)
    for key, function in (("check_optical_point", points.check), ("resolve_optical_point", points.resolve),
                          ("prepare_optical_point", points.prepare),
                          ("adopt_optical_focus", points.adopt_focus),
                          ("optical_focus_state", points.focus_state), ("return_optical_focus", points.return_focus),
                          ("abandon_optical_focus", points.abandon_focus),
                          ("run_optical_point", points.execute), ("optical_visit_active", points.active)):
        panorama.services.register("cameras.panorama." + key, function)
    app.state.camera_optical_points = points

    async def respond(operation):
        try:
            return await operation
        except PanoramaCaptureError as error:
            raise _error(error.code, "Optical point unavailable") from None

    @app.get(_PREFIX)
    async def choices(request: Request, camera_id: str, source_id: str):
        return await respond(points.catalog(request, camera_id, source_id))

    @app.post(_PREFIX)
    async def bind(request: Request, camera_id: str, source_id: str, body: BindPoint):
        return await respond(points.bind(request, camera_id, source_id, body))

    @app.post(_PREFIX + "/{binding_id}/prepare")
    async def prepare(request: Request, camera_id: str, source_id: str, binding_id: str, body: PointRevision):
        return await respond(points.prepare_trial(request, camera_id, source_id, binding_id, body))

    @app.post(_PREFIX + "/{binding_id}/trials")
    async def trial(request: Request, camera_id: str, source_id: str, binding_id: str, body: PointTrial):
        return await respond(points.supervised(request, camera_id, source_id, binding_id, body))

    @app.post(_PREFIX + "/{binding_id}/recover")
    async def recover(request: Request, camera_id: str, source_id: str, binding_id: str, body: PointRevision):
        return await respond(points.supervised(request, camera_id, source_id, binding_id, body))
