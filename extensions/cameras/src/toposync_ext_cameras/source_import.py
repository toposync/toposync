"""Review and atomically import selected channels from a camera provider."""
from __future__ import annotations

import logging
from copy import deepcopy
from dataclasses import dataclass, field
from functools import partial
from typing import Any, Callable
from urllib.parse import urlsplit

from fastapi import HTTPException, Request
from pydantic import BaseModel, ConfigDict, Field, ValidationError, model_validator

from toposync.extensions import BaseExtension, authorize_request
from toposync.runtime.composition_packages import digest, json_bytes, revision
from toposync.runtime.config_store import AppConfig, AppSettings, ConfigStore, Pipeline
from toposync.runtime.services import ServiceRegistry

from .object_recipes import validate_disjoint_classes
from .observation_categories import ObservationCategories
from .settings import (
    CameraDeviceSettings,
    CameraSourceIngestSettings,
    CameraSourceOrigin,
    CameraSourceSettings,
    CamerasExtensionSettings,
)

_CAMERA_EXTENSION = "com.toposync.cameras"
_VISION_EXTENSION = "com.toposync.vision"


class _Capability(BaseModel):
    model_config = ConfigDict(strict=True)

    enabled: bool


class _Detection(_Capability):
    width: int | None = None
    height: int | None = None


class _Channel(_Capability):
    """Only import-relevant capabilities belong in the review token, never live session status."""

    id: str
    events_available: bool
    motion: _Capability
    record: _Capability
    detect: _Detection
    classes: list[str]


class _ChannelChoice(BaseModel):
    model_config = ConfigDict(extra="forbid", str_strip_whitespace=True)

    channel_id: str = Field(min_length=1, max_length=256)
    camera_id: str | None = Field(default=None, max_length=256)
    source_id: str | None = Field(default=None, max_length=256)
    name: str = Field(default="", max_length=160)
    video_url: str = Field(default="", max_length=2048)
    external_classes: ObservationCategories = Field(default_factory=list, max_length=256)
    local_classes: ObservationCategories = Field(default_factory=list, max_length=256)
    model_id: str = Field(default="", max_length=256)
    composition_id: str = Field(default="", max_length=256)
    recording: bool = Field(default=False, strict=True)

    @model_validator(mode="after")
    def _check_destination(self) -> _ChannelChoice:
        if bool(self.camera_id) != bool(self.source_id) or (self.camera_id and self.video_url):
            raise ValueError("Choose a source or create one")
        return self


class _Selection(BaseModel):
    model_config = ConfigDict(extra="forbid")

    revision: str | None = Field(default=None, pattern=r"^[0-9a-f]{64}$")
    items: list[_ChannelChoice] = Field(min_length=1, max_length=256)


@dataclass
class _ChannelImport:
    choice: _ChannelChoice
    camera_id: str
    source_id: str
    reference: str
    branches: list[str]
    create: bool
    recipes: dict[str, dict[str, Any]] = field(default_factory=dict)
    pipelines: list[str] = field(default_factory=list)
    error: str | None = None

    def binding(self) -> dict[str, Any]:
        return {
            "channel_id": self.choice.channel_id,
            "camera_id": self.camera_id,
            "source_id": self.source_id,
            "import_reference": self.reference,
            "imported_branches": [*self.branches, *self.recipes],
        }

    def result(self) -> dict[str, Any]:
        return {
            "channel_id": self.choice.channel_id,
            "camera_id": self.camera_id,
            "source_id": self.source_id,
            "action": "conflict" if self.error else "create" if self.create else "reuse",
            "pipelines": self.pipelines,
            "error": self.error,
        }


def _authorize_camera(request: Request, camera_id: str) -> None:
    for action in ("core:camera:read", "core:camera:configure"):
        authorize_request(request, action=action, resource_type="core:camera", resource_selector=camera_id)


