from __future__ import annotations

import asyncio
import json
import logging
import math
import sqlite3
import time
from typing import Any, Literal

from fastapi import APIRouter, HTTPException, Query, Request
from fastapi.responses import StreamingResponse
from pydantic import BaseModel, ConfigDict, Field

from toposync.runtime.auth import AuthContext, AuthPrincipal, AuthRuntime
from toposync.runtime.notifications.access import NotificationAccess

from . import optical_point
from .bindings import attention_bindings, live_observer_binding_issue
from .constants import API_PREFIX, OPERATOR_ID_REQUEST
from .controller import PtzAttentionController
from .models import AttentionProfile, DeviceStatus, PanoramaDestination, effective_mode
from .store import (
    AttentionStore,
    DeviceProfileConflictError,
    ProfileAlreadyExistsError,
    ProfileNotFoundError,
)


_LOGGER = logging.getLogger(__name__)


class _StrictBody(BaseModel):
    model_config = ConfigDict(extra="forbid")


class ProfileCommand(_StrictBody):
    profile_id: str


class SuspensionCommand(_StrictBody):
    action: Literal["pause", "hold", "resume"]
    revision: int = Field(strict=True, ge=0)


def _available_services(controller: PtzAttentionController, profiles: list[AttentionProfile]) -> dict[str, bool]:
    available = controller.service_status()
    for profile in profiles:
        available.update(controller.service_status(profile))
    for name in (*optical_point.SERVICES, *optical_point.FOCUS_SERVICES, "cameras.panorama.get_active"):
        available[name] = controller.has_service(name)
    return available


class _EventFocusAccess:
    """Share occurrence checks within one response, never across stream messages."""

    def __init__(self, request: Request) -> None:
        self._occurrences = getattr(getattr(request.app.state, "notifications", None), "occurrences", None)
        self._access = NotificationAccess(request) if getattr(request.app.state, "auth", None) else None
        self._readable: dict[str, bool] = {}

    async def _can_read(self, identifier: str | None) -> bool:
        if not isinstance(identifier, str) or not identifier or self._occurrences is None or self._access is None:
            return False
        if identifier not in self._readable:
            try:
                document = await asyncio.to_thread(self._occurrences.get, identifier, read_filter=self._access)
            except (HTTPException, sqlite3.Error, RuntimeError):
                document = None
            self._readable[identifier] = bool(
                document and document.get("id") == identifier and document.get("status") in {"OPEN", "UPDATE", "CLOSE"}
            )
        return self._readable[identifier]

    async def device(self, item: DeviceStatus, profile: AttentionProfile) -> dict[str, Any]:
        if profile.event_focus is None:
            return item.public_payload()
        focus = item.event_focus
        visible_key = ""
        if (focus and focus.event_key == item.active_event_key
                and focus.camera_id == profile.camera_id and focus.source_id == profile.source_id
                and await self._can_read(focus.occurrence_id)):
            visible_key = focus.event_key
        payload = item.public_payload(include_event_focus=bool(visible_key))
        if not visible_key:
            payload.update(active_event_key="", active_target=None, observed_framing=None,
                           following_framing=None, estimated_group_framing=None, active_priority=None)
        if item.candidate_event_key != visible_key:
            payload["candidate_event_key"] = ""
        return payload

    async def decision(self, item: dict[str, Any]) -> dict[str, Any] | None:
        details = item.get("details") or {}
        if not details.get("event_focus") and "occurrence_id" not in details:
            return item
        if not await self._can_read(details.get("occurrence_id")):
            return None
        return {**item, "details": {key: value for key, value in details.items() if key != "occurrence_id"}}


