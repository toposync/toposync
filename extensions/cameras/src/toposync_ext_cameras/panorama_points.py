"""Camera point inventory, drafts and explicit preparation operations."""

from __future__ import annotations

from copy import deepcopy
import asyncio
import json
import math
import time
import uuid
from typing import Any, Literal

from fastapi import FastAPI, Request
from PIL import Image
from pydantic import BaseModel, ConfigDict, Field, model_validator

from .navigation_points import NavigationPointError, NavigationPointStore, unqualified_creation_target, _resource_matches_binding
from .panorama_native_coordinates import fit_native_projection, project_native_position
from .panorama_navigation import MAXIMUM_LIVE_CENTER_ERROR_PIXELS
from .panorama import _error
from .processing.panorama_mapping import panorama_pixel_to_ray
from .source_panorama import PanoramaCrop


class _Input(BaseModel):
    model_config = ConfigDict(extra="forbid", allow_inf_nan=False)


class PointInput(_Input):
    id: str = Field(pattern=r"^[a-f0-9]{32}$")
    name: str | None = Field(default=None, max_length=128)
    persistence: Literal["preset", "absolute", "visual"]
    u: float | None = Field(default=None, ge=0, lt=1)
    v: float | None = Field(default=None, ge=0, le=1)

    @model_validator(mode="after")
    def position_pair(self) -> PointInput:
        if (self.u is None) != (self.v is None):
            raise ValueError("A point needs both panorama coordinates or neither")
        return self


class SavePointDraft(_Input):
    artifact_id: str = Field(pattern=r"^[a-f0-9]{32}$")
    revision: int = Field(ge=1, strict=True)
    expected_revision: int = Field(ge=0, strict=True)
    crop: PanoramaCrop
    points: list[PointInput] = Field(max_length=512)

    @model_validator(mode="after")
    def unique_points(self) -> SavePointDraft:
        if len({point.id for point in self.points}) != len(self.points):
            raise ValueError("A point can only occur once in a draft")
        return self


class StartPointJob(_Input):
    artifact_id: str = Field(pattern=r"^[a-f0-9]{32}$")
    revision: int = Field(ge=1, strict=True)
    expected_revision: int = Field(ge=0, strict=True)
    idempotency_key: str = Field(min_length=1, max_length=256)
    kind: Literal["recognize", "prepare"]
    validation_departure: Literal["negative_pan", "positive_pan"] | None = None
    point_ids: list[str] = Field(min_length=1, max_length=512)


class ResumePointJob(_Input):
    expected_revision: int = Field(ge=1, strict=True)
    point_ids: list[str] | None = Field(default=None, max_length=512,
        description="Omit to resume pending points; an empty list only recovers the starting view.")


class StopPointRequest(_Input):
    idempotency_key: str = Field(min_length=1, max_length=256)


class DeletePoints(_Input):
    artifact_id: str = Field(pattern=r"^[a-f0-9]{32}$")
    revision: int = Field(ge=1, strict=True)
    expected_revision: int = Field(ge=0, strict=True)
    point_ids: list[str] = Field(min_length=1, max_length=512)
    delete_camera_presets: Literal[True]

    @model_validator(mode="after")
    def unique_points(self) -> DeletePoints:
        if len(set(self.point_ids)) != len(self.point_ids):
            raise ValueError("A point can only be deleted once per request")
        return self


def _in_crop(u: float, v: float, crop: dict) -> bool:
    return ((u - crop["u_start"]) % 1 <= crop["u_width"] + 1e-9
            and crop["v_start"] - 1e-9 <= v <= crop["v_start"] + crop["v_height"] + 1e-9)


def _same_position(point: dict | None, u: float, v: float) -> bool:
    return bool(point and point.get("u") is not None and point.get("v") is not None
                and abs(point["u"] - u) <= 1e-9 and abs(point["v"] - v) <= 1e-9)