def _authorize_import(request: Request, provider_id: str, selection: _Selection, *, apply: bool) -> None:
    for owner in (provider_id, _CAMERA_EXTENSION):
        authorize_request(request, action="core:extension:use", resource_type="core:extension",
                          resource_selector=owner)
        authorize_request(request, action="core:extension:settings:write", resource_type="core:extension",
                          resource_selector=owner)
    if any(item.external_classes or item.local_classes for item in selection.items):
        authorize_request(request, action="core:extension:use", resource_type="core:extension",
                          resource_selector=_VISION_EXTENSION)
        authorize_request(request, action="core:pipelines:read")
        authorize_request(request, action="core:pipelines:compile")
        if apply:
            authorize_request(request, action="core:pipelines:write")
    if any(item.composition_id for item in selection.items):
        authorize_request(request, action="core:compositions:read")
    for choice in selection.items:
        if choice.camera_id:
            _authorize_camera(request, choice.camera_id)


def _valid_video_url(value: str) -> bool:
    if not value.isprintable() or any(char.isspace() for char in value) or "\\" in value:
        return False
    try:
        url = urlsplit(value)
        return bool(
            url.scheme in {"rtsp", "rtsps"} and url.hostname and url.port != 0
            and url.username is None and url.password is None and not url.query and not url.fragment
        )
    except ValueError:
        return False


def _new_camera(row: _ChannelImport) -> CameraDeviceSettings:
    video = bool(row.choice.video_url)
    source = CameraSourceSettings(
        id=row.source_id, name="Principal" if video else "Dados", is_default=video,
        kind="video" if video else "data", view_id="main",
        origin=CameraSourceOrigin(type="rtsp" if video else "data", rtsp_url=row.choice.video_url),
        ingest=CameraSourceIngestSettings(mode="direct"),
    )
    return CameraDeviceSettings(id=row.camera_id, name=row.choice.name or row.choice.channel_id,
                                sources=[source])


def _destination(
    request: Request, provider_id: str, connection_id: str, choice: _ChannelChoice,
    bindings: list[dict[str, Any]],
) -> _ChannelImport:
    saved = [binding for binding in bindings if binding["channel_id"] == choice.channel_id]
    if choice.camera_id:
        saved = [binding for binding in saved
                 if (binding["camera_id"], binding["source_id"]) == (choice.camera_id, choice.source_id)]
    if len(saved) > 1:
        for binding in saved:
            _authorize_camera(request, binding["camera_id"])
        raise HTTPException(409, "binding_conflict")
    binding = saved[0] if saved else {}
    channel_key = [provider_id, connection_id, choice.channel_id]
    camera_id = choice.camera_id or binding.get("camera_id") or f"camera_{digest(json_bytes(channel_key))[:16]}"
    source_id = choice.source_id or binding.get("source_id") or ("main" if choice.video_url else "data")
    if not choice.camera_id:
        _authorize_camera(request, camera_id)
    return _ChannelImport(
        choice=choice, camera_id=camera_id, source_id=source_id,
        reference=binding.get("import_reference") or digest(json_bytes([*channel_key, camera_id, source_id]))[:32],
        branches=list(binding.get("imported_branches", [])), create=not binding and not choice.camera_id,
    )


def _validate_channel(
    row: _ChannelImport, channel: _Channel | None, camera: CameraDeviceSettings | None,
) -> str | None:
    item = row.choice
    if not channel or not channel.enabled:
        return "channel_unavailable"
    if item.video_url and not _valid_video_url(item.video_url):
        return "invalid_video_url"
    if row.create:
        if camera is not None:
            return "binding_conflict"
        video = bool(item.video_url)
    else:
        if not camera or not camera.enabled:
            return "camera_unavailable"
        source = next((source for source in camera.sources if source.id == row.source_id), None)
        if not source or not source.enabled or source.kind not in {"video", "data"}:
            return "camera_unavailable"
        if item.video_url and source.origin.rtsp_url != item.video_url:
            return "binding_conflict"
        video = source.kind == "video"
    detection = channel.detect
    if item.external_classes and not (
        channel.events_available and detection.enabled
        and (detection.width or 0) > 0 and (detection.height or 0) > 0
        and set(item.external_classes).issubset(channel.classes)
    ):
        return "external_unavailable"
    if item.recording and (not item.external_classes or not channel.record.enabled):
        return "recording_unavailable"
    if item.local_classes and not video:
        return "video_required"
    if item.local_classes and not (channel.motion.enabled and channel.events_available):
        return "motion_required"
    return None