def create_router(
    controller: PtzAttentionController,
    store: AttentionStore,
    config_store: Any | None = None,
) -> APIRouter:
    router = APIRouter(prefix=API_PREFIX, tags=["ptz-attention"])

    @router.get("/catalog")
    async def catalog(request: Request) -> dict[str, Any]:
        _require_authenticated(request)
        profiles = [
            profile
            for profile in store.list_profiles()
            if _can_auth(
                request,
                action="core:camera:read",
                camera_id=profile.camera_id,
            )
        ]
        event_types: dict[str, dict[str, Any]] = {}
        for profile in profiles:
            for policy in profile.event_policies:
                event_types.setdefault(
                    policy.event_type,
                    {"event_type": policy.event_type, "profile_ids": []},
                )["profile_ids"].append(profile.id)
        partial_errors: list[dict[str, str]] = []
        raw_cameras: list[dict[str, Any]] = []
        if controller.has_service("cameras.catalog.list"):
            try:
                camera_catalog = await controller.services.call("cameras.catalog.list")
                values = camera_catalog.get("cameras") if isinstance(camera_catalog, dict) else None
                raw_cameras = (
                    [dict(item) for item in values if isinstance(item, dict)]
                    if isinstance(values, list)
                    else []
                )
            except Exception:
                partial_errors.append(
                    {
                        "source": "cameras.catalog.list",
                        "code": "camera_catalog_unavailable",
                        "message": "The safe camera catalog is unavailable.",
                    }
                )
        else:
            partial_errors.append(
                {
                    "source": "cameras.catalog.list",
                    "code": "camera_catalog_service_missing",
                    "message": "The safe camera catalog service is not registered.",
                }
            )

        compositions: list[Any] = []
        pipelines: list[Any] = []
        if config_store is not None and callable(getattr(config_store, "get_config", None)):
            try:
                app_config = await config_store.get_config()
                compositions = list(getattr(app_config, "compositions", []) or [])
                pipelines = list(getattr(app_config, "pipelines", []) or [])
            except Exception:
                partial_errors.append(
                    {
                        "source": "config_store",
                        "code": "config_catalog_unavailable",
                        "message": "Compositions and pipeline bindings are unavailable.",
                    }
                )
        else:
            partial_errors.append(
                {
                    "source": "config_store",
                    "code": "config_store_unavailable",
                    "message": "Compositions and pipeline bindings are unavailable.",
                }
            )

        views_by_camera = _calibrated_views_by_camera(compositions)
        cameras = [
            _safe_camera_catalog_item(
                item, views=views_by_camera.get(str(item.get("id") or "").strip(), [])
            )
            for item in raw_cameras
            if str(item.get("id") or "").strip()
            and _can_auth(
                request,
                action="core:camera:read",
                camera_id=str(item.get("id") or "").strip(),
            )
        ]
        for camera in cameras:
            camera_id = str(camera.get("id") or "")
            camera["panorama_mappings"] = []
            for composition in compositions:
                for element in list(getattr(composition, "elements", []) or []):
                    props = getattr(element, "props", {})
                    if not isinstance(props, dict) or props.get("camera_id") != camera_id:
                        continue
                    pointer = props.get("panorama_mapping") or {}
                    source_id = pointer.get("source_id", "") if isinstance(pointer, dict) else ""
                    position = getattr(element, "position", None)
                    label = getattr(element, "name", "") or f"{camera['name']} ({getattr(position, 'x', '')}, {getattr(position, 'z', '')})"
                    mapping = {"composition_id": composition.id, "composition_name": getattr(composition, "name", ""),
                               "element_id": element.id, "element_name": label, "source_id": source_id,
                               "ready": False, "reason": "active_mapping_required",
                               "applies": props.get("panorama_mapping") is not None,
                               "attention_qualified": False}
                    if source_id and controller.has_service("cameras.panorama.get_active"):
                        try:
                            active = await controller.services.call("cameras.panorama.get_active", camera_id=camera_id,
                                source_id=source_id, composition_id=composition.id, element_id=element.id)
                            job = active.get("job")
                            mapping.update(ready=bool(job), reason=active.get("reason") or "")
                            if job:
                                mapping.update(job_id=job["id"], revision=job["revision"],
                                    attention_qualified=(active.get("applies") is True
                                        and (job.get("attention") or {}).get("qualified") is True))
                        except Exception:
                            mapping["reason"] = "panorama_unavailable"
                    camera["panorama_mappings"].append(mapping)
            camera["permissions"] = {
                "configure": _can_auth(
                    request,
                    action="core:camera:configure",
                    camera_id=camera_id,
                ),
                "control": _can_auth(
                    request,
                    action="core:camera:control",
                    camera_id=camera_id,
                ),
            }
        readable_profile_ids = {profile.id for profile in profiles}
        bindings = [
            binding.public_payload()
            for binding in attention_bindings(pipelines)
            if _binding_is_visible(
                request,
                store,
                binding.public_payload(),
                readable_profile_ids=readable_profile_ids,
            )
        ]
        for binding in bindings:
            event_type = str(binding.get("event_type") or "").strip()
            if event_type:
                event_types.setdefault(
                    event_type,
                    {"event_type": event_type, "profile_ids": []},
                )
        return {
            "generated_at": time.time(),
            "operator_id": OPERATOR_ID_REQUEST,
            "modes": ["disabled", "shadow", "live_preset", "live_panorama", "paused"],
            "states": [
                "IDLE",
                "CANDIDATE",
                "ACQUIRING",
                "FOCUSED",
                "GRACE",
                "RETURNING",
                "MANUAL_OVERRIDE",
                "FAULT",
            ],
            "event_types": sorted(event_types.values(), key=lambda item: item["event_type"]),
            "cameras": cameras,
            "bindings": bindings,
            "partial_errors": partial_errors,
            "permissions": {
                "configure": _can_auth(request, action="core:camera:configure"),
                "control": _can_auth(request, action="core:camera:control"),
            },
            "services": _available_services(controller, profiles),
        }

    @router.get("/profiles")
    async def list_profiles(request: Request) -> dict[str, Any]:
        _require_authenticated(request)
        return {
            "profiles": [
                item.model_dump(mode="json")
                for item in store.list_profiles()
                if _can_auth(
                    request,
                    action="core:camera:read",
                    camera_id=item.camera_id,
                )
            ]
        }

    @router.post("/profiles", status_code=201)
    async def create_profile(request: Request, body: AttentionProfile) -> dict[str, Any]:
        _require_auth(
            request,
            action="core:camera:configure",
            camera_id=body.camera_id,
        )
        if body.mode in {"live_preset", "live_panorama"}:
            _require_auth(
                request,
                action="core:camera:control",
                camera_id=body.camera_id,
            )
        if store.get_profile(body.id) is not None:
            raise HTTPException(status_code=409, detail=f"Profile already exists: {body.id}")
        conflict = store.get_profile_by_device(body.ptz_device_id)
        if conflict is not None:
            raise HTTPException(
                status_code=409,
                detail=f"ptz_device_id already belongs to profile '{conflict.id}'",
            )
        if store.is_recovery_required(body.ptz_device_id) and not (
            body.mode in {"live_preset", "live_panorama"}
            or (body.mode == "paused" and body.resume_mode in {"live_preset", "live_panorama"})
        ):
            raise HTTPException(
                status_code=409,
                detail="A live PTZ profile is required to return this camera home",
            )
        await _require_live_observer_binding_safe(config_store, body)
        await _require_live_profile_ready(controller, body)
        try:
            await controller.synchronize_profile(None, body)
        except RuntimeError as exc:
            raise HTTPException(status_code=409, detail=str(exc)) from exc
        try:
            store.create_profile(body)
        except ProfileAlreadyExistsError as exc:
            raise HTTPException(status_code=409, detail=f"Profile already exists: {exc}") from exc
        except DeviceProfileConflictError as exc:
            raise HTTPException(status_code=409, detail=str(exc)) from exc
        controller.events.publish(
            {
                "type": "profiles_changed",
                "profile_id": body.id,
                "camera_id": body.camera_id,
            }
        )
        return body.model_dump(mode="json")

    @router.post("/profiles/validate")
    async def validate_profile_body(request: Request, body: AttentionProfile) -> dict[str, Any]:
        _require_auth(
            request,
            action="core:camera:read",
            camera_id=body.camera_id,
        )
        return await _validate_profile(controller, body)

    @router.get("/profiles/{profile_id}")
    async def get_profile(request: Request, profile_id: str) -> dict[str, Any]:
        profile = _profile_or_404(store, profile_id)
        _require_auth(
            request,
            action="core:camera:read",
            camera_id=profile.camera_id,
        )
        return profile.model_dump(mode="json")

    @router.put("/profiles/{profile_id}")
    async def replace_profile(
        request: Request,
        profile_id: str,
        body: AttentionProfile,
    ) -> dict[str, Any]:
        if body.id != profile_id:
            raise HTTPException(status_code=400, detail="Profile id cannot be changed")
        previous = _profile_or_404(store, profile_id)
        _require_auth(
            request,
            action="core:camera:configure",
            camera_id=previous.camera_id,
        )
        if body.camera_id != previous.camera_id:
            _require_auth(
                request,
                action="core:camera:configure",
                camera_id=body.camera_id,
            )
        if body.mode in {"live_preset", "live_panorama"}:
            for camera_id in dict.fromkeys((previous.camera_id, body.camera_id)):
                _require_auth(
                    request,
                    action="core:camera:control",
                    camera_id=camera_id,
                )
        if store.is_recovery_required(previous.ptz_device_id):
            raise HTTPException(
                status_code=409,
                detail="Return the camera home before changing this profile",
            )
        if controller.is_profile_active(profile_id):
            raise HTTPException(status_code=409, detail="Pause the profile before changing it")
        conflict = store.get_profile_by_device(body.ptz_device_id)
        if conflict is not None and conflict.id != body.id:
            raise HTTPException(
                status_code=409,
                detail=f"ptz_device_id already belongs to profile '{conflict.id}'",
            )
        await _require_live_observer_binding_safe(config_store, body)
        await _require_live_profile_ready(controller, body)
        try:
            await controller.synchronize_profile(previous, body)
        except RuntimeError as exc:
            raise HTTPException(status_code=409, detail=str(exc)) from exc
        try:
            store.replace_profile(body)
        except DeviceProfileConflictError as exc:
            raise HTTPException(status_code=409, detail=str(exc)) from exc
        except ProfileNotFoundError as exc:
            raise HTTPException(status_code=404, detail="Profile not found") from exc
        controller.events.publish(
            {
                "type": "profiles_changed",
                "profile_id": body.id,
                "camera_id": body.camera_id,
            }
        )
        return body.model_dump(mode="json")

    @router.delete("/profiles/{profile_id}", status_code=204)
    async def delete_profile(request: Request, profile_id: str) -> None:
        profile = _profile_or_404(store, profile_id)
        _require_auth(
            request,
            action="core:camera:configure",
            camera_id=profile.camera_id,
        )
        if store.is_recovery_required(profile.ptz_device_id):
            raise HTTPException(
                status_code=409,
                detail="Return the camera home before deleting this profile",
            )
        if controller.is_profile_active(profile_id):
            raise HTTPException(status_code=409, detail="Pause the profile before deleting it")
        try:
            await controller.synchronize_profile(profile, None)
        except RuntimeError as exc:
            raise HTTPException(status_code=409, detail=str(exc)) from exc
        if not store.delete_profile(profile_id):
            raise HTTPException(status_code=404, detail="Profile not found")
        controller.events.publish(
            {
                "type": "profiles_changed",
                "profile_id": profile_id,
                "camera_id": profile.camera_id,
            }
        )

    @router.post("/profiles/{profile_id}/validate")
    async def validate_stored_profile(request: Request, profile_id: str) -> dict[str, Any]:
        profile = _profile_or_404(store, profile_id)
        _require_auth(
            request,
            action="core:camera:read",
            camera_id=profile.camera_id,
        )
        return await _validate_profile(controller, profile)

    @router.get("/status")
    async def status(
        request: Request,
        profile_id: str = "",
        ptz_device_id: str = "",
    ) -> dict[str, Any]:
        _require_authenticated(request)
        allowed_profiles = {
            profile.id: profile
            for profile in store.list_profiles()
            if _can_auth(
                request,
                action="core:camera:read",
                camera_id=profile.camera_id,
            )
        }
        access = _EventFocusAccess(request)
        return {
            "generated_at": time.time(),
            "devices": [
                await access.device(item, allowed_profiles[item.profile_id])
                for item in controller.status(profile_id=profile_id, ptz_device_id=ptz_device_id)
                if item.profile_id in allowed_profiles
            ],
            "services": _available_services(controller, list(allowed_profiles.values())),
        }

    @router.get("/decisions")
    async def decisions(
        request: Request,
        before: int | None = None,
        limit: int = Query(default=100, ge=1, le=250),
        profile_id: str = "",
        ptz_device_id: str = "",
    ) -> dict[str, Any]:
        _require_authenticated(request)
        allowed_device_ids = [
            device_id
            for device_id in store.list_decision_device_ids()
            if _can_auth(
                request,
                action="core:camera:read",
                camera_id=device_id,
            )
        ]
        records, next_cursor = store.list_decisions(
            before=before,
            limit=limit,
            profile_id=profile_id,
            ptz_device_id=ptz_device_id,
            ptz_device_ids=allowed_device_ids,
        )
        access = _EventFocusAccess(request)
        visible = []
        for item in records:
            decision = await access.decision(item.public_payload())
            if decision is not None:
                visible.append(decision)
        return {
            "decisions": visible,
            "next_cursor": next_cursor,
        }

    async def suspension_state(request: Request, camera_id: str) -> dict[str, Any]:
        state = await controller.services.call("cameras.control.automation_suspension", camera_id=camera_id)
        snapshot = await controller.services.call("cameras.control.snapshot", ptz_device_id=state["ptz_device_id"],
                                                 refresh_physical=False, include_readiness=False)
        profiles = [p for p in store.list_profiles() if p.ptz_device_id == snapshot["ptz_device_id"]]
        statuses = controller.status(ptz_device_id=snapshot["ptz_device_id"])
        fault = next((item.fault for item in statuses if item.fault and item.state == "FAULT"), "")
        return {**state, "blocked_reason": state.get("blocked_reason") or fault,
                "configured": any(effective_mode(p) in {"live_preset", "live_panorama"} for p in profiles),
                "maintenance_paused": any(p.mode == "paused" for p in profiles),
                "manual_moving": bool(state.get("manual_in_progress") or (snapshot.get("active_lease") and snapshot["active_lease"].get("owner_kind") == "manual")),
                "can_control": _can_auth(request, action="core:camera:control", camera_id=camera_id),
                "server_time": time.time()}

    @router.get("/cameras/{camera_id}/suspension")
    async def get_suspension(request: Request, camera_id: str):
        _require_auth(request, action="core:camera:read", camera_id=camera_id)
        return await suspension_state(request, camera_id)

    @router.post("/cameras/{camera_id}/suspension")
    async def change_suspension(request: Request, camera_id: str, body: SuspensionCommand):
        _require_auth(request, action="core:camera:control", camera_id=camera_id)
        try:
            await controller.services.call("cameras.control.automation_suspension", camera_id=camera_id,
                                           action=body.action, revision=body.revision)
        except RuntimeError as exc:
            raise HTTPException(status_code=409, detail=str(exc)) from exc
        return await suspension_state(request, camera_id)

    @router.post("/pause")
    async def pause(request: Request, body: ProfileCommand) -> dict[str, Any]:
        selected_profile = _profile_or_404(store, body.profile_id)
        _require_auth(
            request,
            action="core:camera:control",
            camera_id=selected_profile.camera_id,
        )
        try:
            profile = await controller.pause(body.profile_id)
        except ProfileNotFoundError as exc:
            raise HTTPException(status_code=404, detail="Profile not found") from exc
        except RuntimeError as exc:
            raise HTTPException(status_code=409, detail=str(exc)) from exc
        return {"ok": True, "profile": profile.model_dump(mode="json")}

    @router.post("/resume")
    async def resume(request: Request, body: ProfileCommand) -> dict[str, Any]:
        selected_profile = _profile_or_404(store, body.profile_id)
        _require_auth(
            request,
            action="core:camera:control",
            camera_id=selected_profile.camera_id,
        )
        if selected_profile.mode == "paused" and selected_profile.resume_mode in {"live_preset", "live_panorama"}:
            await _require_live_observer_binding_safe(config_store, selected_profile)
            await _require_live_profile_ready(
                controller,
                selected_profile,
                allow_paused_resume=True,
            )
        try:
            profile = await controller.resume(body.profile_id)
        except ProfileNotFoundError as exc:
            raise HTTPException(status_code=404, detail="Profile not found") from exc
        except RuntimeError as exc:
            raise HTTPException(status_code=409, detail=str(exc)) from exc
        return {"ok": True, "profile": profile.model_dump(mode="json")}

    @router.post("/return-home")
    async def return_home(request: Request, body: ProfileCommand) -> dict[str, Any]:
        selected_profile = _profile_or_404(store, body.profile_id)
        _require_auth(
            request,
            action="core:camera:control",
            camera_id=selected_profile.camera_id,
        )
        try:
            started = await controller.return_home(body.profile_id, allow_expired_recovery=True)
        except ProfileNotFoundError as exc:
            raise HTTPException(status_code=404, detail="Profile not found") from exc
        if not started:
            raise HTTPException(status_code=409, detail="Return home could not be started")
        return {"ok": True, "profile_id": body.profile_id}

    @router.get("/stream")
    async def stream(request: Request) -> StreamingResponse:
        _require_authenticated(request)

        async def generate():  # noqa: ANN202
            queue = controller.events.subscribe()
            try:
                yield "retry: 3000\n\n"
                yield "event: ready\ndata: {}\n\n"
                while not await request.is_disconnected():
                    try:
                        event = await asyncio.wait_for(queue.get(), timeout=15.0)
                    except TimeoutError:
                        yield ": ping\n\n"
                        continue
                    if not _event_is_visible(request, store, event):
                        continue
                    if event.get("type") == "decision":
                        decision = await _EventFocusAccess(request).decision(event["decision"])
                        if decision is None:
                            continue
                        event = {**event, "decision": decision}
                    yield f"data: {json.dumps(event, ensure_ascii=False, default=str)}\n\n"
            finally:
                controller.events.unsubscribe(queue)

        return StreamingResponse(
            generate(),
            media_type="text/event-stream",
            headers={"Cache-Control": "no-cache", "X-Accel-Buffering": "no"},
        )

    return router


