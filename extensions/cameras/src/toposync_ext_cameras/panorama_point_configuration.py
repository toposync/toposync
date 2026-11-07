"""Apply a saved point draft's crop with durable intent and authoritative readback.

The point catalog and ConfigStore are separate files. This coordinator records
uncertainty instead of claiming a transaction or compensating a competing edit.
It never opens a camera or schedules a preparation job.
"""

from __future__ import annotations

import asyncio
from copy import deepcopy
from typing import Any

from fastapi import FastAPI, HTTPException, Request
from pydantic import BaseModel, ConfigDict, Field

from .navigation_points import NavigationPointError
from .panorama import _error
from .source_panorama import SavePanoramaCrop, _geometry_identity, _identity


class ApplyPointConfiguration(BaseModel):
    model_config = ConfigDict(extra="forbid")

    artifact_id: str = Field(pattern=r"^[a-f0-9]{32}$")
    revision: int = Field(ge=1, strict=True)
    expected_revision: int = Field(ge=0, strict=True)
    expected_crop_revision: int = Field(ge=1, strict=True)
    idempotency_key: str = Field(min_length=1, max_length=256)


def public_application(state: dict, source_id: str) -> dict | None:
    applications = [application for application in state.get("applications", {}).values()
                    if application["source_id"] == source_id]
    if not applications:
        return None
    return _public(applications[-1])


def _public(application: dict) -> dict:
    result = {key: application[key] for key in (
        "id", "idempotency_key", "status", "draft_revision", "expected_crop_revision", "created_at", "updated_at", "error")}
    receipt = application.get("receipt")
    result["applied_crop_revision"] = receipt["reference"]["crop_revision"] if receipt else None
    result["retry_request"] = ({
        "artifact_id": application["binding"]["artifact_id"],
        "revision": application["binding"]["artifact_revision"],
        "expected_revision": application["request"]["expected_revision"],
        "expected_crop_revision": application["expected_crop_revision"],
        "idempotency_key": application["idempotency_key"],
    } if application["status"] in {"applying", "uncertain"} else None)
    return result


def require_applied_configuration(state: dict, source_id: str, binding: dict, pointer: dict,
                                  *, draft_revision: int | None = None) -> dict:
    """Gate admission on the current draft, or a running job on its frozen revision."""
    if draft_revision is None:
        draft = state["drafts"].get(source_id)
        if not draft or draft["binding"] != binding:
            raise NavigationPointError("point_configuration_not_applied")
        draft_revision = draft["revision"]
    for application in reversed(list(state.get("applications", {}).values())):
        if (application["source_id"] == source_id and application["status"] == "applied"
                and application["draft_revision"] == draft_revision and application["binding"] == binding
                and application["receipt"]["reference"] in (pointer.get("active"), pointer.get("candidate"))):
            return deepcopy(application)
    raise NavigationPointError("point_configuration_not_applied")


