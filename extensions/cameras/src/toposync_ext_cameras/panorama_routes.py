"""Supervised round trips between two bound camera views.

A trial owns one normal panorama scan. Its evidence never enables generic
navigation, and reading a trial (including after restart) cannot resume it.
"""

from __future__ import annotations

import asyncio
import re
import time
from contextlib import asynccontextmanager
from copy import deepcopy
from typing import Annotated

import cv2
from fastapi import FastAPI, HTTPException, Request
from pydantic import AfterValidator, Field, StrictBool, model_validator

from .panorama import _PREFIX, PanoramaService, Revision, World, _digest, _error, _pending_return
from .panorama_capture import PanoramaCaptureError
from .panorama_navigation import (
    MAXIMUM_LIVE_CENTER_ERROR_PIXELS, VisualNavigator, localized_axis_measurement, select_prepared_preset,
)
from .panorama_scan import _return_confirmed, _write_image
from .panorama_zoom import ZoomObserver
from .processing.panorama_localization import frame_identity
from .processing.panorama_mapping import ray_to_image_pixel
from .processing.regions import simple_region

_REQUIRED_PASSES = 10
# Leave one second of the ten-second photo window for event confirmation.
_MAX_OUTBOUND_SECONDS = 9.0
_KEY = r"^[a-zA-Z0-9_-]{12,128}$"


def _confirmed(value: bool) -> bool:
    if not value:
        raise ValueError("Operator confirmation is required")
    return value


Confirmation = Annotated[StrictBool, AfterValidator(_confirmed)]


class RouteRevision(Revision, strict=True):
    pass


class RouteVertex(World, strict=True):
    pass


class RoutePoint(RouteRevision):
    id: str = Field(min_length=1, max_length=100)


class ZoomReference(RouteRevision):
    trial_id: str = Field(pattern=_KEY)


class RouteTrial(RouteRevision):
    home: RoutePoint
    sector: RoutePoint
    region: list[RouteVertex] = Field(min_length=3, max_length=64)
    idempotency_key: str = Field(pattern=_KEY)
    manual_check_confirmed: Confirmation
    zoom_source_id: str | None = Field(default=None, min_length=1, max_length=200)
    zoom_reference: ZoomReference | None = None

    @model_validator(mode="after")
    def validate_route(self) -> RouteTrial:
        if self.home.id == self.sector.id or not simple_region(self.region):
            raise ValueError("Choose two different prepared points and a simple ground region")
        if self.zoom_reference and not self.zoom_source_id:
            raise ValueError("Choose a zoom source before reviewing its reference images")
        return self


class RouteApproval(RouteRevision):
    coverage_confirmed: Confirmation
    zoom_gain_confirmed: Confirmation | None = None


def _points(spec: dict, references: list[dict]) -> tuple[dict, dict]:
    def resolve(key):
        point = spec[key]
        found = select_prepared_preset(references, point["id"], point["revision"])
        if found is None:
            raise _error("route_points_changed", "The prepared camera points have changed")
        return found

    home, sector = resolve("home"), resolve("sector")
    tokens = [point["destination"].get("preset_token") for point in (home, sector)]
    if not all(isinstance(token, str) and token.strip() for token in tokens) or tokens[0] == tokens[1]:
        raise _error("route_points_changed", "Choose two different prepared presets")
    return home, sector


def _binding(job: dict, home: dict, sector: dict) -> str:
    # A preset's public name is not its device identity or its measured pose.
    return _digest({"map": {key: job.get(key) for key in (
        "id", "revision", "camera_id", "source_id", "composition_id", "element_id",
        "_source_digest", "_composition_digest", "source_panorama")},
        "points": [home, sector]})


def _sector_bounds(rays: list, geometry: dict) -> dict | None:
    lens = geometry["lens"]
    pixels = [ray_to_image_pixel(ray, lens, rotation_matrix=geometry["rotation_matrix"]) for ray in rays]
    if not pixels or None in pixels:
        return None
    xs, ys = zip(*pixels)
    return {"x": min(xs) / lens["width"], "y": min(ys) / lens["height"],
            "width": (max(xs) - min(xs)) / lens["width"], "height": (max(ys) - min(ys)) / lens["height"]}


