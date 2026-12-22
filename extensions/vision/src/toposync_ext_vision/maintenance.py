"""Explicit administrative operations. Importing a manifest never starts the plugin."""

from __future__ import annotations

import asyncio
from dataclasses import dataclass
from pathlib import Path
from typing import Any, BinaryIO

from fastapi import HTTPException

from toposync.runtime.services import ServiceRegistry


@dataclass(frozen=True)
class VisionMaintenance:
    data_dir: Path
    services: ServiceRegistry

    async def import_vision_manifest(self, payload: dict[str, Any]) -> dict[str, Any]:
        from .registry import import_custom_manifest

        return await asyncio.to_thread(
            import_custom_manifest,
            manifest_text=payload["manifest_text"],
            artifact_path_override=payload["artifact_path"],
            data_dir=self.data_dir,
            replace_existing=payload["replace_existing"],
            imported_by=payload["imported_by"],
            imported_via="api_processing_server_import",
        )

    async def inspect_vision_custom_onnx(
        self, *, filename: str, content_type: str, content: BinaryIO
    ):
        from .registry.custom_onnx import stage_custom_onnx_upload

        return await asyncio.to_thread(
            stage_custom_onnx_upload, stream=content, filename=filename, data_dir=self.data_dir
        )

    async def preview_vision_custom_onnx(
        self,
        *,
        payload: dict[str, Any],
        filename: str,
        content_type: str,
        content: bytes,
    ):
        from .registry.custom_onnx import preview_custom_onnx_model

        config = {k: v for k, v in payload.items() if k not in ("replace_existing", "imported_by")}
        return await asyncio.to_thread(preview_custom_onnx_model, image_bytes=content, **config)

    async def import_vision_custom_onnx(self, payload: dict[str, Any]):
        from .registry.custom_onnx import import_custom_onnx_model

        return await asyncio.to_thread(import_custom_onnx_model, data_dir=self.data_dir, **payload)

    async def probe_vision_huggingface(self, payload: dict[str, Any]):
        from .registry.huggingface import probe_huggingface_repo

        return await asyncio.to_thread(probe_huggingface_repo, data_dir=self.data_dir, **payload)

    async def inspect_vision_huggingface(self, payload: dict[str, Any]):
        from .registry.huggingface import inspect_huggingface_onnx

        return await self._stage_repository(inspect_huggingface_onnx, **payload)

    async def export_vision_huggingface(self, payload: dict[str, Any]):
        from .registry.huggingface import export_huggingface_model

        return await self._stage_repository(export_huggingface_model, **payload)

    async def _stage_repository(self, operation, *, repo_id: str, **options):
        return await asyncio.to_thread(operation, repo=repo_id, data_dir=self.data_dir, **options)

    async def import_vision_huggingface(self, payload: dict[str, Any]):
        from .registry.huggingface import import_huggingface_onnx_model

        return await asyncio.to_thread(
            import_huggingface_onnx_model, data_dir=self.data_dir, **payload
        )

    async def upload_vision_model_artifact(
        self,
        *,
        model_id: str,
        filename: str,
        content_type: str,
        content: BinaryIO,
    ):
        from .registry.artifact_upload import upload_model_artifact

        return await asyncio.to_thread(
            upload_model_artifact,
            model_id=model_id,
            stream=content,
            filename=filename,
            data_dir=self.data_dir,
        )

    async def _service(self, name: str, *, conflict: bool = False, **options) -> dict[str, Any]:
        try:
            result = await self.services.call(name, data_dir=self.data_dir, **options)
        except KeyError as exc:
            kind = "runtime" if name == "vision.runtime.probe" else "install"
            detail = f"Vision {kind} service unavailable"
            raise HTTPException(500, detail if conflict else f"{detail}: {exc}") from exc
        except RuntimeError as exc:
            raise HTTPException(409 if conflict else 400, str(exc)) from exc
        return dict(result or {})

    async def cleanup_vision_builder(self, payload: dict[str, Any]):
        return await self._service("vision.model_install.cleanup_builder", conflict=True, **payload)

    async def probe_vision_runtime(self, payload: dict[str, Any]):
        return await self._service("vision.runtime.probe", conflict=True, **payload)

    async def install_vision_model(self, *, model_id: str, payload: dict[str, Any]):
        options = {**payload, "mode": payload["mode"].strip()}
        return await self._service("vision.model_install.start", model_id=model_id, **options)

    async def cancel_vision_model(self, *, model_id: str, payload: dict[str, Any]):
        return await self._service(
            "vision.model_install.cancel", model_id=model_id, requested_by=payload["requested_by"]
        )

    async def retry_vision_model(self, *, model_id: str, payload: dict[str, Any]):
        return await self._service(
            "vision.model_install.retry", model_id=model_id, requested_by=payload["requested_by"]
        )