async def _validate_profile(
    controller: PtzAttentionController,
    profile: AttentionProfile,
) -> dict[str, Any]:
    if profile.panorama_element_id or profile.optical_point:
        return await _validate_panorama_profile(controller, profile)
    issues: list[dict[str, Any]] = []
    resolved_views: dict[str, dict[str, Any]] = {}
    live = profile.mode in {"live_preset", "live_panorama"} or (
        profile.mode == "paused" and profile.resume_mode in {"live_preset", "live_panorama"}
    )

    def issue(code: str, message: str, *, blocking: bool) -> None:
        issues.append(
            {
                "severity": "error" if blocking else "warning",
                "code": code,
                "message": message,
                "blocking": blocking,
            }
        )

    for service_id, available in controller.service_status().items():
        if not available:
            issue(
                "service_unavailable",
                f"Service is unavailable: {service_id}",
                blocking=live,
            )

    resolver_available = controller.has_service("cameras.views.resolve_target")
    if resolver_available:
        for view_id in profile.eligible_view_ids:
            try:
                raw = await controller.services.call(
                    "cameras.views.resolve_target",
                    camera_id=profile.camera_id,
                    source_id=profile.source_id,
                    ptz_device_id=profile.ptz_device_id,
                    composition_id=profile.composition_id,
                    target={"bbox01": [0.0, 0.0, 1.0, 1.0]},
                    preferred_view_id=view_id,
                    eligible_view_ids=profile.eligible_view_ids,
                )
                resolved_id = str(raw.get("view_id") or "") if isinstance(raw, dict) else ""
                preset_token = str(raw.get("preset_token") or "") if isinstance(raw, dict) else ""
                if resolved_id != view_id or not preset_token:
                    raise ValueError("resolver did not return the requested view and preset")
                resolved_views[view_id] = dict(raw)
            except Exception:
                _LOGGER.debug(
                    "PTZ Attention view validation failed for profile=%s view=%s",
                    profile.id,
                    view_id,
                    exc_info=True,
                )
                issue(
                    "view_unresolved",
                    f"View '{view_id}' cannot be resolved.",
                    blocking=live,
                )

    automation_ready: bool | None = None
    automation_ready_reason = ""
    if controller.has_service("cameras.control.snapshot"):
        try:
            snapshot = await controller.services.call(
                "cameras.control.snapshot",
                camera_id=profile.camera_id,
                source_id=profile.source_id,
                ptz_device_id=profile.ptz_device_id,
            )
            if not isinstance(snapshot, dict):
                raise ValueError("invalid snapshot response")
            automation_ready = snapshot.get("automation_ready") is True
            automation_ready_reason = (
                "" if automation_ready else "automation_exclusive_control_not_confirmed"
            )
            if live and not automation_ready:
                issue(
                    "automation_exclusive_control_not_confirmed",
                    "Camera automation exclusive control has not been confirmed.",
                    blocking=True,
                )
        except Exception:
            _LOGGER.debug(
                "PTZ Attention readiness snapshot failed for profile=%s",
                profile.id,
                exc_info=True,
            )
            issue("snapshot_failed", "Camera snapshot is unavailable.", blocking=live)

    known_preset_tokens: set[str] = set()
    preset_catalog_loaded = False
    if controller.has_service("cameras.ptz.list_presets"):
        try:
            presets = await controller.services.call(
                "cameras.ptz.list_presets",
                camera_id=profile.camera_id,
                camera_source_id=profile.source_id or None,
            )
            preset_catalog_loaded = True
            known_preset_tokens = {
                str(item.get("token") or item.get("preset_token") or "").strip()
                for item in _normalize_presets(presets)
            }
            known_preset_tokens.discard("")
        except Exception:
            _LOGGER.debug(
                "PTZ Attention preset validation failed for profile=%s",
                profile.id,
                exc_info=True,
            )
            issue("preset_catalog_failed", "Preset catalog is unavailable.", blocking=live)
    else:
        issue(
            "preset_catalog_unavailable",
            "Preset catalog service is unavailable.",
            blocking=live,
        )
    if preset_catalog_loaded and not known_preset_tokens:
        issue(
            "preset_catalog_empty",
            "No PTZ presets are available for this camera source.",
            blocking=live,
        )
    if known_preset_tokens:
        for view_id, resolved in resolved_views.items():
            token = str(resolved.get("preset_token") or "")
            if token not in known_preset_tokens:
                issue(
                    "preset_not_found",
                    f"View '{view_id}' resolves to an unavailable preset.",
                    blocking=live,
                )

    public_resolved_views = {
        view_id: {
            "view_id": str(raw.get("view_id") or ""),
            "confidence": float(raw.get("confidence") or 0.0),
            "reason": "resolved",
        }
        for view_id, raw in resolved_views.items()
    }
    return {
        "ok": not any(bool(item["blocking"]) for item in issues),
        "profile_id": profile.id,
        "mode": profile.mode,
        "issues": issues,
        "resolved_views": public_resolved_views,
        "automation_ready": automation_ready,
        "automation_ready_reason": automation_ready_reason,
        "services": controller.service_status(),
    }