def _zoom_source(sources: list[dict], source_id: str) -> dict:
    matches = [source for source in sources if source["id"] == source_id and source.get("_identity")]
    if len(matches) != 1:
        raise _error("zoom_source_unavailable", "Choose an available zoom source on this camera")
    return matches[0]


def _zoom_proven(trial: dict, source_id: str) -> bool:
    stages = trial.get("stages", [])
    return ([stage["stage"] for stage in stages] == ["home", "arrival", "return"]
            and all((photo := stage.get("zoom")) and photo.get("source_id") == source_id
                    and photo.get("status") == "captured" and photo.get("image_url") for stage in stages))


def _zoom_path(service, job, url):
    # References are selected from a server-owned trial, never from a client URL or file path.
    if not isinstance(url, str):
        return None
    name = url.rsplit("/", 1)[-1]
    if re.fullmatch(r"(?:check|route)-[a-f0-9]{32}\.jpg", name) and service._image_url(job, name) == url:
        path = service.root / job["id"] / name
        if not path.is_symlink() and path.is_file():
            return path
    return None


def _reference_images(service, job, route: dict):
    def read(url):
        path = _zoom_path(service, job, url)
        image = cv2.imread(str(path)) if path else None
        if image is None:
            raise PanoramaCaptureError("zoom_reference_unavailable")
        return image

    if urls := route.get("_zoom_reference_images"):
        return {stage: read(urls[stage]) for stage in ("home", "arrival")}
    if passed := route["consecutive_passes"]:
        # Exclude the current attempt. Keep the starting view of the retained
        # streak fixed even when each individual return is within tolerance.
        previous = route["trials"][:-1]
        first = previous[-min(passed, len(previous))]
        return {"home": read(first["stages"][0]["zoom"]["image_url"])}
    return None


def _zoom_urls(route):
    urls = set(route.get("_zoom_reference_images", {}).values())
    for trial in route.get("trials", []):
        for stage in trial["stages"]:
            photo = stage.get("zoom", {})
            urls.update(photo[key] for key in ("image_url", "candidate_image_url") if photo.get(key))
    return urls


def is_route_image(service: PanoramaService, job: dict, filename: str) -> bool:
    if not filename.startswith("check-"):
        return filename.startswith("route-")
    # Earlier trials used the same file names as ordinary calibration checks.
    url = service._image_url(job, filename)
    return any(
        url in _zoom_urls(route) or url in route.get("_previous_zoom_urls", ())
        or any(stage.get("image_url") == url for trial in route["trials"] for stage in trial["stages"])
        for route in job.get("_attention_routes", {}).values()
    )


def authorize_route_control(service: PanoramaService, request: Request, camera_id: str) -> None:
    # The generic panorama image endpoint also serves agent kits with image access.
    principal = getattr(getattr(request.state, "auth_context", None), "principal", None)
    if getattr(principal, "is_agent", False):
        raise HTTPException(403, "Operation not available")
    service._authorize(request, camera_id, control=True, write=True)


def _public(route: dict) -> dict:
    return deepcopy({key: value for key, value in route.items() if not key.startswith("_")})