def _graph_digest(pipeline: Pipeline) -> str:
    graph = dict(pipeline.graph)
    graph["meta"] = {key: value for key, value in graph.get("meta", {}).items() if key != "source_import"}
    return digest(json_bytes([graph, pipeline.processing_server_id]))


def _plan_recipes(row: _ChannelImport, provider_id: str, pipelines: list[Pipeline]) -> str | None:
    item = row.choice
    selected = {"external": item.external_classes, "local": item.local_classes}
    categories = dict(selected)
    for branch, labels in selected.items():
        existing = []
        for pipeline in pipelines:
            meta = pipeline.graph.get("meta")
            marker = meta.get("source_import") if isinstance(meta, dict) else None
            if (isinstance(marker, dict) and marker.get("reference") == row.reference
                    and marker.get("branch") == branch):
                existing.append((pipeline, marker))
        if len(existing) > 1 or (existing and branch not in row.branches):
            return "binding_conflict"
        if not labels:
            if existing and any(selected.values()):
                pipeline, marker = existing[0]
                classes = marker.get("classes")
                if (not isinstance(classes, list) or not all(isinstance(value, str) for value in classes)
                        or marker.get("graph") != _graph_digest(pipeline)):
                    return "pipeline_changed"
                categories[branch] = classes
            continue
        external = branch == "external"
        recipe = {
            "preset": "external_objects" if external else "event_detection",
            "source_id": row.source_id, "provider_id": provider_id, "classes": labels,
            "composition_id": item.composition_id, "recording_reference": external and item.recording,
        }
        if not external and item.model_id:
            recipe["model_id"] = item.model_id
        if branch not in row.branches:
            row.recipes[branch] = recipe
        elif not existing:
            return "pipeline_removed"
        else:
            pipeline, marker = existing[0]
            if marker.get("recipe") != digest(json_bytes(recipe)) or marker.get("graph") != _graph_digest(pipeline):
                return "pipeline_changed"
            row.pipelines.append(pipeline.name)
    try:
        validate_disjoint_classes(categories["external"], categories["local"])
    except ValueError:
        return "classes_overlap"
    return None


async def _prepare_drafts(
    services: ServiceRegistry, request: Request, store: ConfigStore, rows: list[_ChannelImport],
    candidate: AppConfig,
) -> list[Pipeline]:
    drafts = []
    for row in rows:
        for branch, recipe in row.recipes.items():
            try:
                pipeline = await services.call(
                    "cameras.pipelines.prepare", request=request, camera_id=row.camera_id,
                    recipe=recipe, candidate=candidate,
                )
                store.validate_pipeline_draft(pipeline, candidate)
            except HTTPException as error:
                if error.status_code in {401, 403}:
                    raise
                row.error = "pipeline_unavailable"
                break
            except ValueError:
                row.error = "pipeline_unavailable"
                break
            pipeline.graph.setdefault("meta", {})["source_import"] = {
                "reference": row.reference, "branch": branch, "classes": recipe["classes"],
                "recipe": digest(json_bytes(recipe)), "graph": _graph_digest(pipeline),
            }
            candidate.pipelines.append(pipeline)
            drafts.append(pipeline)
            row.pipelines.append(pipeline.name)
    return drafts