class PanoramaPointConfigurationService:
    def __init__(self, points: Any):
        self.points, self.store = points, points.store
        self.locks: dict[tuple[str, str], asyncio.Lock] = {}
        # No automatic retry: an interrupted write first needs pointer readback.
        self.store.recover_configurations()

    @property
    def sources(self) -> Any:
        # Panorama routes register before the source service during plugin startup.
        return self.points.app.state.camera_source_panorama

    def _lock(self, camera_id: str, source_id: str) -> asyncio.Lock:
        return self.locks.setdefault((camera_id, source_id), asyncio.Lock())

    async def _observe(self, request: Request, application: dict) -> tuple[dict, dict, dict, dict]:
        camera_id, source_id = application["camera_id"], application["source_id"]
        _, camera, source = await self.sources._context(camera_id, source_id, request)
        pointer = self.sources._pointer(source)
        try:
            binding, _ = self.points.panorama._source_artifact(
                camera, source, application["binding"]["artifact_id"],
                application["binding"]["artifact_revision"], require_active=False)
            context = self.points.point_binding(source, binding)
        except HTTPException:
            # A readable pointer with an unavailable or changed artifact cannot
            # certify this frozen application. No compensating crop write.
            binding, context = {}, {}
        application = self.store.reconcile_configuration(
            camera_id, application["id"], pointer=pointer, binding=context)
        return application, camera, source, binding

    async def _readback(self, request: Request, application: dict) -> tuple[dict, dict, dict, dict]:
        try:
            return await self._observe(request, application)
        except asyncio.CancelledError:
            self.store.configuration_uncertain(application["camera_id"], application["id"])
            raise
        except Exception:
            self.store.configuration_uncertain(application["camera_id"], application["id"])
            raise NavigationPointError("point_configuration_uncertain") from None

    async def reconcile_source(self, request: Request, camera_id: str, source_id: str) -> None:
        """Reconcile an interrupted application on a normal authorized catalog read."""
        lock = self._lock(camera_id, source_id)
        if lock.locked():
            # A concurrent GET must still report "applying" while the writer
            # waits for the source configuration coordinator.
            return
        async with lock:
            state = self.store.snapshot(camera_id)
            for application in state.get("applications", {}).values():
                if application["source_id"] != source_id or application["status"] not in {"applying", "uncertain"}:
                    continue
                try:
                    await self._observe(request, application)
                except Exception:
                    self.store.configuration_uncertain(camera_id, application["id"])

    async def apply(self, request: Request, camera_id: str, source_id: str,
                    body: ApplyPointConfiguration) -> dict:
        async with self._lock(camera_id, source_id):
            # Authorize and validate the artifact before persisting any intent.
            source, binding, _ = await self.points.context(
                request, camera_id, source_id, body.artifact_id, body.revision, write=True)
            try:
                application = self.store.begin_configuration(
                    camera_id, source_id, expected_revision=body.expected_revision,
                    expected_crop_revision=body.expected_crop_revision, idempotency_key=body.idempotency_key,
                    binding=self.points.point_binding(source, binding), pointer=self.sources._pointer(source))
                application, camera, source, binding = await self._readback(request, application)
                if application["status"] in {"applying", "uncertain"}:
                    try:
                        await self.sources.save_crop(
                            request, camera_id, source_id,
                            SavePanoramaCrop(artifact_id=body.artifact_id,
                                             expected_revision=application["expected_crop_revision"],
                                             crop=application["crop"]),
                            expected_pointer=deepcopy(application["baseline_pointer"]))
                    except asyncio.CancelledError:
                        self.store.configuration_uncertain(camera_id, application["id"])
                        raise
                    except Exception:
                        self.store.configuration_uncertain(camera_id, application["id"])
                    # A lost response may follow a successful ConfigStore write.
                    # Readback, not the exception or return value, decides success.
                    application, camera, source, binding = await self._readback(request, application)
                if application["status"] == "conflict":
                    raise NavigationPointError(application["error"] or "point_configuration_conflict")
                if application["status"] != "applied":
                    self.store.configuration_uncertain(camera_id, application["id"])
                    raise NavigationPointError("point_configuration_uncertain")
                state = self.store.snapshot(camera_id)
                reference = self.sources._pointer(source).get(application["selected"])
                draft = state["drafts"].get(source_id)
                if (reference != application["receipt"]["reference"] or not draft
                        or draft["revision"] != application["draft_revision"] or not binding
                        or self.points.point_binding(source, binding) != application["binding"]):
                    raise NavigationPointError("point_configuration_superseded")
                artifact = self.sources._public_artifact(
                    self.sources._artifact(body.artifact_id), reference,
                    current_identity=_identity(camera, source), current_geometry_identity=_geometry_identity(camera, source))
                return {"catalog": self.points.public(state, source, binding),
                        "artifact": artifact, "application": _public(application)}
            except NavigationPointError as error:
                status = 503 if error.code == "point_configuration_uncertain" else 409
                raise _error(error.code, "Não foi possível confirmar a configuração. Atualize o estado e tente novamente.", status) from None
            except (OSError, RuntimeError):
                # Do not include storage or transport exception text in a response.
                raise _error("point_configuration_uncertain", "A aplicação da configuração precisa ser confirmada. Atualize o estado e tente novamente.", 503) from None


def register_panorama_point_configuration_routes(app: FastAPI, points: Any) -> PanoramaPointConfigurationService:
    service = PanoramaPointConfigurationService(points)
    app.state.camera_point_configuration = service

    @app.post("/api/cameras/cameras/{camera_id}/sources/{source_id}/panorama/points/apply")
    async def apply(request: Request, camera_id: str, source_id: str, body: ApplyPointConfiguration) -> dict:
        return await service.apply(request, camera_id, source_id, body)

    return service