async def _validate_panorama_profile(controller: PtzAttentionController, profile: AttentionProfile) -> dict:
    live = effective_mode(profile) == "live_panorama"
    issues = []
    targets = {}
    progress = None
    reference = None
    services = controller.service_status(profile)
    def issue(code: str, message: str, blocking: bool = True) -> None:
        issues.append({"code": code, "message": message, "blocking": blocking,
                       "severity": "error" if blocking else "warning"})
    for service, available in services.items():
        if not available:
            issue("service_unavailable", f"Service is unavailable: {service}", live)
    if profile.optical_point:
        binding = optical_point.context(profile)
        try:
            check = await controller.services.call(optical_point.CHECK, **binding, **optical_point.direct_options(profile))
        except Exception:
            check = None
        if not optical_point.ready(check, binding):
            issue("optical_point_not_ready", "The optical binding is unavailable or stale.", live)
        elif (type(check.get("commands_per_leg")) is not int
              or check["commands_per_leg"] != optical_point.OPTICAL_COMMANDS_PER_LEG):
            issue("optical_command_budget_mismatch", "The camera does not support this return budget.", live)
        elif profile.event_focus and check.get("event_focus_profile_id") != profile.id:
            issue("event_focus_binding_required", "Bind this optical point to the active event pipeline for this profile.", live)
        else:
            progress = optical_point.qualification_progress(check)
            if check.get("attention_qualified") is not True:
                issue("attention_physical_qualification_required", "Confirm the optical point and return first.", live)
            else:
                targets["optical_point"] = binding
    points = [("home", profile.home_target)] if profile.panorama_element_id else []
    points.extend((str(index), point) for index, point in enumerate(profile.attention_region))
    for label, point in points:
        try:
            raw = await controller.services.call("cameras.panorama.resolve_target", camera_id=profile.camera_id,
                source_id=profile.source_id, composition_id=profile.composition_id,
                element_id=profile.panorama_element_id, target={"world_anchor": point.model_dump(exclude_none=True)})
            if not isinstance(raw, dict) or raw.get("status") != "ready":
                raise ValueError("mapping unavailable")
            if any(raw.get(key) != value for key, value in {"camera_id": profile.camera_id,
                "source_id": profile.source_id, "composition_id": profile.composition_id,
                "element_id": profile.panorama_element_id}.items()):
                raise ValueError("mapping context mismatch")
            resolved = PanoramaDestination.model_validate({**{key: raw[key] for key in
                ("camera_id", "source_id", "composition_id", "element_id", "job_id", "revision")},
                "ray": raw["target"]["ray"]})
            binding = resolved.model_dump(exclude={"ray"})
            if reference is not None and binding != reference:
                raise ValueError("mapping changed during validation")
            reference = binding
            if label == "home":
                targets[label] = {key: raw[key] for key in ("job_id", "revision", "target", "source_id", "element_id")}
            if raw.get("attention_qualified") is not True and not any(item["code"] == "attention_physical_qualification_required" for item in issues):
                issue("attention_physical_qualification_required", "Physical qualification of attention arrival and return is required.", live)
        except Exception:
            issue("panorama_target_unresolved", f"Panorama target '{label}' is not supported by the current mapping.")
    if profile.uses_attention_routes and reference:
        checked = set()
        for policy in profile.event_policies:
            route = policy.route
            if not policy.enabled or route is None:
                continue
            key = (route.job_id, route.route_id, route.route_revision)
            if key in checked:
                continue
            checked.add(key)
            context = {k: reference[k] for k in (
                "camera_id", "source_id", "composition_id", "element_id", "job_id", "revision")}
            valid = False
            if route.job_id == context["job_id"]:
                context.update(route.model_dump())
                try:
                    ready = await controller.services.call("cameras.panorama.check_attention_route", **context)
                    valid = (isinstance(ready, dict) and ready.get("status") == "ready"
                             and ready.get("attention_qualified") is True
                             and all(ready.get(k) == value for k, value in context.items()))
                except Exception:
                    _LOGGER.debug("Route validation unavailable for profile %s", profile.id)
            if not valid:
                issue("route_not_ready", "The approved route is unavailable or its mapping has changed.", live)
    automation_ready = None
    if controller.has_service("cameras.control.snapshot"):
        try:
            snapshot = await controller.services.call("cameras.control.snapshot", camera_id=profile.camera_id,
                source_id=profile.source_id, ptz_device_id=profile.ptz_device_id, refresh_physical=False)
            automation_ready = isinstance(snapshot, dict) and snapshot.get("automation_ready") is True
        except Exception:
            automation_ready = False
    if live and not automation_ready:
        issue("automation_exclusive_control_not_confirmed", "Camera automation exclusive control has not been confirmed.")
    return {"ok": not any(item["blocking"] for item in issues), "profile_id": profile.id, "mode": profile.mode,
        "issues": issues, "resolved_views": {}, "resolved_targets": targets,
        **({"qualification_progress": progress} if progress is not None else {}),
        "automation_ready": automation_ready, "automation_ready_reason": "" if automation_ready else "automation_exclusive_control_not_confirmed",
        "services": services}


