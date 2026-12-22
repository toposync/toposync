"""Vision HTTP contract. Resolve permissions and destination before loading local code."""

from __future__ import annotations

import asyncio
from collections.abc import AsyncIterator, Callable
from contextlib import asynccontextmanager, suppress
from dataclasses import dataclass, field
from typing import Any, TYPE_CHECKING

from fastapi import Depends, FastAPI, File, Form, HTTPException, UploadFile
from pydantic import BaseModel

from . import vision_contracts as contracts
from .transport import HttpProcessingTransport, ProcessingTransportError

if TYPE_CHECKING:
    from toposync_ext_vision.maintenance import VisionMaintenance


@dataclass(frozen=True)
class VisionDestination:
    app: FastAPI
    actor: dict[str, Any] = field(default_factory=dict)
    connect: Callable[[float], HttpProcessingTransport] | None = None
    authenticated: bool = True

    def require_authentication(self, operation: str) -> None:
        if not self.authenticated:
            raise HTTPException(403, f"{operation} requires processing authentication")

    async def upload(self, file: UploadFile, fallback: str) -> dict[str, Any]:
        # FastAPI owns the form lifetime. Keep the spool on disk for local operations.
        return {
            "filename": file.filename or fallback,
            "content_type": file.content_type or "application/octet-stream",
            "content": await file.read() if self.connect else file.file,
        }

    def payload(self, body: BaseModel) -> dict[str, Any]:
        payload = body.model_dump(mode="json")
        for key in ("imported_by", "requested_by"):
            if key in payload and not payload[key]:
                payload[key] = self.actor
        return payload

    def _local(self) -> VisionMaintenance:
        state = self.app.state
        state.extensions.check_maintenance_package("toposync_ext_vision", "com.toposync.vision")
        from toposync_ext_vision.maintenance import VisionMaintenance

        return VisionMaintenance(state.config_store.paths.data_dir, state.services)

    @asynccontextmanager
    async def receiver(
        self, timeout_s: float
    ) -> AsyncIterator[VisionMaintenance | HttpProcessingTransport]:
        if self.connect is None:
            try:
                local = await asyncio.to_thread(self._local)
            except Exception as exc:
                raise HTTPException(500, f"Vision extension unavailable: {exc}") from exc
            try:
                yield local
            except ImportError as exc:
                raise HTTPException(500, f"Vision extension unavailable: {exc}") from exc
            except (FileNotFoundError, RuntimeError, ValueError) as exc:
                raise HTTPException(400, str(exc)) from exc
            return

        try:
            transport = self.connect(timeout_s)
        except ProcessingTransportError as exc:
            raise HTTPException(400, str(exc)) from exc
        try:
            yield transport
        except ProcessingTransportError as exc:
            raise HTTPException(502, str(exc)) from exc
        finally:
            with suppress(Exception):
                await transport.close()


