"""Authorize provider-backed graphs and validate their bindings before starting them."""
from __future__ import annotations

from typing import Any

from fastapi import Request

from toposync.runtime.auth import authorize_request
from toposync.runtime.camera_providers import (
    CameraProviderUnavailable,
    call_camera_provider,
    camera_provider_capabilities,
)
from toposync.runtime.config_store import PipelineValidationError
from toposync.runtime.pipelines.compiler import CompiledPipeline
from toposync.runtime.services import ServiceRegistry

_CAPABILITIES = {
    "camera.event_gate": "read_signal",
    "camera.tracked_objects": "subscribe_objects",
    "camera.recording_reference": "recording_reference",
}


async def valid_camera_binding(
    services: ServiceRegistry, *, provider_id: str, camera_id: str, source_id: str,
    binding_id: str, capability: str,
) -> bool:
    if not all((provider_id, camera_id, source_id)):
        return False
    try:
        if capability not in await camera_provider_capabilities(services, provider_id):
            return False
        return await call_camera_provider(
            services, provider_id, "validate_binding", camera_id=camera_id, source_id=source_id,
            binding_id=binding_id, capability=capability,
        ) is True
    except Exception:
        # The caller must not see provider errors with connection or channel data.
        return False


def _authorize(*, request: Request, graph: dict[str, Any], activating: bool) -> None:
    nodes = graph.get("nodes")
    if not isinstance(nodes, list):
        return
    operators = [
        (str(node.get("operator", node.get("operator_id", ""))).strip(), node.get("config"))
        for node in nodes if isinstance(node, dict)
    ]
    if not any(operator in _CAPABILITIES for operator, _ in operators):
        return
    extensions = {"com.toposync.cameras"}
    cameras: set[str] = set()
    if activating:
        authorize_request(request, action="core:pipelines:runtime:write")
    for operator, config in operators:
        if operator.startswith("vision."):
            extensions.add("com.toposync.vision")
        if not isinstance(config, dict):
            continue
        if operator in _CAPABILITIES and config.get("provider_id"):
            extensions.add(str(config["provider_id"]).strip())
        if config.get("camera_id"):
            cameras.add(str(config["camera_id"]).strip())
        scope = config.get("scope")
        if isinstance(scope, dict) and isinstance(scope.get("camera_ids"), list):
            cameras.update(str(identifier).strip() for identifier in scope["camera_ids"])
        if config.get("composition_id"):
            authorize_request(request, action="core:compositions:read")
    for extension in sorted(extensions):
        authorize_request(request, action="core:extension:use", resource_type="core:extension",
                          resource_selector=extension)
    for camera in sorted(cameras):
        authorize_request(request, action="core:camera:read", resource_type="core:camera", resource_selector=camera)


def register_provider_access(services: ServiceRegistry) -> None:
    async def validate(*, compiled: CompiledPipeline, processing_server_id: str) -> None:
        nodes = {node.node_id: node for node in compiled.nodes}
        for edge in compiled.edges:
            gate = nodes[edge.source_node_id]
            video = nodes[edge.target_node_id]
            if gate.operator_id != "camera.event_gate" or video.operator_id != "camera.source":
                continue
            if video.normalized_config.get("rtsp_url") or any(
                gate.normalized_config.get(key) != video.normalized_config.get(key)
                for key in ("camera_id", "source_id")
            ):
                raise PipelineValidationError("The event gate and video must use the same camera and source")
        for node in compiled.nodes:
            capability = _CAPABILITIES.get(node.operator_id)
            if not capability:
                continue
            config = node.normalized_config
            provider_id = config.get("provider_id")
            if not provider_id:
                raise PipelineValidationError("Select a provider for the camera operator")
            if capability == "recording_reference":
                # This node follows an observation. Its binding is resolved anew from
                # that observation's immutable source and revision on every packet.
                try:
                    available = await camera_provider_capabilities(services, provider_id)
                except CameraProviderUnavailable:
                    available = ()
                if capability not in available:
                    raise PipelineValidationError("Camera recording provider unavailable")
                continue
            if processing_server_id not in ("", "local", None):
                raise PipelineValidationError("Camera provider sources run on the local server")
            if not await valid_camera_binding(
                services, provider_id=provider_id, camera_id=config.get("camera_id"),
                source_id=config.get("source_id"), binding_id=config.get("binding_id", ""),
                capability=capability,
            ):
                raise PipelineValidationError(
                    "Camera provider or binding unavailable. Check the connection, camera and source."
                )

    services.register("pipeline.authorize.com.toposync.cameras", _authorize)
    services.register("pipeline.validate_activation.com.toposync.cameras", validate)