async def _require_live_profile_ready(
    controller: PtzAttentionController,
    profile: AttentionProfile,
    *,
    allow_paused_resume: bool = False,
) -> None:
    if profile.mode not in {"live_preset", "live_panorama"} and not (
        allow_paused_resume and profile.mode == "paused" and profile.resume_mode in {"live_preset", "live_panorama"}
    ):
        return
    result = await _validate_profile(controller, profile)
    if result.get("ok") is True:
        return
    raise HTTPException(
        status_code=409,
        detail={
            "code": "live_profile_not_ready",
            "issues": result.get("issues", []),
            "automation_ready": result.get("automation_ready"),
        },
    )


async def _require_live_observer_binding_safe(
    config_store: Any | None,
    profile: AttentionProfile,
) -> None:
    if profile.mode not in {"live_preset", "live_panorama"} and not (
        profile.mode == "paused" and profile.resume_mode in {"live_preset", "live_panorama"}
    ):
        return
    get_config = getattr(config_store, "get_config", None)
    if not callable(get_config):
        raise HTTPException(
            status_code=409,
            detail={"code": "observer_binding_check_unavailable"},
        )
    try:
        app_config = await get_config()
    except Exception as exc:
        _LOGGER.debug(
            "PTZ Attention observer binding validation failed for profile=%s",
            profile.id,
            exc_info=True,
        )
        raise HTTPException(
            status_code=409,
            detail={"code": "observer_binding_check_unavailable"},
        ) from exc
    issue = live_observer_binding_issue(
        profile,
        attention_bindings(list(getattr(app_config, "pipelines", []) or [])),
    )
    if issue is None:
        return
    raise HTTPException(status_code=409, detail={"code": issue})