def register_vision_routes(app: FastAPI, prefix: str, resolve: Callable) -> None:
    destination = Depends(resolve)

    @app.post(
        prefix + "/manifests/import", response_model=contracts.ProcessingServerVisionManifestImportResponse
    )
    async def import_vision_manifest(
        body: contracts.ProcessingServerVisionManifestImportRequest,
        target: VisionDestination = destination,
    ):
        async with target.receiver(20) as receiver:
            return await receiver.import_vision_manifest(target.payload(body))

    @app.post(prefix + "/custom-onnx/inspect", response_model=dict[str, Any])
    async def inspect_vision_custom_onnx(
        file: UploadFile = File(...), target: VisionDestination = destination
    ):
        async with target.receiver(120) as receiver:
            return await receiver.inspect_vision_custom_onnx(
                **await target.upload(file, "custom-model.onnx")
            )

    @app.post(prefix + "/custom-onnx/preview", response_model=dict[str, Any])
    async def preview_vision_custom_onnx(
        config_json: str = Form("{}"),
        image: UploadFile = File(...),
        target: VisionDestination = destination,
    ):
        try:
            body = contracts.ProcessingServerVisionCustomOnnxRequest.model_validate_json(
                config_json or "{}"
            )
        except ValueError as exc:
            raise HTTPException(400, f"Invalid custom ONNX preview config: {exc}") from exc
        async with target.receiver(120) as receiver:
            return await receiver.preview_vision_custom_onnx(
                payload=body.model_dump(mode="json"),
                filename=image.filename or "preview-image.png",
                content_type=image.content_type or "application/octet-stream",
                content=await image.read(),
            )

    @app.post(
        prefix + "/custom-onnx/import", response_model=contracts.ProcessingServerVisionManifestImportResponse
    )
    async def import_vision_custom_onnx(
        body: contracts.ProcessingServerVisionCustomOnnxRequest,
        target: VisionDestination = destination,
    ):
        async with target.receiver(120) as receiver:
            return await receiver.import_vision_custom_onnx(target.payload(body))

    @app.post(
        prefix + "/huggingface/probe",
        response_model=contracts.ProcessingServerVisionHuggingFaceProbeResponse,
    )
    async def probe_vision_huggingface(
        body: contracts.ProcessingServerVisionHuggingFaceProbeRequest,
        target: VisionDestination = destination,
    ):
        async with target.receiver(120) as receiver:
            return await receiver.probe_vision_huggingface(target.payload(body))

    @app.post(
        prefix + "/huggingface/inspect",
        response_model=contracts.ProcessingServerVisionHuggingFaceInspectResponse,
    )
    async def inspect_vision_huggingface(
        body: contracts.ProcessingServerVisionHuggingFaceInspectRequest,
        target: VisionDestination = destination,
    ):
        async with target.receiver(120) as receiver:
            return await receiver.inspect_vision_huggingface(target.payload(body))

    @app.post(
        prefix + "/huggingface/export",
        response_model=contracts.ProcessingServerVisionHuggingFaceInspectResponse,
    )
    async def export_vision_huggingface(
        body: contracts.ProcessingServerVisionHuggingFaceExportRequest,
        target: VisionDestination = destination,
    ):
        async with target.receiver(1200) as receiver:
            return await receiver.export_vision_huggingface(target.payload(body))

    @app.post(
        prefix + "/huggingface/import", response_model=contracts.ProcessingServerVisionManifestImportResponse
    )
    async def import_vision_huggingface(
        body: contracts.ProcessingServerVisionHuggingFaceImportRequest,
        target: VisionDestination = destination,
    ):
        async with target.receiver(120) as receiver:
            return await receiver.import_vision_huggingface(target.payload(body))

    @app.post(prefix + "/models/builder/cleanup", response_model=dict[str, Any])
    async def cleanup_vision_builder(
        body: contracts.ProcessingServerVisionBuilderCleanupRequest,
        target: VisionDestination = destination,
    ):
        target.require_authentication("Builder cleanup")
        if not body.acknowledge_cleanup:
            raise HTTPException(400, "Builder cleanup requires confirmation")
        async with target.receiver(20) as receiver:
            return await receiver.cleanup_vision_builder(target.payload(body))

    @app.post(prefix + "/runtime/probe", response_model=dict[str, Any])
    async def probe_vision_runtime(
        body: contracts.ProcessingServerVisionRuntimeProbeRequest,
        target: VisionDestination = destination,
    ):
        target.require_authentication("Runtime probe")
        async with target.receiver(120) as receiver:
            return await receiver.probe_vision_runtime(target.payload(body))

    @app.post(
        prefix + "/models/{model_id}/install",
        response_model=contracts.ProcessingServerVisionModelInstallResponse,
    )
    async def install_vision_model(
        model_id: str,
        body: contracts.ProcessingServerVisionModelInstallRequest,
        target: VisionDestination = destination,
    ):
        async with target.receiver(20) as receiver:
            return await receiver.install_vision_model(
                model_id=model_id, payload=target.payload(body)
            )

    @app.post(
        prefix + "/models/{model_id}/cancel",
        response_model=contracts.ProcessingServerVisionModelInstallResponse,
    )
    async def cancel_vision_model(
        model_id: str,
        body: contracts.ProcessingServerVisionModelInstallRequest,
        target: VisionDestination = destination,
    ):
        async with target.receiver(20) as receiver:
            return await receiver.cancel_vision_model(
                model_id=model_id, payload=target.payload(body)
            )

    @app.post(
        prefix + "/models/{model_id}/retry",
        response_model=contracts.ProcessingServerVisionModelInstallResponse,
    )
    async def retry_vision_model(
        model_id: str,
        body: contracts.ProcessingServerVisionModelInstallRequest,
        target: VisionDestination = destination,
    ):
        async with target.receiver(20) as receiver:
            return await receiver.retry_vision_model(
                model_id=model_id, payload=target.payload(body)
            )

    @app.post(
        prefix + "/models/{model_id}/artifact",
        response_model=contracts.ProcessingServerVisionModelArtifactUploadResponse,
    )
    async def upload_vision_model_artifact(
        model_id: str, file: UploadFile = File(...), target: VisionDestination = destination
    ):
        async with target.receiver(120) as receiver:
            return await receiver.upload_vision_model_artifact(
                model_id=model_id,
                **await target.upload(file, f"{model_id}.onnx" if target.connect else ""),
            )
