"""Extension-owned access and activation checks for pipelines with private resources."""
from __future__ import annotations

from fastapi import HTTPException, Request

from ..config_store import Pipeline
from ..services import ServiceRegistry
from .compiler import CompiledPipeline


async def authorize_pipeline(request: Request, pipeline: Pipeline, *, activating: bool = False) -> None:
    """Check the effective graph, including the graph produced from Python source."""
    services = getattr(request.app.state, "services", None)
    if services is None:
        return
    for service in services.list_ids("pipeline.authorize."):
        await services.call(service, request=request, graph=pipeline.graph, activating=activating)


async def accessible_pipelines(request: Request, pipelines: list[Pipeline]) -> list[Pipeline]:
    visible = []
    for pipeline in pipelines:
        try:
            await authorize_pipeline(request, pipeline)
        except HTTPException as error:
            if error.status_code != 403:
                raise
        else:
            visible.append(pipeline)
    return visible


async def validate_extension_resources(
    services: ServiceRegistry, compiled: CompiledPipeline, processing_server_id: str,
) -> None:
    for service in services.list_ids("pipeline.validate_activation."):
        await services.call(service, compiled=compiled, processing_server_id=processing_server_id)