class PanoramaPointsService:
    def __init__(self, panorama: Any):
        self.panorama, self.app = panorama, panorama.app
        self.store = NavigationPointStore(panorama.root.parent / "navigation-points")
        self.store.recover_interrupted()
        from .panorama_point_jobs import PanoramaPointJobs
        self.worker = PanoramaPointJobs(self)
        self.deletion_locks: dict[str, asyncio.Lock] = {}

    async def context(self, request: Request, camera_id: str, source_id: str,
                      artifact_id: str, revision: int, *, write: bool = False) -> tuple[dict, dict, dict]:
        sources = self.app.state.camera_source_panorama
        sources._authorize(request, camera_id, write=write)
        _, camera, source = await sources._context(camera_id, source_id, request)
        binding, paths = self.panorama._source_artifact(camera, source, artifact_id, revision, require_active=False)
        return source, binding, paths

    @staticmethod
    def point_binding(source: dict, binding: dict) -> dict:
        return {"artifact_id": binding["id"], "artifact_revision": binding["revision"],
                "geometry": deepcopy(binding["geometry"]), "source_identity": {
                    "geometry_identity": binding["source_identity"], "source_id": source["id"],
                    "profile_token": (source.get("origin") or {}).get("profile_token"),
                }}

    async def _refresh(self, camera_id: str) -> tuple[dict, str | None]:
        before = self.store.snapshot(camera_id)
        error = None
        try:
            catalog = await self.app.state.camera_onvif_capabilities.inspect(camera_id, refresh=True)
            nodes = deepcopy(catalog["ptz_nodes"])
            profiles = {profile["token"]: profile.get("ptz") for profile in catalog.get("profiles", [])}
            for node in nodes:
                node.update(queried_at=catalog.get("queried_at"), valid_until=catalog.get("valid_until"),
                            capabilities_by_profile={token: profiles[token] for token in node["profile_tokens"]
                                                     if isinstance(profiles.get(token), dict)})
        except Exception:
            # Transport exceptions can contain authenticated endpoints.
            nodes, error = [], "point_inventory_unavailable"
        present = {("node", node["node_token"]) if node.get("node_token") is not None
                   else ("profile", node["profile_tokens"][0]) for node in nodes}
        for previous in before["inventories"].values():
            identity = (("node", previous["node_token"]) if previous.get("node_token") is not None
                        else ("profile", (previous.get("profile_tokens") or [None])[0]))
            if identity not in present:
                nodes.append({**previous, "status": "unknown", "presets": None})
        if not nodes:
            return before, error
        return self.store.merge_inventory(camera_id, nodes), error

    def public(self, state: dict, source: dict, binding: dict, *, error: str | None = None) -> dict:
        context = self.point_binding(source, binding)
        draft = state["drafts"].get(source["id"])
        compatible = bool(draft and draft["binding"] == context)
        draft_points = {point["id"]: point for point in draft["points"]} if compatible else {}
        crop = draft["crop"] if compatible and draft.get("crop") else binding.get("crop")
        crop = crop or {"u_start": 0, "u_width": 1, "v_start": 0, "v_height": 1}
        profile = context["source_identity"]["profile_token"]
        rows = []
        for point in state["points"].values():
            located = point.get("bindings", {}).get(source["id"], {}).get(context["artifact_id"])
            linked = bool(located and all(located.get(key) == value for key, value in context.items()))
            selected = draft_points.get(point["id"]) or (located if linked else None)
            resource = point.get("resource")
            if not resource and not point.get("bindings", {}).get(source["id"]) and point["id"] not in draft_points:
                continue
            u, v = (selected.get("u"), selected.get("v")) if selected else (None, None)
            status = located.get("status", point["status"]) if linked else point["status"]
            estimated = bool(status == "estimated" or linked
                             and (located.get("evidence") or {}).get("kind") == "native_projection")
            if estimated:
                status = "needs_revalidation"
            intent_changed = bool(point["id"] in draft_points and
                                  draft_points[point["id"]]["persistence"] != (point.get("destination") or {}).get("kind"))
            if point["id"] in draft_points and (intent_changed or not _same_position(located if linked else None, u, v)):
                status = "draft"
            elif located and not linked:
                status = "needs_revalidation"
            elif not selected:
                status = "unlocated"
            source_supported = not resource or bool(profile and profile in point.get("profile_tokens", []))
            reason = ("preset_missing" if resource and resource.get("present") is not True else
                      "point_source_unqualified" if not source_supported else
                      "point_binding_changed" if located and not linked and not selected else
                      "point_unlocated" if selected is None else
                      "point_outside_useful_area" if not _in_crop(u, v, crop) else None)
            persistence = (selected or {}).get("persistence") or (point.get("destination") or {}).get("kind") or ("preset" if resource else "visual")
            if point.get("deletion"):
                status = "pending" if point["deletion"]["status"] == "pending" else "failed"
                reason = point["deletion"].get("error") or "point_deletion_pending"
            rows.append({"id": point["id"], "name": point.get("name"),
                         "display_name": point.get("name") or (resource or {}).get("name") or f"Ponto {len(rows) + 1}",
                         "persistence": persistence, "u": u, "v": v, "status": status,
                         "estimated": estimated,
                         "origin": point.get("origin"), "ownership": point.get("ownership"),
                         "eligible": reason is None and not estimated, "reason": reason,
                         "resource_present": resource.get("present") if resource else None,
                         "source_supported": source_supported})
        inventories = deepcopy(list(state["inventories"].values()))
        now = time.time()
        for node in inventories:
            node["stale"] = bool(node.get("stale") or not isinstance(node.get("valid_until"), (int, float))
                                 or node["valid_until"] <= now)
        relevant = next((node for node in inventories if profile and profile in node.get("profile_tokens", [])), None)
        advertised = (relevant or {}).get("capabilities_by_profile", {}).get(profile)
        inventory_status = ("unknown" if error else "not_queried" if not inventories else
                            "contradictory" if any(node.get("status") == "contradictory" for node in inventories) else
                            "stale" if any(node["stale"] for node in inventories) else "current")
        return {"revision": state["revision"], "source_id": source["id"], "artifact_id": binding["id"],
                "artifact_revision": binding["revision"], "points": rows,
                "draft": None if draft is None else {"revision": draft["revision"], "binding_compatible": compatible,
                    "crop": draft.get("crop"), "points": [{key: value for key, value in point.items() if key != "ray"}
                                                           for point in draft["points"]]},
                "inventory": {"status": inventory_status, "nodes": inventories, "error": error},
                "capabilities": {"profile_token": profile, "status": "unknown" if advertised is None else
                                 "stale" if relevant["stale"] else "announced", "advertised": advertised,
                                 "physical_validation": "not_performed"},
                "application": self._application(state, source["id"]),
                "jobs": [self.job_public(job) for job in state["jobs"].values() if job["source_id"] == source["id"]]}

    @staticmethod
    def _application(state: dict, source_id: str) -> dict | None:
        from .panorama_point_configuration import public_application
        return public_application(state, source_id)

    async def catalog(self, request: Request, camera_id: str, source_id: str,
                      artifact_id: str, revision: int, *, refresh: bool = False) -> dict:
        source, binding, paths = await self.context(request, camera_id, source_id, artifact_id, revision)
        try:
            await self.app.state.camera_point_configuration.reconcile_source(request, camera_id, source_id)
            state, error = await self._refresh(camera_id) if refresh else (self.store.snapshot(camera_id), None)
            state = self._estimate_positions(camera_id, state, source, binding, paths)
            return self.public(state, source, binding, error=error)
        except NavigationPointError as error:
            raise _error(error.code, "Não foi possível consultar os pontos de navegação.") from None

    def _estimate_positions(self, camera_id: str, state: dict, source: dict, binding: dict, paths: dict) -> dict:
        context = self.point_binding(source, binding)
        groups = {}
        for point in state["points"].values():
            linked = point.get("bindings", {}).get(source["id"], {}).get(context["artifact_id"])
            if (not linked or linked.get("status") != "ready"
                    or any(linked.get(key) != value for key, value in context.items())
                    or not _resource_matches_binding(point, context)
                    or point.get("resource") and point["resource"].get("present") is not True):
                continue
            evidence = linked.get("evidence") or {}
            observation = evidence.get("native_pose_image_observation")
            measurement = evidence.get("final_observation_measurement") or evidence.get("measurement") or {}
            error = measurement.get("center_error_pixels")
            if (not observation or observation.get("qualified") is not True
                    or evidence.get("state") != "observed" or evidence.get("purpose") == "approach"
                    or evidence.get("verified") is False or evidence.get("arrival_verified") is False
                    or type(error) not in (int, float) or not math.isfinite(error)
                    or not 0 <= error <= MAXIMUM_LIVE_CENTER_ERROR_PIXELS
                    or evidence.get("physical_state") != "stopped"
                    or evidence.get("return_observed") is not True or evidence.get("departure_observed") is not True):
                continue
            sample = {**observation, "lens": evidence.get("observed_lens")}
            group = json.dumps([sample.get(key) for key in ("pan_tilt_space", "zoom", "zoom_space", "lens")], sort_keys=True)
            groups.setdefault(group, []).append(sample)
        models = [model for group in groups.values() if (model := fit_native_projection(group)) is not None]
        estimates = {}
        if models and binding["geometry"].get("projection") == "equirectangular":
            try:
                with Image.open(paths["coverage"]) as image:
                    mask = image.convert("L")
                    for point in state["points"].values():
                        linked = point.get("bindings", {}).get(source["id"], {}).get(context["artifact_id"])
                        if linked and (linked.get("evidence") or {}).get("kind") != "native_projection":
                            continue
                        resource = point.get("resource") or {}
                        if (not resource.get("present") or not _resource_matches_binding(point, context)
                                or context["source_identity"].get("profile_token") not in point.get("profile_tokens", [])):
                            continue
                        candidates = [projection for model in models
                                      if (projection := project_native_position(model, resource.get("position") or {})) is not None]
                        if len(candidates) != 1:
                            continue
                        projected = candidates[0]
                        column, row = min(mask.width - 1, int(projected["u"] * mask.width)), min(mask.height - 1, int(projected["v"] * mask.height))
                        if mask.getpixel((column, row)):
                            estimates[point["id"]] = projected
            except OSError:
                pass
        previous = {point["id"]: {key: value for key, value in linked.items() if key != "estimated_at"}
                    for point in state["points"].values()
                    if (linked := point.get("bindings", {}).get(source["id"], {}).get(context["artifact_id"]))
                    and (linked.get("evidence") or {}).get("kind") == "native_projection"}
        proposed = {identifier: {**context, **value, "status": "estimated"} for identifier, value in estimates.items()}
        if previous == proposed:
            return state
        return self.store.estimate_bindings(camera_id, source["id"], expected_revision=state["revision"],
                                            binding=context, estimates=estimates)

    async def save_draft(self, request: Request, camera_id: str, source_id: str, body: SavePointDraft) -> dict:
        source, binding, paths = await self.context(request, camera_id, source_id, body.artifact_id, body.revision, write=True)
        context = self.point_binding(source, binding)
        crop = body.crop.model_dump()
        try:
            state = self.store.snapshot(camera_id)
            if state["revision"] != body.expected_revision:
                raise NavigationPointError("point_revision_conflict")
            old_draft = state["drafts"].get(source_id)
            old_points = {point["id"]: point for point in old_draft["points"]} if old_draft and old_draft["binding"] == context else {}
            drafts, names = [], {}
            with Image.open(paths["coverage"]) as image:
                mask = image.convert("L")
                for point in body.points:
                    name = (point.name.strip() or None) if point.name is not None else None
                    previous = state["points"].get(point.id)
                    if point.u is None:
                        if previous is None:
                            raise NavigationPointError("point_unavailable")
                        names[point.id] = name
                        continue
                    if binding["geometry"]["projection"] != "equirectangular":
                        raise _error("movement_not_applicable", "Esta imagem não tem geometria panorâmica para posicionamento.", 422)
                    located = (previous or {}).get("bindings", {}).get(source_id, {}).get(context["artifact_id"])
                    located = located if located and all(located.get(key) == value for key, value in context.items()) else None
                    unchanged = _same_position(old_points.get(point.id) or located, point.u, point.v)
                    if previous and previous.get("resource"):
                        fixed = located or unqualified_creation_target(state, point.id, source_id, context)
                        if not fixed or not _same_position(fixed, point.u, point.v) or point.persistence != "preset":
                            raise NavigationPointError("point_preset_position_immutable")
                        if (fixed.get("evidence") or {}).get("kind") == "native_projection":
                            names[point.id] = name
                            continue
                    if not unchanged and not _in_crop(point.u, point.v, crop):
                        raise _error("point_outside_useful_area", "Escolha um ponto dentro da área útil.", 422)
                    column, row = min(mask.width - 1, int(point.u * mask.width)), min(mask.height - 1, int(point.v * mask.height))
                    if not mask.getpixel((column, row)):
                        raise _error("point_outside_coverage", "Este ponto não tem cobertura na panorâmica.", 422)
                    drafts.append({"id": point.id, "name": name, "persistence": point.persistence,
                                   "u": point.u, "v": point.v, "ray": panorama_pixel_to_ray(point.u, point.v)})
            state = self.store.save_draft(camera_id, source_id, expected_revision=body.expected_revision,
                                          binding=context, points=drafts, names=names, crop=crop)
            return self.public(state, source, binding)
        except NavigationPointError as error:
            raise _error(error.code, "Não foi possível salvar os pontos. Atualize o estado e tente novamente.") from None
        except OSError:
            raise _error("coverage_unavailable", "A cobertura da panorâmica não está disponível.") from None

    def get_job(self, camera_id: str, job_id: str) -> dict:
        return self.worker.get(camera_id, job_id)

    async def delete_points(self, request: Request, camera_id: str, source_id: str, body: DeletePoints) -> dict:
        source, binding, _ = await self.context(request, camera_id, source_id, body.artifact_id, body.revision, write=True)
        async with self.deletion_locks.setdefault(camera_id, asyncio.Lock()):
            state = self.store.snapshot(camera_id)
            self.store._revision(state, body.expected_revision)
            visible = {point["id"] for point in self.public(state, source, binding)["points"]}
            if not set(body.point_ids) <= visible:
                raise NavigationPointError("point_unavailable")
            points = [state["points"][identifier] for identifier in body.point_ids]
            resources = [point["deletion"]["resource"] if (point.get("deletion") or {}).get("status") == "pending"
                         else point.get("resource") for point in points]
            # A retired token may already belong to another preset; remove only its local record.
            resources = [resource if resource and resource.get("present") is not False else None for resource in resources]
            context = self.point_binding(source, binding)
            if any(resource and not _resource_matches_binding(point, context) for point, resource in zip(points, resources)):
                raise NavigationPointError("point_source_unqualified")
            lease = None
            removed, failures = [], []
            try:
                if any(resources):
                    try:
                        lease = await self.panorama.services.call("cameras.control.acquire", camera_id=camera_id,
                            camera_source_id=source_id, owner_kind="manual", owner_id="point-delete:" + uuid.uuid4().hex,
                            allow_preemption=False, ttl_s=30.0)
                    except Exception:
                        raise NavigationPointError("point_deletion_control_busy") from None
                self.store.begin_deletion(camera_id, body.point_ids, expected_revision=body.expected_revision)
                for point, resource in zip(points, resources):
                    error = None
                    try:
                        if resource:
                            await self.panorama.services.call("cameras.control.renew",
                                lease_id=lease["lease_id"], fence=lease["fence"], ttl_s=30.0)
                            await self.panorama.services.call("cameras.ptz.remove_preset", camera_id=camera_id,
                                camera_source_id=source_id, preset_token=resource["token"],
                                expected_preset_name=resource["name"])
                            presets = await self.panorama.services.call("cameras.ptz.list_presets",
                                camera_id=camera_id, camera_source_id=source_id)
                            if not isinstance(presets, list) or any(item["token"] == resource["token"] for item in presets):
                                raise NavigationPointError("point_deletion_unconfirmed")
                    except Exception:
                        # Authenticated transport errors must never enter a point or response.
                        error = "point_deletion_unconfirmed"
                    self.store.finish_deletion(camera_id, point["id"], error=error)
                    if error:
                        failures.append({"point_id": point["id"], "error": error})
                    else:
                        removed.append(point["id"])
            finally:
                if lease:
                    try:
                        await self.panorama.services.call("cameras.control.release", lease_id=lease["lease_id"], fence=lease["fence"])
                    except Exception:
                        raise NavigationPointError("point_deletion_release_unconfirmed") from None
            state, error = await self._refresh(camera_id) if any(resources) else (self.store.snapshot(camera_id), None)
            return {"catalog": self.public(state, source, binding, error=error), "removed_ids": removed, "failures": failures}

    def job_public(self, job: dict) -> dict:
        return self.worker.public(job)

    def blocks_camera(self, camera_id: str) -> bool:
        from .navigation_points import _blocks_motion
        state = self.store.snapshot(camera_id)
        return (any(_blocks_motion(job) for job in state["jobs"].values())
                or any((point.get("deletion") or {}).get("status") == "pending" for point in state["points"].values())
                or any(application["status"] in {"applying", "uncertain"}
                       for application in state.get("applications", {}).values()))

    def ensure_camera_available(self, camera_id: str) -> None:
        if self.blocks_camera(camera_id):
            raise NavigationPointError("point_preparation_busy")

    def find_job(self, camera_id: str, idempotency_key: str) -> dict | None:
        return next((job for job in self.store.snapshot(camera_id)["jobs"].values()
                     if job["idempotency_key"] == idempotency_key), None)

    async def wait_job(self, camera_id: str, job_id: str) -> dict:
        return await self.worker.wait(camera_id, job_id)

    async def stop_job(self, camera_id: str, job_id: str) -> dict:
        return await self.worker.stop(camera_id, job_id)

    def _job_response(self, camera_id: str, job: dict) -> dict:
        return {"job": self.job_public(job), "revision": self.store.snapshot(camera_id)["revision"]}

    async def _authorize_job(self, request: Request, camera_id: str, source_id: str, job_id: str,
                             *, control: bool = False) -> dict:
        sources = self.app.state.camera_source_panorama
        sources._authorize(request, camera_id, control=control, write=control)
        await sources._context(camera_id, source_id, request)
        job = self.get_job(camera_id, job_id)
        if job["source_id"] != source_id:
            raise NavigationPointError("point_job_unavailable")
        return job

    async def start_job(self, request: Request, camera_id: str, source_id: str, body: StartPointJob) -> dict:
        self.app.state.camera_source_panorama._authorize(request, camera_id, control=True, write=True)
        source, binding, _ = await self.context(request, camera_id, source_id, body.artifact_id, body.revision)
        state = self.store.snapshot(camera_id)
        context = self.point_binding(source, binding)
        replay = any(job["idempotency_key"] == body.idempotency_key for job in state["jobs"].values())
        sources = self.app.state.camera_source_panorama
        if not replay and hasattr(sources, "camera_busy") and sources.camera_busy(camera_id, except_recognition=True):
            raise NavigationPointError("point_preparation_busy")
        if body.kind == "prepare" and not replay:
            from .panorama_point_configuration import require_applied_configuration
            require_applied_configuration(state, source_id, context,
                                          self.app.state.camera_source_panorama._pointer(source))
            rows = {point["id"]: point for point in self.public(state, source, binding)["points"]}
            if any(point not in rows or not rows[point]["eligible"] for point in body.point_ids):
                raise NavigationPointError("point_outside_useful_area")
        job = self.store.create_job(camera_id, source_id, expected_revision=body.expected_revision,
            idempotency_key=body.idempotency_key, kind=body.kind, binding=context, point_ids=body.point_ids,
            validation_departure=body.validation_departure)
        self.worker.schedule(job)
        return self._job_response(camera_id, job)

    async def start_recognition(self, camera_id: str, source: dict, binding: dict, *, idempotency_key: str,
                                cancelled: Any = None) -> dict:
        if cancelled and cancelled():
            raise NavigationPointError("point_interrupted")
        previous = next((job for job in self.store.snapshot(camera_id)["jobs"].values()
                         if job["idempotency_key"] == idempotency_key), None)
        if previous:
            if (previous["kind"] != "recognize" or previous["source_id"] != source["id"]
                    or previous["binding"] != self.point_binding(source, binding)):
                raise NavigationPointError("point_idempotency_conflict")
            self.worker.schedule(previous, cancelled=cancelled)
            return self._job_response(camera_id, previous)
        state, error = await self._refresh(camera_id)
        if error:
            raise NavigationPointError(error)
        if cancelled and cancelled():
            raise NavigationPointError("point_interrupted")
        profile = (source.get("origin") or {}).get("profile_token")
        relevant = [node for node in state["inventories"].values() if profile in node.get("profile_tokens", [])]
        if not profile or not relevant or any(node.get("status") != "consulted" or node.get("stale") for node in relevant):
            raise NavigationPointError("point_inventory_unavailable")
        points = [point["id"] for point in state["points"].values() if (point.get("resource") or {}).get("present") is True
                  and profile in point.get("profile_tokens", [])]
        if not points:
            return {"job": None, "revision": state["revision"], "reason": "no_presets"}
        job = self.store.create_job(camera_id, source["id"], expected_revision=state["revision"], kind="recognize",
            idempotency_key=idempotency_key, binding=self.point_binding(source, binding), point_ids=points)
        self.worker.schedule(job, cancelled=cancelled)
        return self._job_response(camera_id, job)

    async def shutdown(self) -> None:
        await self.worker.shutdown()