class RouteRun:
    """One operator request. Only the pinned pair can be visited, in order."""

    def __init__(self, service, request, job, route, home, sector, rays, *, started):
        self.service = service
        self.request = request
        self.job = job
        self.route = route
        self.trial = route["trials"][-1]
        self.home, self.sector = home, sector
        self.rays = rays
        self.cancelled = False
        self.started = started
        self.return_started = None
        self.before_final_stop = None
        self.zoom: ZoomObserver | None = None

    @classmethod
    async def for_recovery(cls, service, request, job, route_id):
        route = job.get("_attention_routes", {}).get(route_id)
        if not route:
            raise _error("return_reference_unavailable", "The original route is unavailable")
        refs = await service.prepared_references(
            request, job["camera_id"], job["source_id"], job["source_panorama"])
        home, sector = _points(route, refs)
        if route["_binding"] != _binding(job, home, sector):
            raise _error("route_points_changed", "The original route has changed")
        return cls(service, request, job, route, home, sector, [], started=time.monotonic())

    @staticmethod
    async def _check_stop(scanner) -> None:
        if not await scanner.camera.stop_receipt_is_current(scanner.last_stop_receipt):
            raise PanoramaCaptureError("stop_unconfirmed")
        scanner._check()

    def _authorize_departure(self) -> None:
        if self.request is not None and self.return_started is None:
            camera_id = self.job["camera_id"]
            self.service._authorize(self.request, camera_id)
            authorize_route_control(self.service, self.request, camera_id)

    async def _references(self) -> list[dict]:
        job = self.job
        await self.service._current(job, self.request)
        refs = await self.service.prepared_references(
            self.request, job["camera_id"], job["source_id"], job["source_panorama"])
        if self.home not in refs or self.sector not in refs:
            raise _error("route_points_changed", "The prepared camera points have changed")
        # A changed telephoto source prevents departure, never a safe return.
        if self.zoom is not None and self.return_started is None:
            await self._current_zoom()
        else:
            self._authorize_departure()
        return refs

    async def _visit(self, navigator: VisualNavigator, point: dict) -> dict:
        return await self.service.visit_reference(
            navigator.scanner.camera, navigator, point, point["ray"], "route", self._references)

    async def _return_home(self, navigator: VisualNavigator) -> None:
        scanner = navigator.scanner
        await self._check_stop(scanner)
        # A lost reply (including a process crash) cannot authorize a second return.
        scanner.checkpoint["route_return_reserved"] = True
        await scanner._persist()
        self.return_started = time.monotonic()
        observed = await self._visit(navigator, self.home)
        self.before_final_stop = frame_identity(observed["capture_evidence"])

    async def recover(self, navigator: VisualNavigator, navigation_binding: str, *, verify_only: bool) -> None:
        if self.route["_navigation_binding"] != navigation_binding:
            raise PanoramaCaptureError("return_binding_unverified")
        if verify_only:
            # The final Stop and visual comparison in finish are still mandatory.
            await navigator.scanner.camera.bind_reference_destination(
                self.home["destination"], visual_model_sha256=navigator.localizer.model_digest)
            self.before_final_stop = frame_identity(navigator.scanner.last_frame.get("capture_evidence"))
            return
        # Only an explicitly confirmed return from the original sector. No visual seeking.
        await navigator.scanner.camera.bind_reference_destination(
            self.sector["destination"], visual_model_sha256=navigator.localizer.model_digest)
        observed = await navigator.verify_stopped_view(self.sector["ray"], destination=self.sector["destination"])
        if not self._distinguishable("arrival", observed):
            raise PanoramaCaptureError("route_views_overlap")
        await self._return_home(navigator)

    def _distinguishable(self, label: str, evidence: dict) -> bool:
        # New frames and two successful preset receipts can describe the same
        # stationary view. Reject any observation that fits both endpoints.
        other = self.home if label == "arrival" else self.sector
        geometry = evidence["frame_geometry"]
        error = localized_axis_measurement(other["ray"], geometry["lens"], geometry)
        return error is None or error["center_error_pixels"] > MAXIMUM_LIVE_CENTER_ERROR_PIXELS

    async def _current_zoom(self) -> dict:
        camera_id = self.job["camera_id"]
        sources = await self.service.zoom_sources(camera_id, self.job["source_id"])
        self._authorize_departure()
        source = _zoom_source(sources, self.route["zoom_source_id"])
        if source["_identity"] != self.route["_zoom_binding"]:
            raise PanoramaCaptureError("zoom_source_changed")
        return source

    async def _open_zoom(self, camera) -> None:
        source = await self._current_zoom()
        references = await asyncio.to_thread(_reference_images, self.service, self.job, self.route)
        self.zoom = ZoomObserver(
            camera.capture_service, camera.dependencies, camera_id=self.job["camera_id"],
            source_id=source["id"], owner_id=f"panorama-route:{self.job['id']}:{self.trial['id']}",
            references=references, width=source.get("width") or 0, height=source.get("height") or 0,
            fps=source.get("fps"))
        await self.zoom.open()

    async def _zoom_photo(self, label, stopped_at, opening):
        details = {"source_id": self.route["zoom_source_id"], "status": "failed",
                   "reason": "zoom_source_unavailable", "person_visible": None}
        try:
            if opening is not None:
                await opening
            photo = await self.zoom.photo(label, stopped_at=stopped_at)
            await self._current_zoom()
            if photo.details.get("source_id") != details["source_id"]:
                raise PanoramaCaptureError("zoom_source_changed")
            if photo.frame is None or photo.details["status"] != "captured":
                return {**details, **photo.details, "status": "failed"}
            height, width = photo.frame["image"].shape[:2]
            if self.route.setdefault("_zoom_dimensions", [width, height]) != [width, height]:
                raise PanoramaCaptureError("zoom_source_changed")
            if self.request is None:
                # Keep capture provenance in the private attention receipt only.
                evidence = photo.frame.get("capture_evidence")
                if not frame_identity(evidence) or not evidence.get("published_at"):
                    raise PanoramaCaptureError("zoom_frame_unverified")
                details["capture_evidence"] = {**evidence, "camera_id": self.job["camera_id"],
                                               "source_id": details["source_id"]}
            url = await self.service.save_check_image(self.job, photo.frame, route_trial=True)
            details.update(photo.details, image_url=url)
            if photo.candidate is not None and self.trial["reason"]:
                details["candidate_confirmed"] = False
            elif photo.candidate is not None:
                try:
                    details["candidate_image_url"] = await self.service.save_check_image(self.job, photo.candidate, route_trial=True)
                except Exception:
                    # The independently validated post-stop photo is still usable.
                    details["candidate_confirmed"] = False
        except PanoramaCaptureError as error:
            details["reason"] = error.code
        except Exception:
            # A reader failure cannot strand the camera at a known, stopped sector.
            details["reason"] = "zoom_capture_failed"
        return details

    async def _record(self, navigator, label, evidence, started, *, opening_zoom=None):
        stopped_at = time.monotonic()
        scanner = navigator.scanner
        if (not evidence.get("verified") or evidence.get("kind") != "visual_aim_verified"
                or evidence.get("commands") != {"home": 0, "arrival": 1, "return": 2}[label]
                or evidence.get("capture_evidence") != scanner.last_frame.get("capture_evidence")):
            raise PanoramaCaptureError("visual_native_reference_unconfirmed")
        image_url = await self.service.save_check_image(self.job, scanner.last_frame, route_trial=True)
        stage = {
            "stage": label, "elapsed_seconds": stopped_at - started, "commands": evidence["commands"],
            "center_error_pixels": evidence["measurement"]["center_error_pixels"],
            "analysis_width": evidence["frame_geometry"]["analysis_width"],
            "validation_p95_pixels": evidence["frame_geometry"]["validation_p95_pixels"],
            "sequence": evidence["capture_evidence"]["sequence"],
            "source_id": self.job["source_id"], "image_url": image_url,
        }
        if self.route.get("zoom_source_id"):
            if bounds := _sector_bounds(self.rays, evidence["frame_geometry"]):
                stage["sector_bounds"] = bounds
            stage["zoom"] = await self._zoom_photo(label, stopped_at, opening_zoom)
            if label == "arrival" and stage["zoom"]["status"] == "captured":
                stage["photo_seconds"] = time.monotonic() - self.started
        self.trial["stages"].append(stage)
        self.service._save(self.job)
        if "zoom" in stage:
            await self._check_stop(scanner)
            if label == "home" and stage["zoom"]["status"] != "captured":
                raise PanoramaCaptureError(stage["zoom"]["reason"] or "zoom_capture_failed")

    async def run(self, navigator: VisualNavigator, navigation_binding: str) -> None:
        scanner = navigator.scanner
        if self.route.get("_navigation_binding") != navigation_binding:
            self.route["consecutive_passes"] = 0
            self.route["_navigation_binding"] = navigation_binding
            if self.route.get("zoom_source_id"):
                self.route["trials"] = [self.trial]
                self.route.pop("zoom_reference", None)
                self.route.pop("_zoom_reference_images", None)
                self.route.pop("_zoom_dimensions", None)
        await scanner.camera.bind_reference_destination(
            self.home["destination"], visual_model_sha256=navigator.localizer.model_digest)
        await scanner.camera.verify_bound_preset(self.home["destination"])
        await self._references()
        # Start only the reader in parallel. The home photo must still be
        # newer than the verified wide view, even when the reader was warm.
        opening_zoom = asyncio.create_task(self._open_zoom(scanner.camera)) if self.route.get("zoom_source_id") else None
        try:
            observed = await navigator.verify_stopped_view(self.home["ray"], destination=self.home["destination"])
            await self._check_stop(scanner)
            if not self._distinguishable("home", observed):
                raise PanoramaCaptureError("route_views_overlap")
            await self._record(navigator, "home", observed, self.started, opening_zoom=opening_zoom)
        finally:
            if opening_zoom is not None:
                opening_zoom.cancel()
                await asyncio.gather(opening_zoom, return_exceptions=True)

        if self.request is not None:
            self._authorize_departure()

            def guard():
                scanner._check()
                self._authorize_departure()

            scanner.camera.dispatch_guard = guard

        # Keep the unmodified starting view for the existing supervised recovery
        # procedure. Never create, overwrite or delete a device preset here.
        path = scanner.directory / "initial-reference.jpg"
        await asyncio.to_thread(_write_image, path, scanner.last_frame["image"])
        scanner.checkpoint.update(initial_path=str(path), route_id=self.route["id"],
                                  initial_zoom=scanner.last_pose.get("zoom"),
                                  initial_reference_evidence=scanner.last_frame.get("return_reference_evidence"))
        await scanner._persist()
        outbound = time.monotonic()
        if self.zoom is not None:
            self.zoom.begin_outbound()
        try:
            observed = await self._visit(navigator, self.sector)
        except PanoramaCaptureError as error:
            # Only a positively localized, stopped endpoint permits the return.
            if error.code != "visual_route_off_center":
                raise
            self.trial["reason"] = error.code
        else:
            self.trial["outbound_seconds"] = time.monotonic() - self.started
            if not self._distinguishable("arrival", observed):
                self.trial["reason"] = "route_views_overlap"
            elif not _sector_bounds(self.rays, observed["frame_geometry"]):
                self.trial["reason"] = "route_sector_outside_view"
            elif self.trial["outbound_seconds"] >= _MAX_OUTBOUND_SECONDS:
                self.trial["reason"] = "route_too_slow"
            try:
                await self._record(navigator, "arrival", observed, outbound)
            except (HTTPException, OSError):
                # A photograph failure cannot strand a camera at a known view.
                self.trial["reason"] = "capture_write_failed"

        await self._return_home(navigator)

    async def finish(self, navigator: VisualNavigator, *, recovering: bool) -> dict:
        scanner = navigator.scanner
        await self._references()
        if self.before_final_stop is None:
            raise PanoramaCaptureError("frame_identity_unverified")
        observed = await navigator.verify_stopped_view(
            self.home["ray"], destination=self.home["destination"], after=self.before_final_stop)
        if not self._distinguishable("return", observed):
            raise PanoramaCaptureError("route_views_overlap")
        comparison = await scanner._validate_return(
            scanner._private_image(scanner.checkpoint["initial_path"]), scanner.last_frame,
            maximum_error_pixels=MAXIMUM_LIVE_CENTER_ERROR_PIXELS)
        if not _return_confirmed(comparison, MAXIMUM_LIVE_CENTER_ERROR_PIXELS):
            raise PanoramaCaptureError("route_return_unconfirmed")
        await self._check_stop(scanner)
        scanner.checkpoint.pop("route_id", None)
        scanner.checkpoint.pop("route_return_reserved", None)
        scanner.checkpoint.pop("initial_path", None)
        await scanner._persist()
        if not recovering:
            await self._record(navigator, "return", observed, self.return_started)
        return observed