def _normalize_presets(raw: Any) -> list[dict[str, Any]]:
    values = raw.get("presets") if isinstance(raw, dict) else raw
    if not isinstance(values, list):
        return []
    result: list[dict[str, Any]] = []
    for item in values:
        if isinstance(item, dict):
            result.append(dict(item))
    return result


def _safe_camera_catalog_item(
    raw: dict[str, Any],
    *,
    views: list[dict[str, Any]],
) -> dict[str, Any]:
    sources_raw = raw.get("sources")
    sources = []
    if isinstance(sources_raw, list):
        for source in sources_raw:
            if not isinstance(source, dict):
                continue
            source_id = str(source.get("id") or "").strip()
            if not source_id:
                continue
            sources.append(
                {
                    "id": source_id,
                    "name": str(source.get("name") or "").strip(),
                    "role": str(source.get("role") or "").strip(),
                    "kind": str(source.get("kind") or "video").strip() or "video",
                    "enabled": bool(source.get("enabled", True)),
                    "is_default": bool(source.get("is_default", False)),
                    "view_id": str(source.get("view_id") or "").strip(),
                    "has_ptz": bool(source.get("has_ptz", False)),
                }
            )
    control = raw.get("control")
    control = control if isinstance(control, dict) else {}
    camera_id = str(raw.get("id") or "").strip()
    control_type = str(control.get("type") or "none").strip().lower()
    reported_device_id = str(control.get("ptz_device_id") or "").strip()
    actuator_id = camera_id if control_type != "none" and reported_device_id == camera_id else ""
    ready_raw = control.get(
        "automation_exclusive_control_confirmed",
        raw.get("automation_exclusive_control_confirmed"),
    )
    automation_confirmed = ready_raw if isinstance(ready_raw, bool) else None
    control_source_id = str(raw.get("control_source_id") or "").strip()
    eligible_control_source_ids = {
        str(item["id"])
        for item in sources
        if item["enabled"] and item["kind"] == "video" and item["has_ptz"]
    }
    if control_source_id not in eligible_control_source_ids:
        control_source_id = ""
    if not control_source_id:
        default_source = next(
            (
                item
                for item in sources
                if item["enabled"]
                and item["kind"] == "video"
                and item["has_ptz"]
                and item["is_default"]
            ),
            None,
        ) or next(
            (
                item
                for item in sources
                if item["enabled"] and item["kind"] == "video" and item["has_ptz"]
            ),
            None,
        )
        control_source_id = str(default_source.get("id") or "") if default_source else ""
    if not actuator_id:
        control_source_id = ""
    return {
        "id": camera_id,
        "name": str(raw.get("name") or "").strip(),
        "enabled": bool(raw.get("enabled", True)),
        "actuator_id": actuator_id,
        "control_source_id": control_source_id,
        "automation_exclusive_control_confirmed": automation_confirmed,
        "automation_ready_reason": str(
            control.get("automation_ready_reason")
            or raw.get("automation_ready_reason")
            or (
                "exclusive_control_confirmed"
                if automation_confirmed
                else "exclusive_control_not_confirmed"
            )
        ).strip(),
        "sources": sources,
        "views": views,
    }