def register_panorama_points_routes(app: FastAPI, panorama: Any) -> PanoramaPointsService:
    service = PanoramaPointsService(panorama)
    app.state.camera_panorama_points = service
    from .panorama_point_configuration import register_panorama_point_configuration_routes
    register_panorama_point_configuration_routes(app, service)
    route = "/api/cameras/cameras/{camera_id}/sources/{source_id}/panorama/points"

    @app.get(route)
    async def catalog(request: Request, camera_id: str, source_id: str,
                      artifact_id: str, revision: int, refresh: bool = False) -> dict:
        return await service.catalog(request, camera_id, source_id, artifact_id, revision, refresh=refresh)

    @app.put(route)
    async def save_draft(request: Request, camera_id: str, source_id: str, body: SavePointDraft) -> dict:
        return await service.save_draft(request, camera_id, source_id, body)

    @app.post(route + "/jobs")
    async def start_job(request: Request, camera_id: str, source_id: str, body: StartPointJob) -> dict:
        try:
            return await service.start_job(request, camera_id, source_id, body)
        except NavigationPointError as error:
            raise _error(error.code, "Não foi possível iniciar a preparação dos pontos.") from None

    @app.post(route + "/delete")
    async def delete_points(request: Request, camera_id: str, source_id: str, body: DeletePoints) -> dict:
        try:
            return await service.delete_points(request, camera_id, source_id, body)
        except NavigationPointError as error:
            raise _error(error.code, "Não foi possível concluir a exclusão dos pontos. Atualize a lista antes de tentar novamente.") from None

    @app.get(route + "/jobs/{job_id}")
    async def get_job(request: Request, camera_id: str, source_id: str, job_id: str) -> dict:
        try:
            job = await service._authorize_job(request, camera_id, source_id, job_id)
            return service._job_response(camera_id, job)
        except NavigationPointError as error:
            raise _error(error.code, "Esta preparação não está disponível.") from None

    @app.post(route + "/jobs/stop-request")
    async def stop_request(request: Request, camera_id: str, source_id: str, body: StopPointRequest) -> dict:
        try:
            sources = app.state.camera_source_panorama
            sources._authorize(request, camera_id, control=True, write=True)
            await sources._context(camera_id, source_id, request)
            job = service.store.cancel_job_request(camera_id, source_id, body.idempotency_key)
            if job is not None:
                job = await service.stop_job(camera_id, job["id"])
            return {"job": service.job_public(job) if job else None,
                    "revision": service.store.snapshot(camera_id)["revision"], "cancelled": True}
        except NavigationPointError as error:
            raise _error(error.code, "Não foi possível interromper esta solicitação.") from None

    @app.post(route + "/jobs/{job_id}/stop")
    async def stop_job(request: Request, camera_id: str, source_id: str, job_id: str) -> dict:
        try:
            await service._authorize_job(request, camera_id, source_id, job_id, control=True)
            return service._job_response(camera_id, await service.stop_job(camera_id, job_id))
        except NavigationPointError as error:
            raise _error(error.code, "Não foi possível interromper esta preparação.") from None

    @app.post(route + "/jobs/{job_id}/resume")
    async def resume_job(request: Request, camera_id: str, source_id: str, job_id: str, body: ResumePointJob) -> dict:
        try:
            await service._authorize_job(request, camera_id, source_id, job_id, control=True)
            return service._job_response(camera_id, await service.worker.resume(camera_id, job_id, body))
        except NavigationPointError as error:
            raise _error(error.code, "Não foi possível retomar esta preparação.") from None

    return service