async def _import_channels(
    *, services: ServiceRegistry, extension: BaseExtension, apply: bool,
    request: Request, provider_id: str, connection_id: str, channels: list[dict[str, Any]],
    selection: dict[str, Any], list_bindings: Callable[..., list[dict[str, Any]]],
    prepare_bindings: Callable[..., dict[str, Any]],
) -> dict[str, Any]:
    try:
        choices = _Selection.model_validate(selection)
    except ValidationError:
        raise HTTPException(422, "invalid_selection") from None
    if apply and not choices.revision:
        raise HTTPException(409, "preview_required")
    if len({item.channel_id for item in choices.items}) != len(choices.items):
        raise HTTPException(422, "duplicate_channel")
    _authorize_import(request, provider_id, choices, apply=apply)
    store: ConfigStore = request.app.state.config_store
    current = await store.require_writable()
    provider = current.settings.extensions.get(provider_id, {})
    cameras = current.settings.extensions.get(_CAMERA_EXTENSION, {})
    try:
        bindings = list_bindings(settings=deepcopy(provider))
    except ValueError:
        raise HTTPException(409, "binding_conflict") from None
    rows = [_destination(request, provider_id, connection_id, item, bindings) for item in choices.items]
    try:
        available = [_Channel.model_validate(channel) for channel in channels]
    except ValidationError:
        raise HTTPException(409, "channel_unavailable") from None
    catalog = {channel.id: channel for channel in available}
    if len(catalog) != len(channels):
        raise HTTPException(409, "duplicate_channel")
    token = digest(json_bytes([
        revision(current), provider_id, connection_id, choices.model_dump(exclude={"revision"}),
        [catalog[item.channel_id].model_dump() for item in choices.items if item.channel_id in catalog],
    ]))
    try:
        devices = CamerasExtensionSettings.model_validate(cameras).devices
    except ValidationError:
        raise HTTPException(409, "camera_unavailable") from None
    existing = {camera.id: camera for camera in devices}
    if len(existing) != len(devices):
        raise HTTPException(409, "binding_conflict")

    proposed = deepcopy(cameras)
    targets = set()
    for row in rows:
        key = (row.camera_id, row.source_id)
        if key in targets:
            row.error = "binding_conflict"
            continue
        targets.add(key)
        row.error = _validate_channel(row, catalog.get(row.choice.channel_id), existing.get(row.camera_id))
        if not row.error:
            row.error = _plan_recipes(row, provider_id, current.pipelines)
        if not row.error and row.create:
            proposed.setdefault("devices", []).append(_new_camera(row).model_dump(mode="json"))

    def result(*, applied: bool = False) -> dict[str, Any]:
        return {"revision": token, "items": [row.result() for row in rows], "applied": applied}

    if any(row.error for row in rows):
        return result()
    try:
        updated = prepare_bindings(settings=deepcopy(provider), bindings=[row.binding() for row in rows])
    except ValueError:
        raise HTTPException(409, "binding_conflict") from None
    patches = {provider_id: updated}
    if proposed != cameras:
        patches[_CAMERA_EXTENSION] = proposed
    changes = updated != provider or proposed != cameras or any(row.recipes for row in rows)
    if apply and choices.revision != token and changes:
        raise HTTPException(409, "preview_changed")

    async with store.preview_settings(
        AppSettings(extensions=patches), preserve_extension_settings=lambda owner: owner not in patches,
        expected_config=current,
    ) as confirm:
        candidate = (await store.get_config()).model_copy(deep=True)
        if any(candidate.settings.extensions.get(owner) != value for owner, value in patches.items()):
            raise HTTPException(409, "binding_conflict")
        drafts = await _prepare_drafts(services, request, store, rows, candidate)
        if any(row.error for row in rows):
            return result()
        # Authorization may have changed while resolving models or mapping a view.
        _authorize_import(request, provider_id, choices, apply=apply)
        for row in rows:
            if not row.choice.camera_id:
                _authorize_camera(request, row.camera_id)
        for requirement in extension.settings_authorization_requirements(
            current_settings=cameras, proposed_settings=proposed,
        ):
            authorize_request(request, **requirement)
        if not apply:
            return result()
        await confirm(drafts=drafts)

    response = result(applied=True)
    orchestrator = getattr(request.app.state, "pipelines_orchestrator", None)
    if orchestrator is not None:
        try:
            orchestrator.trigger_reload()
        except Exception:
            logging.getLogger(__name__).warning("Camera import saved; pipeline reload pending")
            response["reload_pending"] = True
    return response


def register_source_import(services: ServiceRegistry, *, extension: BaseExtension) -> None:
    for action in ("preview", "apply"):
        services.register(
            f"cameras.import.{action}",
            partial(_import_channels, services=services, extension=extension, apply=action == "apply"),
        )
