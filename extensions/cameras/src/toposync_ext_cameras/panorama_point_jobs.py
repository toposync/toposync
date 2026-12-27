"""Durable point preparation, using the shared camera lease and visual navigator."""

from __future__ import annotations

import asyncio
from contextlib import asynccontextmanager
from copy import deepcopy
import logging
import math
import os
from pathlib import Path
import time
import uuid
from typing import Any

from .navigation_points import NavigationPointError, created_resource_destination, unqualified_creation_target
from .panorama_checkpoint import writer_for
from .panorama_capture import PanoramaCaptureError, require_motion_automation
from .panorama_native_coordinates import qualified_native_observation
from .panorama_navigation import (
    VisualNavigator, MAXIMUM_LIVE_CENTER_ERROR_PIXELS, MAXIMUM_NAVIGATION_PULSE_SECONDS, _ExpiredQualifiedFrame,
    compatible_native_references, plan_native_approach, validate_reference_visual_optics,
)
from .panorama_scan import _Scan, _Stopped, _write_image
from .processing.panorama_mapping import _rotation_basis, ray_to_panorama_pixel


_ACTIVE = {"queued", "running", "stopping"}
_LOGGER = logging.getLogger(__name__)


class PanoramaPointJobs:
    def __init__(self, service: Any):
        self.service, self.store, self.panorama = service, service.store, service.panorama
        self.tasks: dict[str, asyncio.Task] = {}
        self.resumptions: dict[str, asyncio.Task] = {}
        self.closed = False
        self.sessions: dict[str, tuple[Any, _Scan]] = {}
        self.cancelled: set[str] = set()
        self.cancellation: dict[str, Any] = {}
        self.locks: dict[str, asyncio.Lock] = {}

    def get(self, camera_id: str, job_id: str) -> dict:
        job = self.store.snapshot(camera_id)["jobs"].get(job_id)
        if job is None:
            raise NavigationPointError("point_job_unavailable")
        return job

    def public(self, job: dict) -> dict:
        fields = ("id", "revision", "camera_id", "source_id", "kind", "status", "phase", "physical_state",
                  "current_point_id", "created_at", "updated_at", "last_observation_at", "error", "counts", "idempotency_key")
        task = self.tasks.get(job["id"]) or self.resumptions.get(job["id"])
        live = bool(task and not task.done())
        recovery = job.get("recovery")
        return {**{key: deepcopy(job.get(key)) for key in fields},
                "artifact_id": job["binding"]["artifact_id"],
                "artifact_revision": job["binding"]["artifact_revision"],
                "resumed_at": (job.get("resumption") or {}).get("started_at"),
                "current_point_id": (recovery.get("reference", {}).get("point_id", job.get("current_point_id"))
                    if recovery and job["status"] == "recovery_required" else job.get("current_point_id")),
                "items": [{key: item.get(key) for key in ("point_id", "status", "phase", "error")} for item in job["items"]],
                "can_stop": job["status"] in _ACTIVE or live,
                "can_resume": not live and job["status"] in {"interrupted", "partial", "failed", "recovery_required"}
                    and (job["status"] == "recovery_required" or any(item["status"] not in {"ready", "removed"} for item in job["items"])),
                "recovery": None if not recovery else {key: recovery.get(key) for key in
                    ("state", "physical_state", "observed_at", "error", "cleanup_confirmed")}}

    def is_cancelled(self, job_id: str) -> bool:
        callback = self.cancellation.get(job_id)
        return job_id in self.cancelled or bool(callback and callback())

    def schedule(self, job: dict, *, cancelled: Any = None) -> None:
        if job["status"] != "queued" or job["id"] in self.tasks:
            return
        if self.closed:
            self._update(job["camera_id"], job["id"], status="interrupted", phase="interrupted", error="point_interrupted")
            return
        self.cancelled.discard(job["id"])
        if cancelled is not None:
            self.cancellation[job["id"]] = cancelled
        self.tasks[job["id"]] = asyncio.create_task(self._run(job["camera_id"], job["id"]))

    async def wait(self, camera_id: str, job_id: str) -> dict:
        resumption = self.resumptions.get(job_id)
        if resumption:
            await asyncio.shield(resumption)
        task = self.tasks.get(job_id)
        if task:
            await asyncio.shield(task)
        return self.get(camera_id, job_id)

    def _update(self, camera_id: str, job_id: str, **values: Any) -> dict:
        job = self.get(camera_id, job_id)
        defaults = {key: job[key] for key in ("status", "phase", "physical_state", "current_point_id", "last_observation_at", "error")}
        return self.store.update_job(camera_id, job_id, expected_revision=job["revision"], **{**defaults, **values})

    def _item(self, camera_id: str, job_id: str, point_id: str, **values: Any) -> dict:
        self.store.update_item(camera_id, job_id, point_id,
                              expected_revision=self.get(camera_id, job_id)["revision"], **values)
        return self._update(camera_id, job_id, phase=values["phase"], current_point_id=point_id)

    def _guard(self, camera_id: str, job_id: str, camera: Any) -> None:
        if self.is_cancelled(job_id) or self.sessions.get(job_id, (None,))[0] is not camera:
            raise _Stopped
        if self.store.job_status(camera_id, job_id) == "stopping":
            raise _Stopped

    async def _binding(self, job: dict) -> tuple[dict, dict, dict]:
        _, camera, source = await self.panorama.app.state.camera_source_panorama._context(job["camera_id"], job["source_id"])
        binding, paths = self.panorama._source_artifact(camera, source, job["binding"]["artifact_id"],
                                                       job["binding"]["artifact_revision"], require_active=False)
        if self.service.point_binding(source, binding) != job["binding"]:
            raise NavigationPointError("point_draft_binding_changed")
        if job["kind"] == "prepare":
            from .panorama_point_configuration import require_applied_configuration

            state = self.store.snapshot(job["camera_id"])
            pointer = self.panorama.app.state.camera_source_panorama._pointer(source)
            require_applied_configuration(state, job["source_id"], job["binding"], pointer,
                                          draft_revision=job["draft_revision"])
        return camera, binding, paths

    @asynccontextmanager
    async def _session(self, job: dict, point_id: str, *, recovering: bool = False):
        camera_settings, binding, _ = await self._binding(job)
        recovery = job.get("recovery") if recovering else None
        session_id = (recovery or {}).get("reference", {}).get("session_id") or uuid.uuid4().hex
        directory = (Path(recovery["reference"]["path"]).parent if recovery else
                     self.panorama.root.parent / "navigation-point-jobs" / job["id"] / point_id / session_id)
        camera = self.panorama.camera_factory(services=self.panorama.services, camera_id=job["camera_id"],
            source_id=job["source_id"], settings={}, job_id=f"native-{point_id}", output_dir=directory)
        localizer = await self.panorama.reference_localizer(job["camera_id"], job["source_id"], binding)
        checkpoint = deepcopy((recovery or {}).get("checkpoint") or {})
        if recovery and job.get("resumption"):
            # A deliberate retry has a persisted identity of its own. Keep the
            # previous recall ledger, but do not mistake it for this new intent.
            checkpoint["return_epoch"] = "point-resumption-" + job["resumption"]["id"]

        writer = writer_for(directory / "point-progress")

        def record_progress(value: dict) -> None:
            current = self.get(job["camera_id"], job["id"])
            physical = value["physical_state"]
            observed = value["observed_at"]
            if (current.get("recovery") or {}).get("reference", {}).get("session_id") == session_id:
                self.store.observe_recovery(job["camera_id"], job["id"], expected_revision=current["revision"],
                    physical_state=physical, observed_at=observed, checkpoint=value["checkpoint"])
            elif current["status"] in _ACTIVE:
                self.store.update_job(job["camera_id"], job["id"], expected_revision=current["revision"],
                    status=current["status"], phase=current["phase"], current_point_id=current["current_point_id"],
                    error=current["error"], physical_state=physical,
                    last_observation_at=observed or current["last_observation_at"])

        async def progress(event: dict) -> None:
            if self.sessions.get(job["id"], (None,))[0] is not camera:
                raise _Stopped
            physical = scanner.physical_state
            physical = "stopped" if physical == "restored" else "moving" if physical == "returning" else physical
            if physical not in {"unknown", "moving", "settling", "stopped", "stop_unconfirmed"}:
                physical = "unknown"
            await writer.commit({
                "physical_state": physical,
                "observed_at": time.time() if physical == "stopped" else None,
                "checkpoint": event.get("checkpoint", scanner.checkpoint),
            }, record_progress)
            if self.sessions.get(job["id"], (None,))[0] is not camera:
                raise _Stopped

        scanner = _Scan(camera, directory, progress, lambda: self.is_cancelled(job["id"]), checkpoint)
        scanner.point_session_id = session_id
        scanner.point_camera_id = job["camera_id"]

        async def compare_return(reference, image):
            return await asyncio.to_thread(localizer.compare_reference, reference, image)

        scanner.return_comparator = compare_return
        navigator = VisualNavigator(scanner, localizer)
        self.sessions[job["id"]] = (camera, scanner)
        camera.dispatch_guard = lambda: self._guard(job["camera_id"], job["id"], camera)
        navigator.dispatch_guard = camera.dispatch_guard
        try:
            scanner.capabilities = await camera.discover()
            require_motion_automation(scanner.capabilities.get("motion_automation", {}), camera_settings)
            scanner._check()
            await camera.acquire()
            scanner.acquired = True
            await scanner._confirm_stop(observation_timeout=10)
            if scanner.physical_state != "stopped":
                raise PanoramaCaptureError("stop_unconfirmed")
            if self.get(job["camera_id"], job["id"])["status"] in _ACTIVE:
                self._update(job["camera_id"], job["id"], physical_state="stopped", last_observation_at=time.time())
            scanner._check()
            yield camera, scanner, navigator
        finally:
            try:
                if scanner.acquired:
                    await scanner._confirm_stop(observation_timeout=10)
            finally:
                try:
                    await camera.close()
                finally:
                    try:
                        current = self.get(job["camera_id"], job["id"])
                        if current["status"] in _ACTIVE:
                            self._update(job["camera_id"], job["id"],
                                physical_state="stopped" if scanner.physical_state == "stopped" else "stop_unconfirmed",
                                last_observation_at=time.time() if scanner.physical_state == "stopped" else current["last_observation_at"])
                        elif current["status"] == "recovery_required" and (current.get("recovery") or {}).get("reference", {}).get("session_id") == session_id:
                            self.store.observe_recovery(job["camera_id"], job["id"], expected_revision=current["revision"],
                                physical_state="stopped" if scanner.physical_state == "stopped" else "stop_unconfirmed",
                                observed_at=time.time() if scanner.physical_state == "stopped" else None)
                    finally:
                        if self.sessions.get(job["id"], (None,))[0] is camera:
                            self.sessions.pop(job["id"], None)
                        try:
                            await asyncio.to_thread(navigator.localization_replay.preserve,
                                self.panorama.root.parent / "navigation-point-localization",
                                {"job_id": job["id"], "point_id": point_id, "session_id": session_id,
                                 "camera_id": job["camera_id"], "source_id": job["source_id"],
                                 "source_artifact_id": job["binding"]["artifact_id"], "model_sha256": localizer.model_digest,
                                 "physical_state": scanner.physical_state})
                        except (OSError, ValueError):
                            _LOGGER.warning("localization_replay_write_failed")
                if scanner.acquired and scanner.physical_state != "stopped":
                    raise PanoramaCaptureError("stop_unconfirmed")

    async def _save_original(self, job: dict, point_id: str, camera: Any, scanner: _Scan) -> None:
        self._update(job["camera_id"], job["id"], phase="saving_original")
        path = scanner.directory / "initial-reference.png"
        await asyncio.to_thread(_write_image, path, scanner.last_frame["image"])
        with path.open("rb") as image:
            os.fsync(image.fileno())
        scanner.checkpoint["initial_path"] = str(path)
        scanner.checkpoint["initial_reference_evidence"] = scanner.last_frame.get("return_reference_evidence")
        self.store.save_recovery(job["camera_id"], job["id"], expected_revision=self.get(job["camera_id"], job["id"])["revision"],
            record={"owner_id": camera.owner_id, "reference": {"point_id": point_id, "path": str(path),
                "binding": job["binding"], "session_id": scanner.point_session_id}, "destination": None})

        async def before_create(pending: dict) -> None:
            inventory = await camera._preset_inventory()
            result = self.store.begin_recovery_creation(job["camera_id"], job["id"],
                expected_revision=self.get(job["camera_id"], job["id"])["revision"], pending=pending,
                node_token=pending["binding"]["node_token"], baseline_presets=inventory)
            if not result["dispatch_allowed"]:
                raise NavigationPointError("point_creation_unresolved")
            scanner._check()

        try:
            destination = await camera.save_return("original", before_create=before_create)
        except BaseException:
            recovery = self.get(job["camera_id"], job["id"]).get("recovery") or {}
            if recovery.get("pending"):
                self.store.reconcile_recovery_creation(job["camera_id"], job["id"], presets=await camera._preset_inventory())
            raise
        recovery = self.get(job["camera_id"], job["id"])["recovery"]
        if recovery.get("pending"):
            self.store.reconcile_recovery_creation(job["camera_id"], job["id"], presets=await camera._preset_inventory(),
                                                   receipt_token=destination["preset_token"])
        self.store.set_recovery_destination(job["camera_id"], job["id"],
            expected_revision=self.get(job["camera_id"], job["id"])["revision"], destination=destination)
        scanner.saved_return = destination
        await scanner._persist()

    async def _restore(self, job: dict, camera: Any, scanner: _Scan, navigator: VisualNavigator) -> None:
        recovery = self.get(job["camera_id"], job["id"]).get("recovery")
        if not recovery or recovery["reference"].get("session_id") != scanner.point_session_id:
            return
        if recovery["state"] == "returned" and recovery.get("cleanup_confirmed"):
            return
        if not recovery.get("destination"):
            raise NavigationPointError("point_recovery_unresolved")
        current = self.get(job["camera_id"], job["id"])
        self.store.observe_recovery(job["camera_id"], job["id"], expected_revision=current["revision"], state="returning")
        if self.get(job["camera_id"], job["id"])["status"] in _ACTIVE:
            self._update(job["camera_id"], job["id"], phase="returning_original")
        scanner.saved_return = recovery["destination"]
        scanner.checkpoint.setdefault("initial_path", recovery["reference"]["path"])
        await scanner._restore(maximum_error_pixels=MAXIMUM_LIVE_CENTER_ERROR_PIXELS,
                               direction_provider=navigator.return_probe_direction)
        await scanner._persist()
        if scanner.physical_state != "restored":
            corrections = scanner.checkpoint.get("return_corrections") or [{}]
            self.store.observe_recovery(job["camera_id"], job["id"],
                expected_revision=self.get(job["camera_id"], job["id"])["revision"],
                state="returning", error=corrections[-1].get("reason") or "point_original_return_unconfirmed")
            raise PanoramaCaptureError("point_original_return_unconfirmed")
        comparison = self.panorama._read(scanner.directory / "return-validation.json") or {}
        evidence = {"state": "observed", "physical_state": "stopped", "return_observed": True,
                    "measurement": comparison}
        self.store.observe_recovery(job["camera_id"], job["id"],
            expected_revision=self.get(job["camera_id"], job["id"])["revision"], state="returned", physical_state="stopped",
            observed_at=time.time(), evidence=evidence, checkpoint=deepcopy(scanner.checkpoint))
        if recovery["destination"]["kind"] == "preset":
            await camera.remove_return(recovery["destination"])
        self.store.complete_recovery_cleanup(job["camera_id"], job["id"],
            expected_revision=self.get(job["camera_id"], job["id"])["revision"])
        scanner.physical_state = "stopped"
        scanner.returning = False

    async def _destination(self, job: dict, item: dict, camera: Any, scanner: _Scan, navigator: VisualNavigator) -> dict:
        self._update(job["camera_id"], job["id"], phase="saving_point")
        point = self.store.snapshot(job["camera_id"])["points"][item["point_id"]]
        digest = navigator.localizer.model_digest
        creation = item.get("creation")
        if creation:
            resolved = self.store.reconcile_creation(job["camera_id"], job["id"], item["point_id"],
                                                     presets=await camera._preset_inventory())
            if resolved["status"] != "resolved":
                raise NavigationPointError("point_creation_unresolved")
            destination = {**resolved["pending"], "kind": "preset", "preset_token": resolved["resolved_token"]}
            await camera.bind_reference_destination(destination, visual_model_sha256=digest)
            return destination
        if point.get("resource"):
            owned = created_resource_destination(self.store.snapshot(job["camera_id"]), item["point_id"])
            if owned is not None:
                if (job["kind"] == "recognize" and "optical_validation" in owned
                        and owned["optical_validation"].get("model_sha256") != digest):
                    owned.pop("optical_validation")
                    owned.update(await camera._reference_optical_fields(digest))
                await camera.bind_reference_destination(owned, visual_model_sha256=digest)
                return owned
            return await camera.external_preset_reference(point["resource"]["token"], point["resource"]["name"],
                                                          visual_model_sha256=digest)
        if item["input"]["persistence"] == "visual":
            return {"kind": "visual", "binding": deepcopy(job["binding"])}
        async def before_create(pending: dict) -> None:
            result = self.store.begin_creation(job["camera_id"], job["id"], item["point_id"],
                expected_revision=self.get(job["camera_id"], job["id"])["revision"], pending=pending,
                node_token=pending["binding"]["node_token"], baseline_presets=await camera._preset_inventory())
            if not result["dispatch_allowed"]:
                raise NavigationPointError("point_creation_unresolved")
            scanner._check()

        try:
            destination = await camera.save_return("reference", preserve_zoom=True, before_create=before_create,
                destination_kind=item["input"]["persistence"], visual_model_sha256=digest)
        except BaseException:
            current = next(value for value in self.get(job["camera_id"], job["id"])["items"] if value["point_id"] == item["point_id"])
            if current.get("creation"):
                self.store.reconcile_creation(job["camera_id"], job["id"], item["point_id"], presets=await camera._preset_inventory())
            raise
        if destination["kind"] == "preset":
            resolved = self.store.reconcile_creation(job["camera_id"], job["id"], item["point_id"],
                presets=await camera._preset_inventory(), receipt_token=destination["preset_token"])
            if resolved["status"] != "resolved":
                raise NavigationPointError("point_creation_unresolved")
        return destination

    async def _prepare_item(self, job: dict, item: dict, camera: Any, scanner: _Scan, navigator: VisualNavigator) -> None:
        camera_id, job_id, point_id = job["camera_id"], job["id"], item["point_id"]
        self._item(camera_id, job_id, point_id, status="running", phase="locating")
        await navigator.locate()
        await self._save_original(job, point_id, camera, scanner)
        retry_destination = False
        if job["kind"] == "recognize":
            destination = await self._destination(job, item, camera, scanner, navigator)
            self._item(camera_id, job_id, point_id, status="running", phase="visiting")
            navigator._reserve_command()
            await navigator.observe_native_reference(destination)
            if "optical_validation" not in destination:
                await camera.verify_return_optical_state(destination)
            located = await navigator.locate()
            ray = _rotation_basis(located["rotation_matrix"])[:, 2].tolist()
            if "optical_validation" in destination:
                validate_reference_visual_optics(destination, navigator.localizer, scanner, ray, located, from_localization=True)
            # Recognizing the view does not guarantee coverage of its optical centre.
            if navigator.localizer.target_reference(ray) is None:
                raise PanoramaCaptureError("panorama_target_outside_coverage")
            u, v = ray_to_panorama_pixel(ray)
            position = {"u": u, "v": v, "ray": ray}
        else:
            position = {key: item["input"][key] for key in ("u", "v", "ray")}
            ray = position["ray"]
            self._item(camera_id, job_id, point_id, status="running", phase="centralizing")
            state = self.store.snapshot(camera_id)
            previous = unqualified_creation_target(state, point_id, job["source_id"], job["binding"])
            destination = (created_resource_destination(state, point_id) if previous
                           and all(previous.get(key) == position[key] for key in ("u", "v", "ray")) else None)
            if destination is not None:
                retry_destination = True
                # A reconciled creation can shorten a retry; arrival and round trip still need proof.
                await camera.bind_reference_destination(destination, visual_model_sha256=navigator.localizer.model_digest)
                await navigator.locate()
                await navigator.approach_reference(destination, ray)
            else:
                await self._approach(job, ray, camera, navigator)
            result = await navigator.aim(ray, maximum_error_pixels=MAXIMUM_LIVE_CENTER_ERROR_PIXELS)
            if (result.get("verified") is not True or result.get("kind") != "visual_aim_verified"
                    or scanner.physical_state != "stopped"):
                raise PanoramaCaptureError("visual_aim_unverified")
            self._update(camera_id, job_id, physical_state="stopped", last_observation_at=time.time())
            if destination is None:
                destination = await self._destination(job, item, camera, scanner, navigator)
        self._item(camera_id, job_id, point_id, status="running", phase="validating_return")
        measurement = None
        if retry_destination:
            references = [reference for reference in self.store.prepared_references(camera_id, job["source_id"], job["binding"])
                          if reference["id"] != point_id]
            references = await compatible_native_references(camera, references)
            if references:
                reference = min(references, key=lambda value: sum((a - b) ** 2 for a, b in zip(value["ray"], ray)))
                await camera.bind_reference_destination(reference["destination"], visual_model_sha256=navigator.localizer.model_digest)
                await navigator.locate()
                await navigator.approach_reference(reference["destination"], reference["ray"], purpose="approach")
                measurement = await navigator._target_measurement(ray, await navigator.locate())
                displacement = (measurement or {}).get("center_error_pixels")
                if type(displacement) not in (int, float) or not math.isfinite(displacement) or displacement < 0:
                    raise PanoramaCaptureError("native_reference_departure_unconfirmed")
        if measurement is None or measurement["center_error_pixels"] <= MAXIMUM_LIVE_CENTER_ERROR_PIXELS:
            measurement = await self._depart(
                scanner, navigator, ray, validation_departure=job["request"].get("validation_departure"))
        if destination["kind"] == "visual":
            result = await navigator.aim(ray, maximum_error_pixels=MAXIMUM_LIVE_CENTER_ERROR_PIXELS)
            arrival = {"state": "observed", "measurement": result.get("measurement"), "verified": result.get("verified")}
        else:
            arrival = await navigator.approach_reference(destination, ray)
        if arrival.get("verified") is not True or scanner.physical_state != "stopped":
            raise PanoramaCaptureError("visual_aim_unverified")
        native_before = await self._native_position(camera, scanner)
        previous_frame = scanner.last_frame
        if native_before is not None:
            scanner.last_frame = await scanner.refresh_stopped_frame()
        for attempt in range(2):
            located = await navigator.locate()
            try:
                final_measurement = await navigator._target_measurement(ray, located)
                break
            except _ExpiredQualifiedFrame as error:
                if attempt == 1:
                    raise
                # Persistence can age a confirmed arrival; renew its observation, never its movement.
                scanner.last_frame = await navigator._renew_localization_frame(error)
        final_error = (final_measurement or {}).get("center_error_pixels")
        if type(final_error) not in (int, float) or not math.isfinite(final_error) or not 0 <= final_error <= MAXIMUM_LIVE_CENTER_ERROR_PIXELS:
            raise PanoramaCaptureError("visual_aim_unverified")
        native_observation = None
        if native_before is not None:
            native_after = await self._native_position(camera, scanner)
            if native_after is not None:
                native_observation = qualified_native_observation(
                    before=native_before, after=native_after, previous_frame=previous_frame,
                    frame=scanner.last_frame, located=located, physical_state=scanner.physical_state,
                    now=time.monotonic())
        await self._binding(job)
        scanner._check()
        evidence = {**arrival, "physical_state": "stopped", "departure_observed": True,
                    "return_observed": True, "departure_measurement": measurement,
                    "observed_rotation_matrix": deepcopy(located["rotation_matrix"]),
                    "observed_lens": deepcopy(navigator.localizer.lens),
                    "final_observation_measurement": final_measurement}
        if native_observation is not None:
            evidence["native_pose_image_observation"] = native_observation
        self.store.confirm_binding(camera_id, job_id, point_id, expected_revision=self.get(camera_id, job_id)["revision"],
                                   position=position, destination=destination, evidence=evidence)

    @staticmethod
    async def _native_position(camera: Any, scanner: _Scan) -> dict | None:
        advertised = (getattr(camera, "_capabilities", None) or {}).get("position") or {}
        if (not advertised.get("pan_tilt_space")
                or any(type(advertised.get(axis)) not in (int, float)
                       or not math.isfinite(advertised[axis]) for axis in ("pan", "tilt"))):
            return None
        scanner._check()
        try:
            position = await camera.position()
        except PanoramaCaptureError as error:
            if error.code != "position_unavailable":
                raise
            # Missing optional telemetry must not hide a lost lease or cancellation.
            await camera._guard()
            scanner._check()
            return None
        scanner._check()
        return position

    @staticmethod
    async def _depart(scanner: _Scan, navigator: VisualNavigator, ray: list[float], *,
                      validation_departure: str | None = None) -> dict:
        # Back toward the observed approach, rather than farther past a panorama edge.
        first = .24
        for step in reversed(getattr(navigator, "trace", [])):
            if step.get("kind") == "native_reference":
                break
            if (step.get("axis") == "pan" and step.get("state") == "observed"
                    and step.get("response_qualified") is True
                    and type(step.get("amount")) in (int, float)
                    and math.isfinite(step["amount"]) and step["amount"] != 0):
                first = -math.copysign(.24, step["amount"])
                break
        # Backlash can make a preset repeatable from only one side. Never
        # substitute the opposite approach for an explicitly requested one.
        amounts = (first, -first)
        if validation_departure is not None:
            direction = {"negative_pan": -1, "positive_pan": 1}[validation_departure]
            amounts = (direction * MAXIMUM_NAVIGATION_PULSE_SECONDS,)
        for amount in amounts:
            scanner._check()
            scanner.last_frame = await scanner._reference_window()
            try:
                await navigator._pulse("pan", amount)
            except PanoramaCaptureError as error:
                if error.code not in {"visual_target_unreachable", "motion_not_observed"}:
                    raise
            if scanner.physical_state != "stopped":
                raise PanoramaCaptureError("stop_unconfirmed")
            for attempt in range(2):
                scanner._check()
                departure = await navigator.locate()
                try:
                    measurement = await navigator._target_measurement(ray, departure)
                    break
                except _ExpiredQualifiedFrame as error:
                    if attempt == 1:
                        raise
                    # Reobserve the completed departure; never repeat its pulse on expiry.
                    scanner.last_frame = await navigator._renew_localization_frame(error)
            displacement = (measurement or {}).get("center_error_pixels")
            if type(displacement) not in (int, float) or not math.isfinite(displacement) or displacement < 0:
                raise PanoramaCaptureError("native_reference_departure_unconfirmed")
            if displacement > MAXIMUM_LIVE_CENTER_ERROR_PIXELS:
                return measurement
            # A fresh, unambiguous stopped observation may prove a mechanical
            # boundary. Try the opposite bounded direction once, in the same budget.
        raise PanoramaCaptureError("native_reference_departure_unconfirmed")

    async def _approach(self, job: dict, ray: list[float], camera: Any, navigator: VisualNavigator) -> None:
        references = self.store.prepared_references(job["camera_id"], job["source_id"], job["binding"])
        references = await compatible_native_references(camera, references)
        if not references:
            return
        departure = await navigator.locate()
        plan = plan_native_approach(navigator.localizer, departure, ray, references)
        if plan is not None:
            reference, reference_ray, purpose = plan
            await camera.bind_reference_destination(reference["destination"], visual_model_sha256=navigator.localizer.model_digest)
            await navigator.approach_reference(reference["destination"], reference_ray, purpose=purpose)

    async def _run(self, camera_id: str, job_id: str) -> None:
        try:
            job = self.get(camera_id, job_id)
            async with self.panorama.reference_coordinator.hold(camera_id, job["source_id"], cancelled=lambda: self.is_cancelled(job_id)):
                self._update(camera_id, job_id, status="running", phase="starting")
                for item in job["items"]:
                    if item["status"] != "pending":
                        continue
                    if self.is_cancelled(job_id):
                        raise _Stopped
                    self._update(camera_id, job_id, phase="preparing", current_point_id=item["point_id"])
                    failure = None
                    scanner = None
                    try:
                        async with self._session(self.get(camera_id, job_id), item["point_id"]) as (camera, scanner, navigator):
                            try:
                                async with asyncio.timeout(180):
                                    await self._prepare_item(job, item, camera, scanner, navigator)
                            except BaseException as error:
                                failure = error
                                phase = self.get(camera_id, job_id)["phase"]
                                if (job["kind"] == "recognize" and isinstance(error, PanoramaCaptureError)
                                        and phase == "validating_return"
                                        and item["input"].get("destination")):
                                    # A failed new round trip supersedes only the frozen source's old qualification.
                                    self.store.invalidate_reference({"camera_id": camera_id, "source_id": job["source_id"],
                                        "id": item["point_id"], "revision": item["point_revision"],
                                        "binding": job["binding"], "destination": item["input"]["destination"]}, error.code)
                                status = "failed"
                                if (job["kind"] == "recognize" and phase == "visiting"
                                        and isinstance(error, PanoramaCaptureError) and error.code in {
                                            "panorama_visual_localization_failed", "panorama_visual_localization_ambiguous",
                                            "panorama_visual_support_insufficient", "panorama_target_outside_coverage",
                                        }):
                                    status = "unlocated"
                                if self.is_cancelled(job_id):
                                    status = "interrupted"
                                self._item(camera_id, job_id, item["point_id"], status=status, phase=status,
                                    error=getattr(error, "code", "point_preparation_failed"))
                            finally:
                                if not self.is_cancelled(job_id) and scanner.acquired:
                                    async with asyncio.timeout(90):
                                        await self._restore(job, camera, scanner, navigator)
                            if failure:
                                raise failure
                    except BaseException as error:
                        code = getattr(error, "code", "point_preparation_failed")
                        current = self.get(camera_id, job_id)
                        if current["status"] in _ACTIVE:
                            current_item = next(value for value in current["items"] if value["point_id"] == item["point_id"])
                            if current_item["status"] not in {"ready", "failed", "unlocated", "interrupted"}:
                                self._item(camera_id, job_id, item["point_id"], status="interrupted" if self.is_cancelled(job_id) else "failed",
                                           phase="interrupted" if self.is_cancelled(job_id) else "failed", error=code)
                        recovery = self.get(camera_id, job_id).get("recovery")
                        if (self.is_cancelled(job_id) or scanner is None or scanner.physical_state != "stopped"
                                or recovery and (recovery["state"] != "returned" or not recovery.get("cleanup_confirmed"))
                                or self.get(camera_id, job_id)["status"] == "recovery_required"):
                            raise
                current = self.get(camera_id, job_id)
                self._update(camera_id, job_id, status="completed" if all(item["status"] in {"ready", "removed"} for item in current["items"]) else "partial",
                             phase="complete", physical_state="stopped", current_point_id=None, last_observation_at=time.time())
        except BaseException as error:
            current = self.get(camera_id, job_id)
            if current["status"] in _ACTIVE:
                for item in current["items"]:
                    if item["status"] in {"pending", "running"}:
                        # Interrupting queued items must not move the physical progress marker.
                        self.store.update_item(camera_id, job_id, item["point_id"],
                                   expected_revision=self.get(camera_id, job_id)["revision"], status="interrupted", phase="interrupted",
                                   error="point_interrupted" if self.is_cancelled(job_id) else getattr(error, "code", "point_preparation_failed"))
                recovery = self.get(camera_id, job_id).get("recovery")
                pending_return = bool(recovery and (recovery["state"] != "returned" or not recovery.get("cleanup_confirmed")))
                self._update(camera_id, job_id, status="recovery_required" if pending_return else "interrupted" if self.is_cancelled(job_id) else "failed",
                             phase="interrupted" if self.is_cancelled(job_id) else "failed",
                             error="point_interrupted" if self.is_cancelled(job_id) else getattr(error, "code", "point_preparation_failed"))
        finally:
            self.tasks.pop(job_id, None)
            self.cancellation.pop(job_id, None)

    async def stop(self, camera_id: str, job_id: str) -> dict:
        session = self.sessions.get(job_id)
        if session is None:
            self.get(camera_id, job_id)  # Validate ownership before mutating cancellation.
        elif session[1].point_camera_id != camera_id:
            raise NavigationPointError("point_job_unavailable")
        self.cancelled.add(job_id)
        failure = None
        if session:
            # Stop this owner before waiting for any in-flight catalog transaction.
            try:
                await session[0].stop()
            except PanoramaCaptureError as error:
                failure = error.code
        current = await asyncio.to_thread(self.get, camera_id, job_id)
        if current["status"] in _ACTIVE:
            values = {"status": "stopping", "phase": "stopping"}
            if failure:
                values.update(physical_state="stop_unconfirmed", error=failure)
            # The cancellation by request key may already have persisted this exact transition.
            if any(current.get(key) != value for key, value in values.items()):
                return self._update(camera_id, job_id, **values)
        return current

    async def resume(self, camera_id: str, job_id: str, body: Any) -> dict:
        if job_id in self.resumptions or job_id in self.tasks or self.closed:
            raise NavigationPointError("point_job_not_resumable")
        self.cancelled.discard(job_id)
        self.cancellation.pop(job_id, None)

        async def run() -> dict:
            try:
                async with asyncio.timeout(120):
                    return await self._resume(camera_id, job_id, body)
            except PanoramaCaptureError as error:
                self.store.fail_resumption(camera_id, job_id, error=error.code)
                raise NavigationPointError(error.code) from None
            except TimeoutError:
                self.store.fail_resumption(camera_id, job_id, error="point_recovery_timeout")
                raise NavigationPointError("point_recovery_timeout") from None
            except _Stopped:
                self.store.fail_resumption(camera_id, job_id, error="point_interrupted")
                raise NavigationPointError("point_interrupted") from None
            except Exception as error:
                self.store.fail_resumption(camera_id, job_id, error=getattr(error, "code", "point_recovery_failed"))
                raise
            finally:
                self.resumptions.pop(job_id, None)

        task = asyncio.create_task(run())
        self.resumptions[job_id] = task
        # A browser disconnect does not abandon a leased physical operation.
        return await asyncio.shield(task)

    async def _resume(self, camera_id: str, job_id: str, body: Any) -> dict:
        async with self.locks.setdefault(job_id, asyncio.Lock()):
            job = self.get(camera_id, job_id)
            if job["revision"] != body.expected_revision:
                raise NavigationPointError("point_job_revision_conflict")
            if job_id in self.tasks or job["status"] not in {"interrupted", "partial", "failed", "recovery_required"}:
                raise NavigationPointError("point_job_not_resumable")
            available = {item["point_id"] for item in job["items"] if item["status"] not in {"ready", "removed"}}
            if body.point_ids is not None and (not set(body.point_ids) <= available
                    or len(set(body.point_ids)) != len(body.point_ids)):
                raise NavigationPointError("point_job_request_invalid")
            from .navigation_points import _blocks_motion
            if any(other["id"] != job_id and _blocks_motion(other) for other in self.store.snapshot(camera_id)["jobs"].values()):
                raise NavigationPointError("point_preparation_busy")
            await self._binding(job)
            if self.is_cancelled(job_id):
                raise _Stopped
            job = self.store.begin_resumption(camera_id, job_id, expected_revision=job["revision"])
            recovery = job.get("recovery")
            point_id = recovery["reference"]["point_id"] if recovery else job["items"][0]["point_id"]
            async with self.panorama.reference_coordinator.hold(camera_id, job["source_id"], cancelled=lambda: job_id in self.cancelled):
                async with self._session(job, point_id, recovering=True) as (camera, scanner, navigator):
                    if recovery and recovery.get("pending") and recovery.get("creation_status") != "resolved":
                        recovery = self.store.reconcile_recovery_creation(camera_id, job_id, presets=await camera._preset_inventory())
                    inventory = None
                    for item in self.get(camera_id, job_id)["items"]:
                        if item["status"] not in {"ready", "removed"} and item.get("creation"):
                            if inventory is None:
                                inventory = await camera._preset_inventory()
                            self.store.reconcile_creation(camera_id, job_id, item["point_id"], presets=inventory)
                    if recovery and (recovery["state"] != "returned" or not recovery.get("cleanup_confirmed")):
                        await self._restore(job, camera, scanner, navigator)
                    await scanner._confirm_stop(observation_timeout=10)
                    if scanner.physical_state != "stopped":
                        raise NavigationPointError("point_stop_observation_required")
                    scanner._check()
                # The session's final Stop and release must succeed before the
                # durable queue is made runnable again.
                if scanner.physical_state != "stopped":
                    raise NavigationPointError("point_stop_observation_required")
                if self.is_cancelled(job_id):
                    raise _Stopped
                job = self.store.resume_job(camera_id, job_id,
                    expected_revision=self.get(camera_id, job_id)["revision"], binding=job["binding"],
                    stopped_observation_at=time.time(), point_ids=body.point_ids)
            if job["status"] == "queued":
                self.schedule(job)
            return job

    async def shutdown(self) -> None:
        self.closed = True
        tasks = list(self.tasks.items()) + list(self.resumptions.items())
        for job_id, _ in tasks:
            self.cancelled.add(job_id)
        await asyncio.gather(*(task for _, task in tasks), return_exceptions=True)