class AttentionRoutes:
    def __init__(self, service: PanoramaService):
        self.service = service
        self.running: dict[str, RouteRun] = {}
        self._reserved: set[str] = set()
        for job in service.jobs.values():
            for route in job.get("_attention_routes", {}).values():
                if route["status"] == "running":
                    self._complete(job, route, "process_interrupted")

    def _job(self, request, camera_id, job_id, revision=None):
        authorize_route_control(self.service, request, camera_id)
        self.service._authorize(request, camera_id)
        return self.service._job(camera_id, job_id, revision)

    async def _references(self, request, job):
        await self.service._current(job, request)
        active = await self.service.get_active(camera_id=job["camera_id"], source_id=job["source_id"],
            composition_id=job["composition_id"], element_id=job["element_id"])
        if ((active.get("job") or {}).get("id") != job["id"] or not job.get("source_panorama")
                or (job.get("solution") or {}).get("type") != "panorama_ray_plane_v1"):
            raise _error("route_unavailable", "Select the active panoramic mapping")
        refs = await self.service.prepared_references(
            request, job["camera_id"], job["source_id"], job["source_panorama"])
        return [ref for ref in refs if ref["destination"]["kind"] == "preset"
                and ref["destination"].get("preserve_zoom") is True]

    @staticmethod
    def _current(route, job, refs, zoom_sources):
        try:
            if route["_binding"] != _binding(job, *_points(route, refs)):
                return False
            source_id = route.get("zoom_source_id")
            return not source_id or route.get("_zoom_binding") == _zoom_source(zoom_sources, source_id)["_identity"]
        except HTTPException:
            return False

    async def catalog(self, request: Request, camera_id: str, job_id: str):
        job = self._job(request, camera_id, job_id)
        refs = await self._references(request, job)
        sources = await self.service.zoom_sources(camera_id, job["source_id"])
        self._job(request, camera_id, job_id)
        routes = []
        for route in job.get("_attention_routes", {}).values():
            result = _public(route)
            if not self._current(route, job, refs, sources):
                result.update(status="stale", consecutive_passes=0)
            routes.append(result)
        return {"points": [{key: ref.get(key) for key in ("id", "name", "revision")} for ref in refs],
                "zoom_sources": [{"id": source["id"], "name": source["name"]} for source in sources],
                "routes": routes, "running": job_id in self.running, "recovery_required": _pending_return(job)}

    def _receipt(self, job, key):
        return self.service.root / job["id"] / "route-trials" / (_digest(key) + ".json")

    def _complete(self, job, route, reason):
        trial = route["trials"][-1]
        if not reason and (not job.get("stop_confirmed") or _pending_return(job)
                or [item["stage"] for item in trial["stages"]] != ["home", "arrival", "return"]):
            reason = "route_return_unconfirmed"
        if source_id := route.get("zoom_source_id"):
            trial["mechanical_passed"] = not reason
            if not reason and trial.get("zoom_release_failed"):
                reason = "zoom_capture_failed"
            if not reason and not _zoom_proven(trial, source_id):
                reason = next((photo["reason"] for stage in trial["stages"]
                               if (photo := stage.get("zoom")) and photo.get("reason")), "zoom_capture_failed")
        status = "passed" if not reason else (
            "interrupted" if reason in {"capture_cancelled", "process_interrupted"} else "failed")
        trial.update(status=status, reason=reason, stop_confirmed=job.get("stop_confirmed") is True)
        route.update(status=status, consecutive_passes=route["consecutive_passes"] + 1 if not reason else 0)
        retired = set()
        if "_previous_zoom_urls" in route and not _pending_return(job):
            retired = set(route.pop("_previous_zoom_urls")) - _zoom_urls(route)
        self.service._save(job)
        result = _public(route)
        self.service._atomic(self._receipt(job, trial["id"]), {"input": route["_input"], "result": result})
        # Never remove the initial recovery image, a reviewed pair, or a wide photo.
        for url in retired:
            try:
                if path := _zoom_path(self.service, job, url):
                    path.unlink()
            except OSError:
                continue
        return result

    @asynccontextmanager
    async def _exclusive(self, job: dict):
        # The source lock serializes mapping changes. A second button press,
        # even during discovery, must be rejected instead of queued behind it.
        camera_id = job["camera_id"]
        if camera_id in self.service.busy or camera_id in self._reserved:
            raise _error("camera_busy", "Another camera operation is active")
        self._reserved.add(camera_id)
        try:
            async with self.service.reference_coordinator.hold(camera_id, job["source_id"]):
                yield
        finally:
            self._reserved.remove(camera_id)

    def _previous(self, job, key, digest=None):
        path = self._receipt(job, key)
        receipt = self.service._read(path)
        if receipt is not None:
            if digest is not None and receipt.get("input") != digest:
                raise _error("route_key_conflict", "This trial request is already reserved")
            if "result" in receipt:
                return receipt["result"]
            current = self.running.get(job["id"])
            if current and current.trial["id"] == key:
                return _public(current.route)
            raise _error("route_key_conflict", "The previous trial did not finish")
        if path.exists():
            raise _error("route_key_conflict", "The previous trial cannot be read")
        return None

    async def result(self, request: Request, camera_id: str, job_id: str, idempotency_key: str):
        job = self._job(request, camera_id, job_id)
        result = self._previous(job, idempotency_key)
        if result is None:
            raise _error("route_trial_unavailable", "This trial is not available", 404)
        return result

    @staticmethod
    def _zoom_route(route, existing, source, review):
        route["_zoom_binding"] = source["_identity"]
        for key in ("_zoom_dimensions", "zoom_reference", "_zoom_reference_images"):
            if key in existing:
                route[key] = existing[key]
        if review is None:
            return
        trial = next((item for item in existing.get("trials", []) if item["id"] == review.trial_id), None)
        if (not trial or review.revision != existing["revision"] or trial["status"] != "passed"
                or not _zoom_proven(trial, source["id"])):
            raise _error("zoom_reference_unavailable", "Review a completed trial of this route")
        # Only the stopped pair survives beyond the trial history. Replacing it requires another review.
        route["zoom_reference"] = review.model_dump()
        route["_zoom_reference_images"] = {stage["stage"]: stage["zoom"]["image_url"]
                                           for stage in trial["stages"] if stage["stage"] != "return"}

    async def trial(self, request: Request, camera_id: str, job_id: str, body: RouteTrial):
        started = time.monotonic()
        service = self.service
        job = self._job(request, camera_id, job_id, body.revision)
        key = body.idempotency_key
        digest = _digest(body.model_dump(exclude_none=True))
        previous = self._previous(job, key, digest)
        if previous is not None:
            return previous
        spec = body.model_dump(include={"home", "sector", "region", "zoom_source_id"}, exclude_none=True)
        async with self._exclusive(job):
            refs = await self._references(request, job)
            if _pending_return(job):
                raise _error("return_cleanup_required", "Confirm the starting view before another trial")
            home, sector = _points(spec, refs)
            rays = [service._target(job, point)["ray"] for point in spec["region"]]
            localizer = await service.reference_localizer(camera_id, job["source_id"], job["source_panorama"])
            if not _sector_bounds(rays, {"lens": localizer.lens, "rotation_matrix": sector["rotation_matrix"]}):
                raise _error("route_sector_outside_view", "The prepared view misses the sector", 422)

            binding = _binding(job, home, sector)
            route_id = _digest(spec)[:32]
            previous = job.get("_attention_routes", {}).get(route_id, {})
            existing = previous
            if existing.get("_binding") != binding:
                existing = {}
            if body.zoom_source_id:
                sources = await service.zoom_sources(camera_id, job["source_id"])
                source = _zoom_source(sources, body.zoom_source_id)
                if source["_identity"] != existing.get("_zoom_binding"):
                    existing = {}
            self._job(request, camera_id, job_id, body.revision)
            route = {**spec, "id": route_id, "revision": previous.get("revision", 0) + 1,
                     "_binding": binding, "_input": digest, "_navigation_binding": existing.get("_navigation_binding"),
                     "required_passes": _REQUIRED_PASSES, "consecutive_passes": existing.get("consecutive_passes", 0),
                     "trials": [*existing.get("trials", [])[1 - _REQUIRED_PASSES:],
                                {"id": key, "status": "running", "reason": "", "stages": []}],
                     "status": "running"}
            if body.zoom_source_id:
                self._zoom_route(route, existing, source, body.zoom_reference)
                route["_previous_zoom_urls"] = sorted(_zoom_urls(previous).union(previous.get("_previous_zoom_urls", [])))
            run = RouteRun(service, request, job, route, home, sector, rays, started=started)
            path = self._receipt(job, key)
            if path.exists():
                raise _error("route_key_conflict", "The request was stopped or already submitted")
            service._atomic(path, {"input": digest})
            job.setdefault("_attention_routes", {})[route_id] = route
            service._save(job)
            self.running[job_id] = run
            try:
                await service._visual_operation_with_pinned_reference(
                    request, job, None, route_trial=run, maximum_commands=2)
                reason = run.trial["reason"]
            except HTTPException as error:
                reason = error.detail.get("code", "capture_failed") if isinstance(error.detail, dict) else "capture_failed"
            except PanoramaCaptureError as error:
                reason = error.code
            except asyncio.CancelledError:
                self._complete(job, route, "capture_cancelled")
                raise
            except Exception:
                self._complete(job, route, "capture_failed")
                raise
            finally:
                try:
                    if run.zoom is not None:
                        await run.zoom.close()
                except Exception:
                    run.trial["zoom_release_failed"] = True
                finally:
                    self.running.pop(job_id, None)
            # A concurrent Stop resets the in-flight observation. Only the
            # completed cleanup can distinguish cancellation from a failed Stop.
            if run.cancelled and job.get("stop_confirmed") and reason in {"", "stop_unconfirmed"}:
                reason = "capture_cancelled"
            result = self._complete(job, route, reason)
            # Revocation during capture must not suppress cleanup or return private photos.
            self._job(request, camera_id, job_id)
            return result

    async def stop(self, request: Request, camera_id: str, job_id: str, idempotency_key: str, body: RouteRevision):
        job = self._job(request, camera_id, job_id, body.revision)
        path = self._receipt(job, idempotency_key)
        run = self.running.get(job_id)
        if run and run.trial["id"] == idempotency_key:
            run.cancelled = True
            await self.service.stop_navigation(job)
        elif not path.exists():
            # A stop can reach the server ahead of the original HTTP request.
            self.service._atomic(path, {"stopped": True})
        return {"ok": True}

    async def approve(self, request: Request, camera_id: str, job_id: str, route_id: str, body: RouteApproval):
        job = self._job(request, camera_id, job_id)
        async with self._exclusive(job):
            refs = await self._references(request, job)
            route = job.get("_attention_routes", {}).get(route_id)
            source_id = (route or {}).get("zoom_source_id")
            sources = await self.service.zoom_sources(camera_id, job["source_id"]) if source_id else []
            self._job(request, camera_id, job_id)
            if (not route or route["revision"] != body.revision or route["status"] != "passed"
                    or route["consecutive_passes"] < _REQUIRED_PASSES or _pending_return(job)
                    or not self._current(route, job, refs, sources)):
                raise _error("route_not_ready", "Complete and review the current round trips before approval")
            if source_id:
                if (not body.zoom_gain_confirmed or len(route["trials"]) != _REQUIRED_PASSES
                        or any(trial["status"] != "passed" or not _zoom_proven(trial, source_id)
                               for trial in route["trials"])
                        or any(not _zoom_path(self.service, job, stage["zoom"]["image_url"])
                               for trial in route["trials"] for stage in trial["stages"])):
                    raise _error("zoom_review_required", "Review the zoom photos and confirm their benefit")
                route["zoom_gain_confirmed"] = True
            elif body.zoom_gain_confirmed:
                raise _error("zoom_review_required", "This route has no zoom photos")
            route.update(status="approved", revision=body.revision + 1)
            self.service._save(job)
            return _public(route)


def register_attention_routes(app: FastAPI, service: PanoramaService) -> None:
    from .panorama_attention_routes import ApprovedRoutes

    routes = AttentionRoutes(service)
    approved = ApprovedRoutes(routes)
    service.services.register("cameras.panorama.check_attention_route", approved.check)
    service.services.register("cameras.panorama.resolve_attention_route", approved.resolve)
    service.services.register("cameras.panorama.run_attention_route", approved.execute)
    prefix = _PREFIX + "/{job_id}/attention-routes"
    app.get(prefix)(routes.catalog)
    app.get(prefix + "/trials/{idempotency_key}")(routes.result)
    app.post(prefix + "/trials")(routes.trial)
    app.post(prefix + "/trials/{idempotency_key}/stop")(routes.stop)
    app.post(prefix + "/{route_id}/approve")(routes.approve)