def _calibrated_views_by_camera(compositions: list[Any]) -> dict[str, list[dict[str, Any]]]:
    result: dict[str, list[dict[str, Any]]] = {}
    for composition in compositions:
        composition_id = str(getattr(composition, "id", "") or "").strip()
        composition_name = str(getattr(composition, "name", "") or "").strip()
        for element in list(getattr(composition, "elements", []) or []):
            props = getattr(element, "props", None)
            if not isinstance(props, dict):
                continue
            camera_id = str(props.get("camera_id") or "").strip()
            if "panorama_mapping" in props:
                continue
            raw_views = props.get("calibrated_views")
            if not camera_id or not isinstance(raw_views, list):
                continue
            for raw_view in raw_views:
                if not isinstance(raw_view, dict):
                    continue
                view_id = str(raw_view.get("id") or "").strip()
                if not view_id:
                    continue
                pose = raw_view.get("pose_reference")
                pose = pose if isinstance(pose, dict) else {}
                scope = raw_view.get("stream_scope")
                scope = scope if isinstance(scope, dict) else {}
                quality = raw_view.get("projection_quality")
                quality = quality if isinstance(quality, dict) else {}
                has_preset = bool(str(pose.get("preset_token") or "").strip())
                requires_pose_evidence = bool(raw_view.get("requires_pose_evidence"))
                has_numeric_pose = any(
                    isinstance(pose.get(axis), (int, float))
                    and not isinstance(pose.get(axis), bool)
                    and math.isfinite(float(pose[axis]))
                    for axis in ("pan", "tilt", "zoom")
                )
                result.setdefault(camera_id, []).append(
                    {
                        "id": view_id,
                        "label": str(raw_view.get("label") or view_id).strip() or view_id,
                        "composition_id": composition_id,
                        "composition_name": composition_name,
                        "camera_element_id": str(getattr(element, "id", "") or "").strip(),
                        "pose_bound": has_preset
                        and (not requires_pose_evidence or has_numeric_pose),
                        "quality": str(quality.get("status") or "incomplete").strip()
                        or "incomplete",
                        "compatible_source_ids": _safe_text_list(
                            scope.get("compatible_source_ids")
                        ),
                        "compatible_roles": _safe_text_list(scope.get("compatible_roles")),
                        "physical_view_id": str(scope.get("physical_view_id") or "").strip(),
                        "preset_name": str(pose.get("preset_name") or "").strip(),
                    }
                )
    for views in result.values():
        views.sort(key=lambda item: (item["composition_name"], item["label"], item["id"]))
    return result


def _safe_text_list(raw: Any) -> list[str]:
    if not isinstance(raw, (list, tuple, set)):
        return []
    return list(dict.fromkeys(str(item or "").strip() for item in raw if str(item or "").strip()))


def _profile_or_404(store: AttentionStore, profile_id: str) -> AttentionProfile:
    profile = store.get_profile(profile_id)
    if profile is None:
        raise HTTPException(status_code=404, detail="Profile not found")
    return profile


def _require_authenticated(request: Request) -> None:
    auth = getattr(request.app.state, "auth", None)
    if not isinstance(auth, AuthRuntime):
        return
    context = getattr(request.state, "auth_context", None)
    if not isinstance(context, AuthContext):
        raise HTTPException(status_code=401, detail="Authentication required")
    auth.require_authenticated(context)


def _event_is_visible(
    request: Request,
    store: AttentionStore,
    event: Any,
) -> bool:
    if not isinstance(event, dict):
        return False
    event_type = str(event.get("type") or "")
    camera_id = str(event.get("camera_id") or "").strip()
    if event_type == "decision":
        decision = event.get("decision")
        camera_id = (
            str(decision.get("ptz_device_id") or "").strip() if isinstance(decision, dict) else ""
        )
    if not camera_id:
        return False
    return _can_auth(
        request,
        action="core:camera:read",
        camera_id=camera_id,
    )


def _binding_is_visible(
    request: Request,
    store: AttentionStore,
    binding: dict[str, Any],
    *,
    readable_profile_ids: set[str],
) -> bool:
    profile_id = str(binding.get("profile_id") or "").strip()
    observer_camera_id = str(binding.get("observer_camera_id") or "").strip()
    if observer_camera_id and not _can_auth(
        request,
        action="core:camera:read",
        camera_id=observer_camera_id,
    ):
        return False
    if profile_id in readable_profile_ids:
        return True
    return bool(observer_camera_id and store.get_profile(profile_id) is None)


def _can_auth(request: Request, *, action: str, camera_id: str = "") -> bool:
    auth = getattr(request.app.state, "auth", None)
    if not isinstance(auth, AuthRuntime):
        return True
    context = getattr(request.state, "auth_context", None)
    if not isinstance(context, AuthContext):
        return False
    try:
        _authorize_camera(
            auth,
            context,
            action=action,
            camera_id=camera_id,
        )
    except Exception:
        return False
    return True


def _require_auth(request: Request, *, action: str, camera_id: str = "") -> None:
    auth = getattr(request.app.state, "auth", None)
    if not isinstance(auth, AuthRuntime):
        return
    context = getattr(request.state, "auth_context", None)
    if not isinstance(context, AuthContext):
        raise HTTPException(status_code=401, detail="Authentication required")
    _authorize_camera(
        auth,
        context=context,
        action=action,
        camera_id=camera_id,
    )


def _authorize_camera(
    auth: AuthRuntime,
    context: AuthContext,
    *,
    action: str,
    camera_id: str,
) -> AuthPrincipal:
    if camera_id:
        return auth.authorize(
            context=context,
            action=action,
            resource_type="core:camera",
            resource_selector=camera_id,
        )
    return auth.authorize(context=context, action=action)
