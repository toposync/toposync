from __future__ import annotations

import asyncio
import fnmatch
import json
import logging
import mimetypes
import os
import re
import sqlite3
import threading
import time
import uuid
from collections import deque
from contextlib import asynccontextmanager, suppress
from functools import partial
from pathlib import Path
from typing import Any, Awaitable, Callable, Literal, TypeVar

from fastapi import FastAPI, File, Form, HTTPException, Query, Request, UploadFile
from fastapi.responses import FileResponse, HTMLResponse, JSONResponse, RedirectResponse, Response
from starlette.responses import StreamingResponse
from toposync.runtime.pipelines.inspection import PipelineInspectionStore
from toposync.runtime.pipelines.capture_receipts import CaptureReceipts
from toposync.runtime.pipelines.editing import PipelineEditRequest, PipelineRead, pipeline_revision, prepare_pipeline_duplicate
from toposync.runtime.pipelines.inspection_api import install_inspection_routes
from toposync.runtime.pipelines.demands import ResourceDemandRegistry
from toposync.runtime.pipelines.demand_api import install_demand_routes
from toposync.runtime import automatic as automatic_policy
from toposync.runtime.automatic_api import install_automatic_routes
from toposync.runtime.automatic_runtime import AutomaticController
from starlette.routing import get_route_path
from starlette.staticfiles import StaticFiles
from starlette.types import Receive, Scope, Send
from pydantic import BaseModel, Field

from toposync import __version__
from toposync.extensions import run_extension_shutdown_callbacks
from toposync.extensions.manager import ExtensionManager, register_extension_services
from toposync.runtime.agent_access import install_agent_routes, protect_agent_response
from toposync.runtime.agent_preview import etag, install_preview, prepare_candidate, preview_asset, project
from toposync.runtime.api_catalog import (
    AGENT_READ,
    CATALOG_PATH,
    authorize_agent_request,
    build_catalog,
    install_catalog_routes,
)
from toposync.runtime.auth import (
    AGENT_ACTION,
    AGENT_RESOURCE,
    AuthContext,
    AuthRuntime,
    authorize_request as _require,
    request_auth_context as _auth_context,
)
from toposync.runtime.device_store import DeviceStore
from toposync.runtime.geographic import GeographicRateLimit, GeographicSearch, GeographicSearchRequest, map_configuration
from toposync.runtime.notifications.time_query import resolve_history_time
from toposync.runtime.event_bus import EventBus, EventOutcome
from toposync.runtime.config_api import install_config_error_handler
from toposync.runtime.composition_files import register_core_package_elements
from toposync.runtime.config_store import (
    AppConfig,
    AppSettings,
    InstallationTimezone,
    Composition,
    ConfigStore,
    ConfigUnavailableError,
    Pipeline,
    PipelineAlreadyExistsError,
    PipelineRevisionConflictError,
    PipelineValidationError,
    PROCESSING_SERVERS_KEY,
    ProcessingServer,
    UserDataPaths,
)
from toposync.runtime.extension_management import (
    ExtensionManagementCatalog,
    PipOperationResult,
    build_extension_management_catalog,
    disabled_extension_ids_from_settings,
    disable_extension,
    enable_extension,
    ensure_desired_extensions_installed,
    install_manual_extension,
    install_recommended_extension,
    remove_extension,
)
from toposync.runtime.notifications import NotificationsRuntime
from toposync.runtime.notifications.access import NotificationAccess
from toposync.runtime.notifications.activity_api import install_activity_routes
from toposync.runtime.services import ServiceRegistry
from toposync.runtime.processing_diagnostics import collect_processing_server_diagnostics
from toposync.runtime.pipelines import (
    ArtifactMemoryCounter,
    CompiledPipeline,
    GraphCompileError,
    OperatorDefinition,
    OperatorRegistry,
    PipelineGraphCompiler,
    PipelineRuntime,
    PipelineRuntimeDependencies,
    register_builtin_operators,
)
from toposync.runtime.pipelines.execution_scheduler import ExecutionScheduler
from toposync.runtime.pipelines.python_dsl import (
    PythonDslCompileError,
    compile_python_source_to_graph,
)
from toposync.runtime.pipelines.recommendations import (
    PipelineActivationError,
    PipelineAlert,
    analyze_compiled_pipeline,
)
from toposync.runtime.pipelines.safe_expression import SafeExpression, SafeExpressionError
from toposync.runtime.pipelines.stats import PipelineStatsStore
from toposync.runtime.pipelines.storage import (
    PipelineStorageManager,
    storage_limits_from_pipeline,
    storage_settings_from_core_settings,
)
from toposync.runtime.pipelines.telemetry import (
    MAX_IMAGE_MARKER_QUERY_LIMIT,
    METRIC_AI_CONDITION_CONFIDENCE,
    METRIC_MOTION_SCORE,
    METRIC_ONVIF_GATE_OPEN,
    METRIC_STORE_IMAGE,
    METRIC_VISION_CONFIDENCE,
    create_default_pipeline_telemetry_disk_checkpoint,
    create_default_pipeline_telemetry_store,
)
from toposync.runtime.pipelines.preview import (
    PipelinePreviewError,
    build_preview_registry,
    freeze_reference_packet,
    prepare_preview_pipeline,
    reference_capture_evidence,
    resolve_preview_packet_image,
)
from toposync.runtime.pipelines.operators_sinks import ImageStorageFormat, _encode_image_bytes
from toposync.runtime.pipelines.step_snapshots import PipelineStepSnapshotStore
from toposync.runtime.pipelines.step_snapshots import build_step_input_snapshot_rel_path
from toposync.runtime.pipelines.distributed.orchestrator import PipelinesOrchestrator
from toposync.runtime.pipelines.distributed.transport import (
    HttpProcessingTransport,
    ProcessingTransportError,
)
from toposync.runtime.pipelines.templates import (
    PipelineTemplateError,
    camera_default_source_ids_by_id,
    default_instance_name,
    instantiate_camera_template_graph,
)

logger = logging.getLogger("toposync")
DEFAULT_PIPELINES_TELEMETRY_METRICS = [
    METRIC_MOTION_SCORE,
    METRIC_ONVIF_GATE_OPEN,
    METRIC_VISION_CONFIDENCE,
    METRIC_AI_CONDITION_CONFIDENCE,
]
CLIENT_CLOSED_REQUEST_STATUS = 499
NOTIFICATIONS_LIST_READ_CONCURRENCY = 4
NOTIFICATIONS_COUNT_READ_CONCURRENCY = 2
NOTIFICATIONS_DETAIL_READ_CONCURRENCY = 8
PIPELINE_TELEMETRY_AGGREGATE_NUMERIC_READ_CONCURRENCY = 2
PIPELINE_TELEMETRY_AGGREGATE_IMAGE_MARKERS_READ_CONCURRENCY = 1
PIPELINE_TELEMETRY_NUMERIC_READ_CONCURRENCY = 4
PIPELINE_TELEMETRY_IMAGE_MARKERS_READ_CONCURRENCY = 2
PIPELINE_PREVIEW_FRAME_CONCURRENCY = 2
PIPELINE_COMPILE_CONCURRENCY = 2
PROCESSING_SERVER_STATUS_CONCURRENCY = 4
# asyncio can dispatch callbacks up to one monotonic clock tick early.
# A 10 ms sleep can spin on the Windows Desktop's 15.625 ms clock.
REQUEST_DISCONNECT_POLL_SECONDS = max(0.01, 2 * time.get_clock_info("monotonic").resolution)
_RequestWorkResult = TypeVar("_RequestWorkResult")


class _RequestWorkCancelled(Exception):
    pass


class _RequestConcurrencyLimiter:
    def __init__(self, limit: int, *, prefer_latest: bool = False) -> None:
        self._limit = max(1, int(limit))
        self._prefer_latest = bool(prefer_latest)
        self._active = 0
        self._waiters: deque[asyncio.Future[None]] = deque()
        self._lock = threading.Lock()

    async def acquire(self) -> None:
        loop = asyncio.get_running_loop()
        with self._lock:
            if self._active < self._limit:
                self._active += 1
                return
            future: asyncio.Future[None] = loop.create_future()
            self._waiters.append(future)

        try:
            await future
        except BaseException:
            with self._lock:
                if future.done() and not future.cancelled():
                    self._release_unlocked()
                else:
                    future.cancel()
                    with suppress(ValueError):
                        self._waiters.remove(future)
            raise

    def release(self) -> None:
        with self._lock:
            self._release_unlocked()

    def _release_unlocked(self) -> None:
        while self._waiters:
            future = self._waiters.pop() if self._prefer_latest else self._waiters.popleft()
            if future.done():
                continue
            future.set_result(None)
            return
        if self._active <= 0:
            raise ValueError("Request concurrency limiter released too many times")
        self._active -= 1


def _client_closed_request_exception() -> HTTPException:
    return HTTPException(status_code=CLIENT_CLOSED_REQUEST_STATUS, detail="Client closed request")


async def _request_is_disconnected(request: Request, cancel_event: threading.Event) -> bool:
    try:
        if await request.is_disconnected():
            cancel_event.set()
            return True
    except Exception:
        logger.debug("Failed to check request disconnect", exc_info=True)
    return False


async def _watch_request_disconnect(request: Request, cancel_event: threading.Event) -> bool:
    try:
        while not cancel_event.is_set():
            if await _request_is_disconnected(request, cancel_event):
                return True
            await asyncio.sleep(REQUEST_DISCONNECT_POLL_SECONDS)
    except asyncio.CancelledError:
        raise
    except Exception:
        logger.debug("Failed to monitor request disconnect", exc_info=True)
    return False


def _drain_cancelled_request_work(future: asyncio.Future[Any]) -> None:
    if future.cancelled():
        return
    try:
        future.result()
    except _RequestWorkCancelled:
        return
    except Exception:
        logger.debug("Cancelled request work finished with an error", exc_info=True)


def _release_limiter_after_request_work(
    limiter: asyncio.Semaphore,
    future: asyncio.Future[Any],
) -> None:
    limiter.release()


async def _cancel_and_drain_async_request_work(task: asyncio.Task[Any]) -> None:
    if not task.done():
        task.cancel()
    try:
        await task
    except asyncio.CancelledError:
        return
    except _RequestWorkCancelled:
        return
    except Exception:
        logger.debug("Cancelled async request work finished with an error", exc_info=True)


async def _run_cancelable_request_work(
    request: Request,
    work: Callable[[Callable[[], None]], _RequestWorkResult],
    *,
    limiter: asyncio.Semaphore | None = None,
) -> _RequestWorkResult:
    cancel_event = threading.Event()
    limiter_acquired = False
    work_future: asyncio.Future[_RequestWorkResult] | None = None

    def check_cancelled() -> None:
        if cancel_event.is_set():
            raise _RequestWorkCancelled()

    def run() -> _RequestWorkResult:
        check_cancelled()
        return work(check_cancelled)

    loop = asyncio.get_running_loop()
    disconnect_task = asyncio.create_task(
        _watch_request_disconnect(request, cancel_event),
        name="toposync.request.disconnect-watch",
    )

    try:
        if limiter is not None:
            acquire_task = asyncio.create_task(
                limiter.acquire(),
                name="toposync.request.limiter-acquire",
            )
            try:
                done, _pending = await asyncio.wait(
                    {acquire_task, disconnect_task},
                    return_when=asyncio.FIRST_COMPLETED,
                )
                if acquire_task in done:
                    await acquire_task
                    limiter_acquired = True
                    if await _request_is_disconnected(request, cancel_event):
                        raise _client_closed_request_exception()
                    check_cancelled()
                else:
                    disconnected = False
                    if disconnect_task in done:
                        disconnected = bool(await disconnect_task)
                    if disconnected:
                        cancel_event.set()
                        raise _client_closed_request_exception()
                    await acquire_task
                    limiter_acquired = True
                    if await _request_is_disconnected(request, cancel_event):
                        raise _client_closed_request_exception()
                    check_cancelled()
            finally:
                if not limiter_acquired and not acquire_task.done():
                    acquire_task.cancel()
                    with suppress(asyncio.CancelledError):
                        await acquire_task

        if await _request_is_disconnected(request, cancel_event):
            raise _client_closed_request_exception()

        work_future = loop.run_in_executor(None, run)
        done, _pending = await asyncio.wait(
            {work_future, disconnect_task},
            return_when=asyncio.FIRST_COMPLETED,
        )
        if work_future in done:
            return await work_future

        disconnected = False
        if disconnect_task in done:
            disconnected = bool(await disconnect_task)
        if disconnected:
            cancel_event.set()
            work_future.add_done_callback(_drain_cancelled_request_work)
            raise _client_closed_request_exception()

        return await work_future
    except _RequestWorkCancelled as exc:
        raise _client_closed_request_exception() from exc
    except asyncio.CancelledError:
        cancel_event.set()
        if work_future is not None:
            work_future.add_done_callback(_drain_cancelled_request_work)
        raise
    finally:
        cancel_event.set()
        if limiter_acquired and limiter is not None:
            if work_future is not None and not work_future.done():
                work_future.add_done_callback(partial(_release_limiter_after_request_work, limiter))
            else:
                limiter.release()
        if not disconnect_task.done():
            disconnect_task.cancel()
            with suppress(asyncio.CancelledError):
                await disconnect_task


async def _run_cancelable_async_request_work(
    request: Request,
    work: Callable[[Callable[[], None]], Awaitable[_RequestWorkResult]],
    *,
    limiter: asyncio.Semaphore | None = None,
) -> _RequestWorkResult:
    cancel_event = threading.Event()
    limiter_acquired = False
    work_task: asyncio.Task[_RequestWorkResult] | None = None

    def check_cancelled() -> None:
        if cancel_event.is_set():
            raise _RequestWorkCancelled()

    async def run() -> _RequestWorkResult:
        check_cancelled()
        return await work(check_cancelled)

    disconnect_task = asyncio.create_task(
        _watch_request_disconnect(request, cancel_event),
        name="toposync.request.disconnect-watch",
    )

    try:
        if limiter is not None:
            acquire_task = asyncio.create_task(
                limiter.acquire(),
                name="toposync.request.limiter-acquire",
            )
            try:
                done, _pending = await asyncio.wait(
                    {acquire_task, disconnect_task},
                    return_when=asyncio.FIRST_COMPLETED,
                )
                if acquire_task in done:
                    await acquire_task
                    limiter_acquired = True
                    if await _request_is_disconnected(request, cancel_event):
                        raise _client_closed_request_exception()
                    check_cancelled()
                else:
                    disconnected = False
                    if disconnect_task in done:
                        disconnected = bool(await disconnect_task)
                    if disconnected:
                        cancel_event.set()
                        raise _client_closed_request_exception()
                    await acquire_task
                    limiter_acquired = True
                    if await _request_is_disconnected(request, cancel_event):
                        raise _client_closed_request_exception()
                    check_cancelled()
            finally:
                if not limiter_acquired and not acquire_task.done():
                    acquire_task.cancel()
                    with suppress(asyncio.CancelledError):
                        await acquire_task

        if await _request_is_disconnected(request, cancel_event):
            raise _client_closed_request_exception()

        work_task = asyncio.create_task(run(), name="toposync.request.async-work")
        done, _pending = await asyncio.wait(
            {work_task, disconnect_task},
            return_when=asyncio.FIRST_COMPLETED,
        )
        if work_task in done:
            return await work_task

        disconnected = False
        if disconnect_task in done:
            disconnected = bool(await disconnect_task)
        if disconnected:
            cancel_event.set()
            await _cancel_and_drain_async_request_work(work_task)
            raise _client_closed_request_exception()

        return await work_task
    except _RequestWorkCancelled as exc:
        raise _client_closed_request_exception() from exc
    except asyncio.CancelledError:
        cancel_event.set()
        if work_task is not None:
            await _cancel_and_drain_async_request_work(work_task)
        raise
    finally:
        cancel_event.set()
        if limiter_acquired and limiter is not None:
            limiter.release()
        if not disconnect_task.done():
            disconnect_task.cancel()
            with suppress(asyncio.CancelledError):
                await disconnect_task


class PipelineActivation(BaseModel):
    model_config = {"extra": "forbid", "strict": True}
    enabled: bool


class EmitEventRequest(BaseModel):
    payload: Any = Field(default_factory=dict)
    context: dict[str, Any] = Field(default_factory=dict)


class EmitEventResponse(BaseModel):
    payload: Any
    result: Any
    prevented_default: bool
    stopped: bool


class CompositionSummary(BaseModel):
    id: str
    name: str
    default_name_key: str | None = None

    @classmethod
    def from_composition(cls, composition: Composition) -> CompositionSummary:
        return cls(id=composition.id, name=composition.name,
                   default_name_key=composition.meta.get("default_name_key"))


class CompositionsIndexResponse(BaseModel):
    active_composition_id: str
    compositions: list[CompositionSummary]
    first_space_pending: bool
    can_manage: bool


class CreateCompositionRequest(BaseModel):
    name: str
    id: str | None = None


class PatchCompositionMetaRequest(BaseModel):
    changes: dict[str, Any]
    expected: dict[str, Any]


class RenameCompositionRequest(BaseModel):
    name: str
    first_space: bool = False


class DeleteCompositionResponse(BaseModel):
    active_composition_id: str
    compositions: list[CompositionSummary]
    active_composition: Composition


class UploadFileResponse(BaseModel):
    dir: str
    path: str
    url: str
    filename: str
    content_type: str | None = None
    size_bytes: int


class FileExistsResponse(BaseModel):
    exists: bool


def _normalize_telemetry_aggregation(value: str | None) -> str:
    raw = str(value or "").strip().lower() or "max"
    if raw != "max":
        raise HTTPException(status_code=400, detail=f"Unsupported telemetry aggregation '{raw}'")
    return raw


class ExtensionSettingsResponse(BaseModel):
    extension_id: str
    settings: dict[str, Any] = Field(default_factory=dict)


class ConfigurationDiagnostics(BaseModel):
    state: Literal["ok", "degraded"]
    can_manage: bool
    last_confirmed_at: str | None


class ExtensionInstallRequest(BaseModel):
    pip_spec: str


class ExtensionOperationResponse(BaseModel):
    ok: bool
    pip: PipOperationResult | None = None
    catalog: ExtensionManagementCatalog
    error: str | None = None


class PipelinesListResponse(BaseModel):
    pipelines: list[PipelineRead]


class ProcessingServersListResponse(BaseModel):
    servers: list[ProcessingServer]


class ProcessingServerStatusResponse(BaseModel):
    ok: bool
    status: dict[str, Any] = Field(default_factory=dict)
    error: str | None = None


class ProcessingServerVisionManifestImportRequest(BaseModel):
    manifest_text: str = ""
    artifact_path: str = ""
    replace_existing: bool = False
    imported_by: dict[str, Any] = Field(default_factory=dict)


class ProcessingServerVisionManifestImportResponse(BaseModel):
    model_id: str
    display_name: str = ""
    task: str = ""
    runtime: str = ""
    artifact_path: str = ""
    artifact_exists: bool = False
    manifest_path: str = ""
    custom: bool = True
    replaced: bool = False
    provenance: dict[str, Any] = Field(default_factory=dict)
    provenance_diff: dict[str, Any] = Field(default_factory=dict)


class ProcessingServerVisionCustomOnnxRequest(BaseModel):
    artifact_path: str = ""
    uploaded_filename: str = ""
    display_name: str = ""
    task: Literal["classification", "detection", "segmentation"] = "detection"
    adapter_family: str = ""
    tensor_name: str = ""
    width: int = 640
    height: int = 640
    layout: str = "nchw"
    color_order: str = "rgb"
    resize_mode: str = "stretch"
    rescale_factor: float = 1.0
    normalization_mean: list[float] = Field(default_factory=list)
    normalization_std: list[float] = Field(default_factory=list)
    output_name: str = ""
    label_output_name: str = ""
    mask_output_name: str = ""
    box_format: str = "xyxy01"
    mask_format: str = "full_frame_binary"
    class_labels: list[str] = Field(default_factory=list)
    source_url: str = ""
    replace_existing: bool = False
    imported_by: dict[str, Any] = Field(default_factory=dict)


class ProcessingServerVisionHuggingFaceProbeRequest(BaseModel):
    repo: str = ""
    revision: str = ""


class ProcessingServerVisionHuggingFaceProbeResponse(BaseModel):
    repo_id: str = ""
    source_url: str = ""
    requested_revision: str = ""
    resolved_revision: str = ""
    pipeline_tag: str = ""
    detected_task: str = ""
    declared_license: str = ""
    onnx_candidates: list[dict[str, Any]] = Field(default_factory=list)
    download_supported: bool = False
    download_reason: str = ""
    export_supported: bool = False
    export_reason: str = ""
    recipe_id: str = ""
    recipe_label: str = ""
    export_runtime: str = ""
    export_guide_url: str = ""
    labels: list[str] = Field(default_factory=list)
    preprocess_defaults: dict[str, Any] = Field(default_factory=dict)
    suggested_display_name: str = ""


class ProcessingServerVisionHuggingFaceInspectRequest(BaseModel):
    repo_id: str = ""
    revision: str = ""
    onnx_filename: str = ""
    task: Literal["classification", "detection", "segmentation"] = "detection"


class ProcessingServerVisionHuggingFaceExportRequest(BaseModel):
    repo_id: str = ""
    revision: str = ""
    task: Literal["classification", "detection", "segmentation"] = "detection"
    recipe_id: str = ""
    acknowledge_upstream_terms: bool = False


class ProcessingServerVisionHuggingFaceInspectResponse(BaseModel):
    artifact_path: str = ""
    uploaded_filename: str = ""
    file_size_bytes: int = 0
    suggested_display_name: str = ""
    input_tensors: list[dict[str, Any]] = Field(default_factory=list)
    output_tensors: list[dict[str, Any]] = Field(default_factory=list)
    task_suggestions: list[dict[str, Any]] = Field(default_factory=list)
    supported_task_adapters: list[dict[str, Any]] = Field(default_factory=list)
    repo_id: str = ""
    source_url: str = ""
    resolved_revision: str = ""
    declared_license: str = ""
    pipeline_tag: str = ""
    detected_task: str = ""
    labels: list[str] = Field(default_factory=list)
    preprocess_defaults: dict[str, Any] = Field(default_factory=dict)
    source_origin: str = ""
    artifact_source_kind: str = ""
    recipe_id: str = ""
    recipe_label: str = ""
    builder_runtime: str = ""
    build_log_path: str = ""


class ProcessingServerVisionHuggingFaceImportRequest(BaseModel):
    artifact_path: str = ""
    repo_id: str = ""
    resolved_revision: str = ""
    onnx_filename: str = ""
    uploaded_filename: str = ""
    display_name: str = ""
    task: Literal["classification", "detection", "segmentation"] = "detection"
    adapter_family: str = ""
    artifact_source_kind: str = "hub_onnx"
    tensor_name: str = ""
    width: int = 640
    height: int = 640
    layout: str = "nchw"
    color_order: str = "rgb"
    resize_mode: str = "stretch"
    rescale_factor: float = 1.0
    normalization_mean: list[float] = Field(default_factory=list)
    normalization_std: list[float] = Field(default_factory=list)
    output_name: str = ""
    label_output_name: str = ""
    mask_output_name: str = ""
    box_format: str = "xyxy01"
    mask_format: str = "full_frame_binary"
    class_labels: list[str] = Field(default_factory=list)
    recipe_id: str = ""
    replace_existing: bool = False
    imported_by: dict[str, Any] = Field(default_factory=dict)


class ProcessingServerVisionModelInstallRequest(BaseModel):
    force: bool = False
    mode: str = ""
    acknowledge_upstream_terms: bool = False
    requested_by: dict[str, Any] = Field(default_factory=dict)


class ProcessingServerVisionBuilderCleanupRequest(BaseModel):
    model_id: str
    acknowledge_cleanup: bool = False


class ProcessingServerVisionRuntimeProbeRequest(BaseModel):
    provider: Literal[
        "CPUExecutionProvider", "CUDAExecutionProvider", "DmlExecutionProvider"
    ] = "CPUExecutionProvider"


class ProcessingServerVisionModelInstallResponse(BaseModel):
    job_id: str
    model_id: str
    display_name: str = ""
    artifact_path: str = ""
    status: str = ""
    phase: str = ""
    progress_pct: float = 0.0
    progress_mode: str = "indeterminate"
    last_activity_at: float | None = None
    activity_kind: str | None = None
    output_bytes: int | None = None
    upstream_terms_acknowledged: bool = False
    bytes_completed: int = 0
    bytes_total: int = 0
    source_kind: str = ""
    source_label: str = ""
    requested_by: dict[str, Any] = Field(default_factory=dict)
    accepted_source_labels: list[str] = Field(default_factory=list)
    provenance_path: str = ""
    build_log_path: str = ""
    export_log_path: str = ""
    output_sha256: str = ""
    error: str | None = None
    started_at: float = 0.0
    updated_at: float = 0.0
    finished_at: float | None = None


class ProcessingServerVisionModelArtifactUploadResponse(BaseModel):
    model_id: str
    display_name: str = ""
    task: str = ""
    runtime: str = ""
    artifact_path: str = ""
    artifact_exists: bool = False
    expected_filename: str = ""
    uploaded_filename: str = ""
    sha256: str = ""
    size_bytes: int = 0
    replaced: bool = False
    custom: bool = False


class OperatorsListResponse(BaseModel):
    operators: list[OperatorDefinition]


class PipelineCompileRequest(BaseModel):
    pipeline: Pipeline


class PipelineCompileResponse(BaseModel):
    pipeline: dict[str, Any]
    shared_signatures: dict[str, list[dict[str, Any]]] = Field(default_factory=dict)
    alerts: list[PipelineAlert] = Field(default_factory=list)


class PipelineCompilePythonResponse(BaseModel):
    graph: dict[str, Any] = Field(default_factory=dict)
    pipeline: dict[str, Any]
    shared_signatures: dict[str, list[dict[str, Any]]] = Field(default_factory=dict)
    alerts: list[PipelineAlert] = Field(default_factory=list)


def _serialize_compiled_pipeline(pipeline: CompiledPipeline) -> dict[str, Any]:
    return {
        "name": pipeline.name,
        "schema_version": pipeline.schema_version,
        "topological_order": list(pipeline.topological_order),
        "nodes": [
            {
                "id": node.node_id,
                "operator_id": node.operator_id,
                "normalized_config": node.normalized_config,
                "signature": node.signature,
                "shareable": node.shareable,
            }
            for node in pipeline.nodes
        ],
        "edges": [
            {
                "source_node_id": edge.source_node_id,
                "source_port": edge.source_port,
                "target_node_id": edge.target_node_id,
                "target_port": edge.target_port,
                # Keep the flat channel fields for existing API consumers.
                "channel_maxsize": edge.channel_maxsize,
                "channel_drop_policy": edge.channel_drop_policy.value,
                **edge.as_contract_dict(),
            }
            for edge in pipeline.edges
        ],
    }


def _http_processing_transport(
    server: ProcessingServer, *, timeout_s: float
) -> HttpProcessingTransport:
    return HttpProcessingTransport(
        base_url=server.url,
        username=getattr(server, "username", ""),
        password=getattr(server, "password", ""),
        timeout_s=timeout_s,
    )


async def _close_processing_transport(transport: HttpProcessingTransport) -> None:
    with suppress(Exception):
        await transport.close()


async def _build_pipeline_diagnostics_context(
    config_store: ConfigStore, *, processing_server_id: str = "local",
    config: AppConfig | None = None,
) -> dict[str, Any]:
    cfg = config if config is not None else await config_store.get_config()
    context: dict[str, Any] = {
        "data_dir": str(config_store.paths.data_dir),
        "compositions": [composition.model_dump(mode="json") for composition in cfg.compositions],
        "processing_server_id": processing_server_id,
        "extension_settings": cfg.settings.model_dump(mode="json")["extensions"],
        "check_runtime_prerequisites": True,
    }
    if processing_server_id == "local":
        return context
    servers = [
        ProcessingServer.model_validate(item)
        for item in cfg.settings.core.get(PROCESSING_SERVERS_KEY, [])
    ]
    server = next((item for item in servers if item.id == processing_server_id), None)
    if server is None:
        context["processing_server_error"] = "Unknown processing server"
        return context
    if server.kind != "http":
        context["processing_server_error"] = "Unsupported processing server kind"
        return context
    context["processing_server"] = server.model_dump(mode="json")
    transport = _http_processing_transport(server, timeout_s=5.0)
    try:
        context["processing_server_status"] = await transport.status()
    except Exception:
        context["processing_server_error"] = "Processing server diagnostics unavailable"
    finally:
        await _close_processing_transport(transport)
    return context


class PipelinePreviewFallbackSnapshotRequest(BaseModel):
    pipeline_name: str = ""
    node_id: str = ""
    source_id: str = ""


class PipelinePreviewFrameRequest(BaseModel):
    pipeline: Pipeline
    purpose: Literal["preview", "reference"] = "preview"
    fallback_snapshot: PipelinePreviewFallbackSnapshotRequest | None = None
    timeout_seconds: float = Field(default=12.0, ge=0.5, le=60.0)
    format: ImageStorageFormat = "png"
    jpeg_quality: int = Field(default=85, ge=1, le=100)


class FilterExpressionValidationMarker(BaseModel):
    start_line_number: int = 1
    start_column: int = 1
    end_line_number: int = 1
    end_column: int = 1


class FilterExpressionValidateRequest(BaseModel):
    expression: str = ""


class FilterExpressionValidateResponse(BaseModel):
    ok: bool
    normalized_expression: str = ""
    error: str | None = None
    marker: FilterExpressionValidationMarker | None = None


class PipelineDuplicateRequest(BaseModel):
    new_name: str = ""
    display_name: str = Field(default="", max_length=160)


class PipelineRuntimeStatusResponse(BaseModel):
    status: dict[str, Any] = Field(default_factory=dict)


class PipelineRuntimeGraphInfoResponse(BaseModel):
    graphs: list[dict[str, Any]] = Field(default_factory=list)
    status: dict[str, Any] = Field(default_factory=dict)
    execution_observations: dict[str, dict[str, Any] | None] = Field(default_factory=dict)


class PipelineStatsResponse(BaseModel):
    pipeline_name: str
    window_seconds: int = 0
    bucket_seconds: int = 0
    node_outputs: dict[str, int] = Field(default_factory=dict)
    updated_at: float = 0.0


class PipelineStorageLayerResponse(BaseModel):
    layer_key: str = ""
    layer_label: str = ""
    node_id: str = ""
    artifact_name: str = ""
    used_bytes: int = 0
    limit_bytes: int | None = None
    file_count: int = 0
    avg_file_bytes: int = 0
    oldest_at: float = 0.0
    newest_at: float = 0.0
    over_limit: bool = False


class PipelineStorageResponse(BaseModel):
    pipeline_name: str
    used_bytes: int = 0
    limit_bytes: int | None = None
    file_count: int = 0
    avg_file_bytes: int = 0
    oldest_at: float = 0.0
    newest_at: float = 0.0
    last_cleanup: float = 0.0
    over_limit: bool = False
    free_bytes: int = 0
    min_free_bytes: int = 0
    layers: list[PipelineStorageLayerResponse] = Field(default_factory=list)


class PipelineTelemetryNumericPoint(BaseModel):
    bucket_start_s: float = 0.0
    count: int = 0
    min: float = 0.0
    max: float = 0.0
    avg: float = 0.0


class PipelineTelemetryNumericResponse(BaseModel):
    pipeline_name: str
    node_id: str
    metric_id: str
    window_seconds: int = 0
    bucket_seconds: int = 0
    histogram_min: float = 0.0
    histogram_max: float = 0.0
    histogram_bins: list[int] = Field(default_factory=list)
    points: list[PipelineTelemetryNumericPoint] = Field(default_factory=list)
    total_count: int = 0
    total_min: float = 0.0
    total_max: float = 0.0
    total_avg: float = 0.0
    updated_at: float = 0.0


class PipelineTelemetryImageMarker(BaseModel):
    pipeline_name: str | None = None
    ts: float = 0.0
    node_id: str = ""
    metric_id: str = ""
    rel_path: str = ""
    image_key: str | None = None
    confidence: float | None = None
    layer_label: str | None = None
    size_bytes: int | None = None
    event_id: str | None = None
    event_code: str | None = None
    tracking_id: str | None = None


class PipelineTelemetryImageMarkersResponse(BaseModel):
    pipeline_name: str
    markers: list[PipelineTelemetryImageMarker] = Field(default_factory=list)


class PipelineTelemetryAggregateNumericResponse(BaseModel):
    metric_id: str
    aggregation: str = "max"
    pipeline_count: int = 0
    series_count: int = 0
    window_seconds: int = 0
    bucket_seconds: int = 0
    histogram_min: float = 0.0
    histogram_max: float = 0.0
    histogram_bins: list[int] = Field(default_factory=list)
    points: list[PipelineTelemetryNumericPoint] = Field(default_factory=list)
    total_count: int = 0
    total_min: float = 0.0
    total_max: float = 0.0
    total_avg: float = 0.0
    updated_at: float = 0.0


class PipelinesTelemetryNumericOverviewResponse(BaseModel):
    aggregation: str = "max"
    series: list[PipelineTelemetryAggregateNumericResponse] = Field(default_factory=list)


class PipelinesTelemetryImageMarkersResponse(BaseModel):
    aggregation: str = "max"
    pipeline_count: int = 0
    markers: list[PipelineTelemetryImageMarker] = Field(default_factory=list)


class PipelineTemplateApplyCamerasRequest(BaseModel):
    template_pipeline_name: str
    camera_ids: list[str] = Field(default_factory=list)
    enabled: bool = False
    processing_server_id: str = "local"
    conflict: str = "skip"  # skip|replace|error
    dry_run: bool = False


class PipelineTemplateApplyCamerasResponse(BaseModel):
    dry_run: bool
    created: list[str] = Field(default_factory=list)
    updated: list[str] = Field(default_factory=list)
    skipped: list[dict[str, Any]] = Field(default_factory=list)


class AuthUserPublic(BaseModel):
    id: str
    username: str
    display_name: str
    role: Literal["owner", "admin", "member", "guest", "service"]
    is_disabled: bool = False
    sessions: int = 0
    grants: list[dict[str, Any]] = Field(default_factory=list)
    created_at: float = 0.0
    updated_at: float = 0.0


class EditorAccess(BaseModel):
    composition: bool
    settings_panels: list[str]


class AuthStatusResponse(BaseModel):
    editor_access: EditorAccess | None = None
    suspended_activities: bool = False
    desktop_channel: Literal["preview"] | None = None
    mode: str
    requires_setup: bool
    authenticated: bool
    user: AuthUserPublic | None = None


class AuthSetupRequest(BaseModel):
    username: str
    password: str
    display_name: str = ""
    device_label: str = "browser"


class AuthLoginRequest(BaseModel):
    username: str
    password: str
    device_label: str = "browser"


class AuthLoginResponse(BaseModel):
    user: AuthUserPublic


class AuthPairStartRequest(BaseModel):
    device_label: str = "mobile"


class AuthPairStartResponse(BaseModel):
    code: str
    expires_at: float


class AuthPairCompleteRequest(BaseModel):
    code: str
    device_label: str = "mobile"


class HomeAssistantTokenCreateRequest(BaseModel):
    label: str = "Home Assistant"
    username: str = "home_assistant"
    display_name: str = "Home Assistant"
    ttl_seconds: int | None = None


class HomeAssistantTokenCreateResponse(BaseModel):
    token: str
    token_id: str
    token_type: str = "Bearer"
    user: AuthUserPublic
    expires_at: float | None = None


class AuthEmbedStartRequest(BaseModel):
    path: str = "/"
    ttl_seconds: int = 60


class AuthEmbedStartResponse(BaseModel):
    url: str
    expires_at: float


class AccessUsersResponse(BaseModel):
    users: list[AuthUserPublic] = Field(default_factory=list)
    grants_catalog: dict[str, list[str]] = Field(default_factory=dict)


class AccessOptionItem(BaseModel):
    id: str
    name: str


class AccessCompositionOptions(BaseModel):
    id: str
    name: str
    areas: list[AccessOptionItem] = Field(default_factory=list)


class AccessOptionsResponse(BaseModel):
    extensions: list[AccessOptionItem] = Field(default_factory=list)
    compositions: list[AccessCompositionOptions] = Field(default_factory=list)
    event_patterns: list[str] = Field(default_factory=list)


class AccessUserCreateRequest(BaseModel):
    username: str
    password: str
    role: Literal["owner", "admin", "member", "guest", "service"] = "member"
    display_name: str = ""


class AccessUserPatchRequest(BaseModel):
    display_name: str | None = None
    role: Literal["owner", "admin", "member", "guest", "service"] | None = None
    password: str | None = None
    is_disabled: bool | None = None


class AccessGrantUpsertRequest(BaseModel):
    action: str
    resource_type: str
    include: list[str] = Field(default_factory=list)
    exclude: list[str] = Field(default_factory=list)


class AccessSessionPublic(BaseModel):
    id: str
    device_label: str
    created_at: float
    last_used_at: float
    expires_at: float


class AccessSessionsResponse(BaseModel):
    sessions: list[AccessSessionPublic] = Field(default_factory=list)


class AccessServiceTokenPublic(BaseModel):
    id: str
    label: str
    created_at: float
    last_used_at: float
    expires_at: float | None = None


class AccessServiceTokensResponse(BaseModel):
    tokens: list[AccessServiceTokenPublic] = Field(default_factory=list)


def _guess_media_type(path: str) -> str:
    lower = path.lower()
    if lower.endswith(".glb"):
        return "model/gltf-binary"
    if lower.endswith(".gltf"):
        return "model/gltf+json"
    media_type, _ = mimetypes.guess_type(path)
    return media_type or "application/octet-stream"


def _build_preview_runtime_dependencies(
    request: Request,
    *,
    pipeline: Pipeline,
    collector: Callable[[Any, str, str], Awaitable[None] | None],
) -> PipelineRuntimeDependencies:
    orchestrator = getattr(request.app.state, "pipelines_orchestrator", None)
    if orchestrator is not None and hasattr(orchestrator, "_build_runtime_dependencies"):
        deps = orchestrator._build_runtime_dependencies(origin_inbox=None, pipelines=[pipeline])
    else:
        config_store: ConfigStore = request.app.state.config_store
        deps = PipelineRuntimeDependencies(
            config_store=config_store,
            services=getattr(request.app.state, "services", None),
            files_dir=config_store.paths.files_dir,
            pipeline_stats_store=getattr(request.app.state, "pipeline_stats_store", None),
            pipeline_telemetry_store=getattr(request.app.state, "pipeline_telemetry_store", None),
            pipeline_storage_manager=getattr(request.app.state, "pipeline_storage_manager", None),
            execution_scheduler=ExecutionScheduler(),
        )
    deps.preview_packet_collector = collector
    return deps


def _pipeline_preview_fallback_response(
    request: Request,
    fallback: PipelinePreviewFallbackSnapshotRequest | None,
) -> Response | None:
    if fallback is None:
        return None

    pipeline_name = str(fallback.pipeline_name or "").strip()
    node_id = str(fallback.node_id or "").strip()
    source_id = str(fallback.source_id or "").strip()
    if not pipeline_name or not node_id or not source_id:
        return None

    config_store: ConfigStore = request.app.state.config_store
    base_dir = config_store.paths.files_dir.resolve()
    rel_path = build_step_input_snapshot_rel_path(
        pipeline_name=pipeline_name,
        node_id=node_id,
        source_id=source_id,
        filename="input.png",
    )
    candidate = (base_dir / rel_path).resolve()
    if not candidate.is_relative_to(base_dir):
        return None
    if not candidate.is_file():
        return None

    return FileResponse(
        path=candidate,
        media_type=_guess_media_type(candidate.name),
        headers={
            "Cache-Control": "no-store",
            "X-Toposync-Pipeline-Preview-Mode": "fallback_snapshot",
        },
    )


_SAFE_DIR_RE = re.compile(r"^[a-zA-Z0-9][a-zA-Z0-9._-]{0,63}$")


def _safe_dir_id(value: str | None) -> str:
    if not value:
        return uuid.uuid4().hex[:12]
    if not _SAFE_DIR_RE.match(value):
        raise HTTPException(status_code=400, detail="Invalid dir")
    return value


def _safe_filename(value: str | None, *, fallback: str) -> str:
    name = (value or "").strip()
    name = os.path.basename(name).replace("\x00", "")
    if name in {"", ".", ".."}:
        return fallback
    return name[:255]


def _resolve_frontend_dir() -> Path | None:
    if os.getenv("TOPOSYNC_NO_FRONTEND"):
        return None

    override = os.getenv("TOPOSYNC_FRONTEND_DIR")
    if override:
        candidate = Path(override).expanduser().resolve()
        if (candidate / "index.html").is_file():
            return candidate
        return None

    candidate = (Path.cwd() / "frontend" / "dist").resolve()
    if (candidate / "index.html").is_file():
        return candidate

    candidate = (Path(__file__).resolve().parent / "_frontend" / "dist").resolve()
    if (candidate / "index.html").is_file():
        return candidate
    return None


def _normalize_public_base_path(value: str | None) -> str:
    text = str(value or "").strip()
    if not text:
        return "/"
    if not text.startswith("/"):
        text = "/" + text
    text = text.rstrip("/")
    return text or "/"


def _public_base_path_for_request(request: Request) -> str:
    return _normalize_public_base_path(request.headers.get("x-ingress-path"))


_FRONTEND_INDEX_ASSET_RE = re.compile(
    r'(?P<prefix>\s(?:src|href)=["\'])(?P<url>[^"\']+)(?P<suffix>["\'])'
)


def _prefix_frontend_index_assets(html: str, base_path: str) -> str:
    def join_public_path(path: str) -> str:
        asset_path = path.lstrip("/")
        if base_path == "/":
            return f"/{asset_path}"
        return f"{base_path}/{asset_path}"

    def replace(match: re.Match[str]) -> str:
        url = match.group("url")
        lowered = url.lower()
        if (
            not url
            or url.startswith(("#", "//"))
            or lowered.startswith(("data:", "blob:", "mailto:", "tel:"))
            or re.match(r"^[a-z][a-z0-9+.-]*:", url, flags=re.IGNORECASE)
            or url == base_path
            or url.startswith(f"{base_path}/")
        ):
            return match.group(0)
        if url.startswith("/"):
            prefixed = url if base_path == "/" else f"{base_path}{url}"
        elif url.startswith("./"):
            prefixed = join_public_path(url[2:])
        else:
            prefixed = join_public_path(url)
        return f"{match.group('prefix')}{prefixed}{match.group('suffix')}"

    return _FRONTEND_INDEX_ASSET_RE.sub(replace, html)


def _render_frontend_index(index_path: Path, request: Request) -> HTMLResponse:
    base_path = _public_base_path_for_request(request)
    html = index_path.read_text(encoding="utf-8")
    runtime_script = (
        "<script>"
        f"window.__TOPOSYNC_PUBLIC_BASE_PATH__={json.dumps(base_path, ensure_ascii=False)};"
        "</script>"
    )
    html = _prefix_frontend_index_assets(html, base_path)
    if "<head>" in html:
        html = html.replace("<head>", f"<head>{runtime_script}", 1)
    else:
        html = runtime_script + html
    return HTMLResponse(html, headers={"Cache-Control": "no-store"})


@asynccontextmanager
async def _lifespan(app: FastAPI):
    store = DeviceStore()
    bus = EventBus()
    services = ServiceRegistry()
    operator_registry = OperatorRegistry()
    register_builtin_operators(operator_registry)
    register_core_package_elements(services)
    pipeline_compiler = PipelineGraphCompiler(operator_registry)
    config_store = ConfigStore(paths=UserDataPaths.resolve())
    await config_store.load()
    register_extension_services(services, config_store, operator_registry)
    auth = AuthRuntime(data_dir=config_store.paths.data_dir)
    logger.info(
        "Using data dir=%s config=%s files=%s",
        config_store.paths.data_dir,
        config_store.paths.config_path,
        config_store.paths.files_dir,
    )

    notifications = NotificationsRuntime(data_dir=config_store.paths.data_dir)
    await notifications.expire_occurrences()
    await asyncio.to_thread(notifications.occurrences.recover)
    services.register("notifications.upsert", notifications.upsert)
    services.register("occurrences.get", notifications.get_occurrence)
    services.register("occurrences.record", notifications.record_occurrence)
    services.register("occurrences.capture", notifications.capture_occurrence)
    services.register("occurrences.capture_failed", notifications.capture_failed)
    services.register("occurrences.register_recorder", notifications.register_occurrence_recorder)
    services.register("occurrences.unregister_recorder", notifications.unregister_occurrence_recorder)
    services.register("occurrences.enrich", notifications.enrich_occurrence)
    services.register("occurrences.enrichment_allowed", notifications.enrichment_allowed)

    async def _notifications_list_service(
        *,
        before: int | None = None,
        limit: int = 50,
        priorities: list[str] | tuple[str, ...] | None = None,
        types: list[str] | tuple[str, ...] | None = None,
        query: str | None = None,
        data_filter: dict[str, str] | None = None,
        created_after: float | None = None,
        created_before: float | None = None,
        include_silent: bool = False,
    ) -> dict[str, Any]:
        items, next_cursor = await notifications.list(
            before=before,
            limit=limit,
            priorities=priorities,
            types=types,
            query=query,
            data_filter=data_filter,
            created_after=created_after,
            created_before=created_before,
            include_silent=include_silent,
        )
        return {"notifications": items, "next_cursor": next_cursor}

    services.register("notifications.list", _notifications_list_service)
    try:
        closed = await notifications.close_open_pipeline_notifications(reason="runtime_restart")
        if closed:
            logger.info("Closed %s stale pipeline notifications (reason=runtime_restart)", closed)
    except Exception as exc:  # noqa: BLE001
        logger.warning("Failed to close stale pipeline notifications on startup: %s", exc)

    services.register("devices.get_state", store.get_state)
    services.register("devices.set_state", store.set_state)
    services.register("devices.toggle", store.toggle)
    app.state._toposync_extension_shutdown_callbacks = []

    async def _default_device_action(payload: dict[str, Any]) -> dict[str, Any]:
        device_id = str(payload.get("device_id", ""))
        action = str(payload.get("action", ""))
        if not device_id:
            raise HTTPException(status_code=400, detail="payload.device_id is required")
        if action != "toggle":
            raise HTTPException(
                status_code=400, detail="Only action=toggle is supported in the base runtime"
            )
        state = await services.call("devices.toggle", device_id=device_id)
        return {"device_id": device_id, "state": state}

    bus.set_default_handler("device.action_requested", _default_device_action)

    app.state.store = store
    app.state.bus = bus
    app.state.services = services
    app.state.config_store = config_store
    app.state.auth = auth
    app.state.notifications = notifications
    app.state.notification_read_limiters = {
        "list": _RequestConcurrencyLimiter(
            NOTIFICATIONS_LIST_READ_CONCURRENCY,
            prefer_latest=True,
        ),
        "count": _RequestConcurrencyLimiter(NOTIFICATIONS_COUNT_READ_CONCURRENCY),
        "detail": _RequestConcurrencyLimiter(
            NOTIFICATIONS_DETAIL_READ_CONCURRENCY,
            prefer_latest=True,
        ),
    }
    app.state.pipeline_telemetry_read_limiters = {
        "aggregate_numeric": _RequestConcurrencyLimiter(
            PIPELINE_TELEMETRY_AGGREGATE_NUMERIC_READ_CONCURRENCY,
            prefer_latest=True,
        ),
        "aggregate_image_markers": _RequestConcurrencyLimiter(
            PIPELINE_TELEMETRY_AGGREGATE_IMAGE_MARKERS_READ_CONCURRENCY,
            prefer_latest=True,
        ),
        "pipeline_numeric": _RequestConcurrencyLimiter(
            PIPELINE_TELEMETRY_NUMERIC_READ_CONCURRENCY,
            prefer_latest=True,
        ),
        "pipeline_image_markers": _RequestConcurrencyLimiter(
            PIPELINE_TELEMETRY_IMAGE_MARKERS_READ_CONCURRENCY,
            prefer_latest=True,
        ),
    }
    app.state.capture_receipts = CaptureReceipts()
    app.state.pipeline_preview_frame_limiter = _RequestConcurrencyLimiter(
        PIPELINE_PREVIEW_FRAME_CONCURRENCY,
        prefer_latest=True,
    )
    app.state.pipeline_compile_limiter = _RequestConcurrencyLimiter(
        PIPELINE_COMPILE_CONCURRENCY,
        prefer_latest=True,
    )
    app.state.processing_server_status_limiter = _RequestConcurrencyLimiter(
        PROCESSING_SERVER_STATUS_CONCURRENCY,
        prefer_latest=True,
    )
    app.state.pipeline_operator_registry = operator_registry
    app.state.pipeline_graph_compiler = pipeline_compiler
    pipeline_stats_store = PipelineStatsStore()
    app.state.pipeline_stats_store = pipeline_stats_store
    app.state.pipeline_inspection = PipelineInspectionStore()
    def authorize_result(user_id: str, key: str, purpose: str) -> bool:
        entry = app.state.pipeline_demands.outputs.get(key)
        info = entry[0].graph.get("meta", {}).get("automatic", {}) if entry else {}
        if not automatic_policy.AUTOMATIC_AVAILABLE and (
            purpose == "automatic" or info.get("intent_id") or info.get("managed")
            or (not entry and key.startswith("automatic."))
        ):
            return False
        if user_id == "bypass" and auth.mode == "bypass":
            return True
        agent_id = auth.store.active_agent_for_user(user_id)
        scopes = frozenset()
        principal = auth.automatic_ingress_principal(user_id)
        if principal is not None:
            # Only retry managed work bound to this trusted ingress owner.
            controller = getattr(app.state, "automatic", None)
            if (purpose != "automatic" or not info.get("managed") or controller is None
                    or controller.state.managed_owner_id != user_id):
                return False
        else:
            if agent_id:
                grant = auth.store.get_grant(user_id, AGENT_ACTION, AGENT_RESOURCE)
                scopes = frozenset(grant.include) if grant and not grant.exclude else frozenset()
                if not {"v2", "images"} <= scopes or auth.mode not in {"enforced", "hybrid"}:
                    return False
            user = auth.store.get_user_by_id(user_id, include_agent=bool(agent_id))
            if user is None or user.is_disabled:
                return False
            principal = auth._principal_from_user(user)
        if purpose == "inspection" and principal.role != "owner" and not agent_id:
            return False
        context = AuthContext(principal=principal, mode=auth.mode, requires_setup=False,
                              agent_token=bool(agent_id), agent_id=agent_id, agent_scopes=scopes)
        if info.get("managed"):
            if not info.get("sources") or (purpose == "automatic" and principal.role != "owner"):
                return False
            # Managed observations inherit access to the underlying physical space.
            # Check again on every delivery, including manual consumers of this result.
            try:
                if info.get("composition_id"):
                    auth.authorize(context=context, action="core:compositions:read")
                for source in info["sources"]:
                    auth.authorize(context=context, action="core:camera:read",
                                   resource_type="core:camera", resource_selector=source["camera_id"])
            except HTTPException as error:
                if error.status_code in (401, 403):
                    return False
                raise
        purposes = ("read", "manual", "automatic", "player", "publication", "inspection") if purpose == "catalog" else (purpose,)
        for selected in purposes:
            if selected == "automatic" and not automatic_policy.AUTOMATIC_AVAILABLE:
                continue
            try:
                auth.authorize(context=context,
                               action=f"core:pipeline_results:{selected}", resource_type="core:pipeline_result", resource_selector=key)
                return True
            except HTTPException as error:
                if error.status_code not in (401, 403):
                    raise
        return False

    app.state.pipeline_demands = ResourceDemandRegistry(authorize_result, compiler=pipeline_compiler,
        revocations_path=config_store.paths.data_dir / "pipeline-result-revocations.json")
    app.state.pipeline_inspection.demand_registry = app.state.pipeline_demands
    def invalidate_inspection(demand) -> None:
        for token, session in list(app.state.pipeline_inspection.sessions.items()):
            producer = app.state.pipeline_demands.outputs.get(demand.request.result_key)
            if demand.id in session.demand_ids or (demand.reason == "incompatible_result_revision"
                    and session.owner == demand.owner and producer is not None and session.pipeline == producer[0].name):
                app.state.pipeline_inspection.close(token)
    app.state.pipeline_demands.invalidated = invalidate_inspection
    pipeline_telemetry_store = create_default_pipeline_telemetry_store()
    app.state.pipeline_telemetry_store = pipeline_telemetry_store
    pipeline_telemetry_checkpoint = create_default_pipeline_telemetry_disk_checkpoint(
        pipeline_telemetry_store,
        data_dir=config_store.paths.data_dir,
    )
    app.state.pipeline_telemetry_checkpoint = pipeline_telemetry_checkpoint
    if pipeline_telemetry_checkpoint is not None:
        try:
            await pipeline_telemetry_checkpoint.load()
        except Exception as exc:  # noqa: BLE001
            logger.warning("Failed to load telemetry checkpoint: %s", exc)
        try:
            pipeline_telemetry_checkpoint.start()
        except Exception as exc:  # noqa: BLE001
            logger.warning("Failed to start telemetry checkpoint loop: %s", exc)

    pipeline_storage_manager = PipelineStorageManager(
        data_dir=config_store.paths.data_dir,
        files_dir=config_store.paths.files_dir,
        settings=storage_settings_from_core_settings(await config_store.get_settings()),
    )
    app.state.pipeline_storage_manager = pipeline_storage_manager
    from .runtime.notifications.activity_media import ActivityMediaStore
    notifications.activity_media = ActivityMediaStore(pipeline_storage_manager)
    await asyncio.to_thread(notifications.activity_media.maintain)

    def _env_int(name: str, default: int) -> int:
        raw = str(os.getenv(name) or "").strip()
        if not raw:
            return int(default)
        try:
            return int(raw)
        except Exception:
            return int(default)

    artifact_max_bytes_per_packet = _env_int(
        "TOPOSYNC_ARTIFACT_MAX_BYTES_PER_PACKET", 128 * 1024 * 1024
    )
    artifact_max_total_bytes_per_pipeline = _env_int(
        "TOPOSYNC_ARTIFACT_MAX_TOTAL_BYTES_PER_PIPELINE", 512 * 1024 * 1024
    )
    artifact_max_total_bytes_global = _env_int(
        "TOPOSYNC_ARTIFACT_MAX_TOTAL_BYTES_GLOBAL", 1024 * 1024 * 1024
    )
    artifact_global_counter = (
        ArtifactMemoryCounter(limit_bytes=artifact_max_total_bytes_global)
        if artifact_max_total_bytes_global > 0
        else None
    )

    if str(os.getenv("TOPOSYNC_EXTENSION_AUTO_INSTALL_ON_STARTUP", "1") or "1").strip() != "0":
        try:
            install_results = await ensure_desired_extensions_installed(config_store)
            failed = [item for item in install_results if not item.ok]
            if failed:
                logger.warning(
                    "Failed to restore %s managed extension package(s) on startup.", len(failed)
                )
        except Exception as exc:  # noqa: BLE001
            logger.warning("Failed to restore managed extension packages on startup: %s", exc)

    disabled_extension_ids = disabled_extension_ids_from_settings(await config_store.get_settings())
    ext_manager = ExtensionManager(
        group="toposync.extensions",
        disabled_extension_ids=disabled_extension_ids,
    )
    core_routes = {id(route) for route in app.routes}
    await ext_manager.load(app=app, bus=bus, services=services)
    app.state.extensions = ext_manager
    app.state.api_catalog = build_catalog(app, core_routes)
    app.openapi_schema = None

    async def check_compiled_activation(
        compiled: CompiledPipeline,
        processing_server_id: str,
        config: AppConfig,
        contexts: dict[str, dict[str, Any]],
    ) -> None:
        if processing_server_id not in contexts:
            contexts[processing_server_id] = await _build_pipeline_diagnostics_context(
                config_store, processing_server_id=processing_server_id, config=config
            )
        alerts = await asyncio.to_thread(
            analyze_compiled_pipeline, pipeline=compiled, registry=operator_registry,
            context=contexts[processing_server_id],
        )
        blocking = [alert for alert in alerts if alert.severity == "error"
                    or alert.code == "operator_diagnostics_failed"]
        if blocking:
            raise PipelineActivationError(blocking, processing_server_id)

    async def validate_pipeline_activation(pipeline: Pipeline, config: AppConfig) -> None:
        try:
            automatic = getattr(app.state, "automatic", None)
            available = [*config.pipelines, *automatic.managed_pipelines] if automatic else config.pipelines
            catalog = [item for item in available if item.name != pipeline.name] + [pipeline]
            if automatic_policy.suspended_graph(pipeline.graph, automatic_policy.result_producers(catalog)):
                raise PipelineValidationError("automatic_source_unavailable")
            compiled = pipeline_compiler.compile_many([pipeline], catalog=catalog).pipelines[0]
            bound_node = None
            if pipeline.graph.get("meta", {}).get("result_consumer"):
                try:
                    _, bound_node = app.state.pipeline_demands.validate_flow(pipeline)
                except (ValueError, PermissionError) as error:
                    raise PipelineValidationError("Manual result binding is unavailable") from error
            if any(operator_registry.get(node.operator_id).runtime_factory is None
                   and not (node.operator_id == "core.demand_required" and node.node_id == bound_node)
                   for node in compiled.nodes):
                raise PipelineValidationError("Reusable results require an explicit consumer demand")
            await check_compiled_activation(compiled, pipeline.processing_server_id, config, {})
        except GraphCompileError as exc:
            raise PipelineValidationError(str(exc)) from exc
        except HTTPException as exc:
            raise PipelineValidationError(str(exc.detail)) from exc

    config_store.register_pipeline_activation_validator(validate_pipeline_activation)

    async def preserve_notice_origins(rules, previous_owner):
        def migrate():
            # Local accounts may have changed roles since an older notice was written.
            owners = {previous_owner, auth.bypass_principal.user_id, *(user.id for user in auth.store.list_users())}
            notifications.store.backfill_automatic_rules(rules, owners - {""})

        await asyncio.to_thread(migrate)

    automatic = AutomaticController(
        store=config_store, services=services, operators=operator_registry,
        demands=app.state.pipeline_demands, compiler=pipeline_compiler,
        check_compiled_activation=check_compiled_activation,
        preserve_notice_origins=preserve_notice_origins,
    )
    await automatic.prepare_config(await config_store.get_config())
    app.state.automatic = automatic
    orchestrator = PipelinesOrchestrator(
        can_share_settings=ext_manager.can_share_settings,
        shareable_extension_ids=ext_manager.shareable_extension_ids,
        config_store=config_store,
        operator_registry=operator_registry,
        compiler=pipeline_compiler,
        notifications=notifications,
        files_dir=config_store.paths.files_dir,
        poll_interval_s=1.0,
        automatic_controller=automatic,
        runtime_dependencies=PipelineRuntimeDependencies(
            inspection_store=app.state.pipeline_inspection,
            demand_registry=app.state.pipeline_demands,
            services=services,
            pipeline_stats_store=pipeline_stats_store,
            pipeline_telemetry_store=pipeline_telemetry_store,
            pipeline_storage_manager=pipeline_storage_manager,
            pipeline_snapshot_store=PipelineStepSnapshotStore(
                files_dir=config_store.paths.files_dir
            ),
            execution_scheduler=ExecutionScheduler(),
            artifact_max_bytes_per_packet=artifact_max_bytes_per_packet,
            artifact_max_total_bytes_per_pipeline=artifact_max_total_bytes_per_pipeline,
            artifact_global_counter=artifact_global_counter,
        ),
    )
    automatic.revoke = orchestrator._prune_revoked_local_demands
    orchestrator.start()
    app.state.pipelines_orchestrator = orchestrator

    # Serve the built frontend *after* extensions register their API routes.
    #
    # Extensions register routes during startup (lifespan). If we mount StaticFiles on "/"
    # before that, the mount matches every request and "shadows" routes added later,
    # causing extension APIs (e.g. /api/cameras/*) to return 404 even though the extension
    # is loaded.
    frontend_dir = getattr(app.state, "frontend_dir", None)
    if frontend_dir:
        app.mount("/", StaticFiles(directory=str(frontend_dir), html=False), name="frontend")

    retention_task = asyncio.create_task(notifications.maintain_occurrences(), name="occurrence-retention")
    try:
        yield
    finally:
        retention_task.cancel()
        await asyncio.gather(retention_task, return_exceptions=True)
        for token in list(app.state.pipeline_inspection.sessions):
            app.state.pipeline_inspection.close(token)
        for identifier in list(app.state.pipeline_demands.demands):
            app.state.pipeline_demands.release(identifier, "application_stopped")
        try:
            await orchestrator.stop()
        except Exception:
            pass
        try:
            await run_extension_shutdown_callbacks(app)
        except Exception:
            pass
        if pipeline_telemetry_checkpoint is not None:
            try:
                await pipeline_telemetry_checkpoint.close()
            except Exception:
                pass
        try:
            pipeline_storage_manager.close()
        except Exception:
            pass


class _NotificationStreamingResponse(StreamingResponse):
    async def stream_response(self, send: Send) -> None:
        shutdown = getattr(self, "shutdown", None)
        if shutdown is None:
            await super().stream_response(send)
            return
        stream = asyncio.create_task(super().stream_response(send))
        stopping = asyncio.create_task(shutdown.wait())
        try:
            done, _ = await asyncio.wait((stream, stopping), return_when=asyncio.FIRST_COMPLETED)
            if stream in done:
                await stream
            else:
                stream.cancel()
                with suppress(asyncio.CancelledError):
                    await stream
                await send({"type": "http.response.body", "body": b"", "more_body": False})
        finally:
            stream.cancel()
            stopping.cancel()
            await asyncio.gather(stream, stopping, return_exceptions=True)

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        self.shutdown = scope.get("state", {}).get("toposync_shutdown")
        try:
            await super().__call__(scope, receive, send)
        finally:
            # Sending can fail while the generator is suspended at a yield.
            # Release its subscription before returning, not at garbage collection.
            close = getattr(self.body_iterator, "aclose", None)
            if callable(close):
                await close()


def create_app() -> FastAPI:
    app = FastAPI(title="Toposync", version=__version__, lifespan=_lifespan)

    install_config_error_handler(app)
    install_agent_routes(app)
    install_preview(app, _require)
    install_catalog_routes(app)

    @app.exception_handler(GraphCompileError)
    @app.exception_handler(PipelineValidationError)
    async def pipeline_validation_error(_request: Request, exc: PipelineValidationError | GraphCompileError):
        content: dict[str, Any] = {"detail": str(exc)}
        compilation = exc if isinstance(exc, GraphCompileError) else exc.__cause__
        if isinstance(compilation, GraphCompileError) and compilation.validation_errors:
            content["validation_errors"] = compilation.validation_errors
        return JSONResponse(status_code=400, content=content)

    def _inspection_owner(request: Request) -> str:
        _require(request, action="core:pipelines:read")
        principal = _auth_context(request).principal
        # Inspection may contain pixels; narrower source policies need their own projection.
        if principal is None or (principal.role != "owner" and "images" not in _auth_context(request).agent_scopes):
            raise HTTPException(status_code=403, detail="inspection_owner_required")
        return principal.user_id

    install_inspection_routes(app, _inspection_owner)

    def _result_principal(request: Request) -> str:
        return request.app.state.auth.require_authenticated(_auth_context(request)).user_id

    install_demand_routes(app, _result_principal, lambda request: _require(request, action="core:access:manage"))

    async def bind_automatic_owner(request: Request, owner: str) -> None:
        controller = request.app.state.automatic
        if not controller.available or not controller.state.awaiting_initial_owner:
            return
        try:
            async with request.app.state.pipelines_orchestrator._reconcile_lock:
                if controller.state.awaiting_initial_owner:
                    await controller.store.bind_initial_automatic_owner(owner)
                    await controller.prepare_config(await controller.store.get_config())
        except ConfigUnavailableError:
            # Setup already committed the account. Retry on the next authenticated request.
            logger.warning("Automatic owner binding pending configuration recovery")

    def _automatic_owner(request: Request, *, camera_id: str | None = None) -> str:
        _inspection_owner(request)
        if request.method != "GET":
            _require(request, action="core:pipelines:write")
        if camera_id is not None:
            _require(request, action="core:camera:read", resource_type="core:camera", resource_selector=camera_id)
        principal = _auth_context(request).principal
        return request.app.state.auth.automatic_owner_id(principal)

    install_automatic_routes(app, _automatic_owner)

    async def _refresh_result_access(request: Request, user_id: str) -> None:
        registry = request.app.state.pipeline_demands
        registry.expire()
        request.app.state.pipeline_inspection.close_owner(user_id)
        await request.app.state.pipelines_orchestrator._reconcile()

    def _validate_client_pipeline(request: Request, pipeline: Pipeline) -> None:
        if pipeline.name.startswith("demand_") or any(
            str(node.get("operator", "")).startswith("core.demand_")
            or "result_origin" in node.get("state", {})
            or (node.get("operator") == "core.result_input" and node.get("config", {}).get("demand_id") is not None)
            for node in pipeline.graph.get("nodes", [])
        ):
            raise HTTPException(400, "Consumer bindings are managed by the result demand API")
        if pipeline.graph.get("meta", {}).get("outputs"):
            _inspection_owner(request)

    def _require_extension_settings_authorization(
        request: Request,
        *,
        extension_id: str,
        current_settings: Any,
        proposed_settings: Any,
    ) -> None:
        extension_manager = getattr(request.app.state, "extensions", None)
        if not isinstance(extension_manager, ExtensionManager):
            return
        try:
            requirements = extension_manager.settings_authorization_requirements(
                extension_id,
                current_settings=current_settings,
                proposed_settings=proposed_settings,
            )
        except RuntimeError as exc:
            logger.error("Extension settings authorization failed: %s", exc)
            raise HTTPException(
                status_code=500,
                detail="Extension settings authorization could not be evaluated",
            ) from exc
        for requirement in requirements:
            _require(
                request,
                action=requirement.action,
                resource_type=requirement.resource_type,
                resource_selector=requirement.resource_selector,
            )

    def _processing_install_requested_by(request: Request) -> dict[str, Any]:
        principal = _auth_context(request).principal
        if principal is None:
            return {}
        return {
            "user_id": str(principal.user_id or "").strip(),
            "username": str(principal.username or "").strip(),
            "display_name": str(principal.display_name or "").strip(),
            "role": str(principal.role or "").strip(),
            "bypass": bool(principal.bypass),
        }

    @app.middleware("http")
    async def auth_and_extension_guard(
        request: Request,
        call_next: Callable[[Request], Awaitable[Response]],
    ) -> Response:
        auth: AuthRuntime | None = getattr(request.app.state, "auth", None)
        if auth is None:
            return await call_next(request)

        context = auth.resolve_request(request)
        request.state.auth_context = context

        path = get_route_path(request.scope)
        is_api = path.startswith("/api/")
        is_auth_api = path.startswith("/api/auth/")
        is_public_api = auth.is_public_route(path)
        is_setup_api = path == "/api/auth/setup"
        is_protected_file_route = path.startswith("/files/")
        is_protected_extension_asset = path.startswith("/extensions/")

        if auth.ingress_network_guard_enabled() and path != "/api/health":
            if not auth.is_trusted_ingress_request(request):
                return JSONResponse(
                    status_code=403,
                    content={"detail": "Ingress access is restricted to Home Assistant"},
                )

        principal = context.principal
        agent = principal is not None and principal.is_agent
        if context.agent_token and (principal is None or not agent or principal.role != "service"):
            return JSONResponse(
                status_code=401,
                content={"detail": "Invalid agent token"},
                headers={"WWW-Authenticate": "Bearer", "Cache-Control": "private, no-store"},
            )
        if path in {"/docs", "/redoc", "/openapi.json", "/docs/oauth2-redirect"}:
            if principal is None or principal.bypass or principal.role not in {"owner", "admin"}:
                return JSONResponse(
                    status_code=403 if principal else 401,
                    content={"detail": "Administrator required"},
                )
        if path == CATALOG_PATH or path.startswith(CATALOG_PATH + "/"):
            if principal is None or principal.bypass:
                return JSONResponse(
                    status_code=401,
                    content={"detail": "Authentication required"},
                    headers={"WWW-Authenticate": "Bearer", "Cache-Control": "private, no-store"},
                )

        if auth.mode != "bypass":
            if context.requires_setup and (
                is_api or is_protected_file_route or is_protected_extension_asset
            ):
                setup_allowed = is_setup_api and request.method == "POST"
                status_allowed = path == "/api/auth/status"
                health_allowed = path == "/api/health"
                if not (setup_allowed or status_allowed or health_allowed):
                    return JSONResponse(
                        status_code=503, content={"detail": "Auth setup is required"}
                    )
            if (is_api or is_protected_file_route or is_protected_extension_asset) and not (
                is_public_api or is_auth_api or is_setup_api
            ):
                if context.principal is None:
                    return JSONResponse(
                        status_code=401, content={"detail": "Authentication required"}
                    )

            try:
                if agent:
                    authorize_agent_request(request)
                elif is_api and not is_public_api:
                    manager: ExtensionManager | None = getattr(
                        request.app.state, "extensions", None
                    )
                    auth_route = manager.auth_route_for(path) if manager else None
                    if auth_route:
                        auth.authorize(
                            context=context,
                            action=auth_route.action,
                            resource_type=auth_route.resource_type,
                            resource_selector=auth_route.extension_id,
                        )
            except HTTPException as exc:
                if context.agent_scopes:
                    logger.info("kit=%s operation=%s status=%s", context.agent_id,
                                getattr(request.state, "agent_operation", "unavailable"), exc.status_code)
                return JSONResponse(status_code=exc.status_code, content={"detail": exc.detail})

        if (is_api and principal and principal.role == "owner" and not agent and request.app.state.automatic.available
                and path != "/api/health" and request.app.state.automatic.state.awaiting_initial_owner):
            auth.authorize(context=context, action="core:pipelines:read")
            auth.authorize(context=context, action="core:pipelines:write")
            await bind_automatic_owner(request, auth.automatic_owner_id(principal))

        response = await call_next(request)
        if context.agent_scopes:
            response = await protect_agent_response(request, response, context)
        if agent or path.startswith(("/api/access/agents", CATALOG_PATH, "/openapi.json")):
            response.headers["Cache-Control"] = "private, no-store"
        if path.startswith(("/api/notifications", "/api/ai/history", "/api/activity")):
            response.headers["Cache-Control"] = "private, no-store" + (", no-transform" if "no-transform" in response.headers.get("Cache-Control", "") else "")
        auth.apply_context_cookies(response, context, request=request)
        return response

    event_allowlist_raw = str(
        os.getenv(
            "TOPOSYNC_AUTH_EVENT_ALLOWLIST",
            "device.action_requested,home_assistant.primary_action_requested,home_assistant.service_call",
        )
        or ""
    )
    event_allowlist = [item.strip() for item in event_allowlist_raw.split(",") if item.strip()]

    def _event_is_allowed(event_name: str) -> bool:
        if not event_allowlist:
            return False
        name = str(event_name or "").strip()
        return any(fnmatch.fnmatchcase(name, pattern) for pattern in event_allowlist)

    @app.get("/api/health", openapi_extra=AGENT_READ, summary="Check that the API is responding")
    async def health() -> dict[str, str]:
        return {"status": "ok"}

    @app.get("/api/auth/ingress-proxy", status_code=204)
    async def ingress_proxy_auth(request: Request) -> Response:
        auth: AuthRuntime = request.app.state.auth
        if not auth.is_authenticated_ingress_proxy_request(request):
            raise HTTPException(status_code=403, detail="Authenticated ingress proxy required")
        return Response(status_code=204)

    def allowed(request: Request, action: str, **resource: str) -> bool:
        try:
            _require(request, action=action, **resource)
        except HTTPException as error:
            if error.status_code != 403:
                raise
            return False
        return True

    @app.get("/api/auth/status", response_model=AuthStatusResponse)
    async def auth_status(request: Request) -> AuthStatusResponse:
        auth: AuthRuntime = request.app.state.auth
        context = _auth_context(request)
        principal = context.principal
        user: AuthUserPublic | None = None
        if principal is not None and not principal.bypass:
            db_user = auth.store.get_user_by_id(principal.user_id)
            if db_user is not None:
                user = AuthUserPublic.model_validate(
                    auth.serialize_user(db_user, include_grants=True)
                )
        if principal is not None and principal.bypass:
            user = AuthUserPublic(
                id="bypass",
                username="bypass",
                display_name="Bypass",
                role="owner",
                sessions=0,
                grants=[],
                created_at=0.0,
                updated_at=0.0,
                is_disabled=False,
            )
        if (
            principal is not None
            and not principal.bypass
            and user is None
            and auth.mode in {"ingress", "hybrid"}
        ):
            user = AuthUserPublic.model_validate(auth.serialize_ingress_principal(principal))

        editor_access = None
        if principal is not None:
            editor_access = EditorAccess(
                composition=allowed(request, "core:compositions:write"),
                settings_panels=[
                    item["id"] for item in request.app.state.extensions.public_extensions()
                    if allowed(request, "core:settings:read") and allowed(
                        request, "core:extension:settings:write", resource_type="core:extension", resource_selector=item["id"]
                    )
                ],
            )
        return AuthStatusResponse(
            editor_access=editor_access,
            suspended_activities=bool(
                principal and principal.role == "owner"
                and request.app.state.automatic.suspended_activities(auth.automatic_owner_id(principal))
            ),
            desktop_channel=getattr(request.app.state, "desktop_channel", None),
            mode=auth.mode,
            requires_setup=context.requires_setup,
            authenticated=principal is not None,
            user=user,
        )

    @app.post("/api/auth/setup", response_model=AuthLoginResponse)
    async def auth_setup(request: Request, body: AuthSetupRequest) -> Response:  # noqa: ARG001
        auth: AuthRuntime = request.app.state.auth
        user = auth.setup_owner(
            username=body.username,
            display_name=body.display_name,
            password=body.password,
        )
        await bind_automatic_owner(request, user.id)
        _, access_token, refresh_token = auth.login(
            username=user.username,
            password=body.password,
            device_label=body.device_label,
        )
        payload = AuthLoginResponse(
            user=AuthUserPublic.model_validate(auth.serialize_user(user, include_grants=True))
        )
        response = JSONResponse(payload.model_dump(mode="json"))
        auth.apply_session_cookies(
            response, access_token=access_token, refresh_token=refresh_token, request=request
        )
        return response

    @app.post("/api/auth/login", response_model=AuthLoginResponse)
    async def auth_login(request: Request, body: AuthLoginRequest) -> Response:  # noqa: ARG001
        auth: AuthRuntime = request.app.state.auth
        principal, access_token, refresh_token = auth.login(
            username=body.username,
            password=body.password,
            device_label=body.device_label,
        )
        user = auth.store.get_user_by_id(principal.user_id)
        if user is None:
            raise HTTPException(status_code=401, detail="Invalid credentials")
        payload = AuthLoginResponse(
            user=AuthUserPublic.model_validate(auth.serialize_user(user, include_grants=True))
        )
        response = JSONResponse(payload.model_dump(mode="json"))
        auth.apply_session_cookies(
            response, access_token=access_token, refresh_token=refresh_token, request=request
        )
        return response

    @app.post("/api/auth/logout")
    async def auth_logout(request: Request) -> Response:
        auth: AuthRuntime = request.app.state.auth
        principal = _auth_context(request).principal
        owner = auth.logout(request.cookies.get(auth.refresh_cookie_name),
                            access_token=request.cookies.get(auth.access_cookie_name))
        if owner or principal is not None:
            request.app.state.pipeline_inspection.close_owner(owner or principal.user_id)
        response = JSONResponse({"ok": True})
        auth.clear_session_cookies(response)
        return response

    @app.post("/api/auth/pair/start", response_model=AuthPairStartResponse)
    async def auth_pair_start(
        request: Request, body: AuthPairStartRequest
    ) -> AuthPairStartResponse:
        _require(request, action="core:auth:pair")
        auth: AuthRuntime = request.app.state.auth
        principal = auth.require_authenticated(_auth_context(request))
        try:
            code, expires_at = auth.start_pairing(
                user_id=principal.user_id, device_label=body.device_label
            )
        except KeyError as exc:
            raise HTTPException(status_code=404, detail="Unknown local user") from exc
        except ValueError as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc
        return AuthPairStartResponse(code=code, expires_at=expires_at)

    @app.post("/api/auth/pair/complete", response_model=AuthLoginResponse)
    async def auth_pair_complete(request: Request, body: AuthPairCompleteRequest) -> Response:
        auth: AuthRuntime = request.app.state.auth
        principal, access_token, refresh_token = auth.complete_pairing(
            code=body.code,
            device_label=body.device_label,
        )
        user = auth.store.get_user_by_id(principal.user_id)
        if user is None:
            raise HTTPException(status_code=401, detail="Invalid pairing")
        payload = AuthLoginResponse(
            user=AuthUserPublic.model_validate(auth.serialize_user(user, include_grants=True))
        )
        response = JSONResponse(payload.model_dump(mode="json"))
        auth.apply_session_cookies(
            response, access_token=access_token, refresh_token=refresh_token, request=request
        )
        return response

    def _grant_home_assistant_embed_permissions(auth: AuthRuntime, user_id: str) -> None:
        global_actions = [
            "core:settings:read",
            "core:extensions:list",
            "core:compositions:read",
            "core:compositions:write",
            "core:files:read",
            "core:devices:read",
            "core:notifications:read",
            "core:notifications:stream",
            "core:pipelines:read",
            "core:pipelines:runtime:read",
            "core:processing_servers:read",
            "core:embed:start",
        ]
        for action in global_actions:
            auth.store.upsert_grant(
                user_id=user_id,
                action=action,
                resource_type="core:global",
                include=["*"],
                exclude=[],
            )
        auth.store.upsert_grant(
            user_id=user_id,
            action="core:extension:use",
            resource_type="core:extension",
            include=["*"],
            exclude=[],
        )

    @app.post(
        "/api/auth/home-assistant/token",
        response_model=HomeAssistantTokenCreateResponse,
    )
    async def auth_home_assistant_token(
        request: Request, body: HomeAssistantTokenCreateRequest
    ) -> HomeAssistantTokenCreateResponse:
        _require(request, action="core:access:manage")
        auth: AuthRuntime = request.app.state.auth
        try:
            user = auth.store.get_or_create_service_user(
                username=body.username,
                display_name=body.display_name,
            )
            _grant_home_assistant_embed_permissions(auth, user.id)
            token, token_info = auth.store.issue_service_token(
                user_id=user.id,
                label=body.label or "Home Assistant",
                ttl_s=body.ttl_seconds,
            )
        except ValueError as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc
        except KeyError as exc:
            raise HTTPException(status_code=404, detail=str(exc)) from exc
        refreshed_user = auth.store.get_user_by_id(user.id) or user
        return HomeAssistantTokenCreateResponse(
            token=token,
            token_id=token_info.id,
            user=AuthUserPublic.model_validate(
                auth.serialize_user(refreshed_user, include_grants=True)
            ),
            expires_at=token_info.expires_at,
        )

    @app.post("/api/auth/embed/start", response_model=AuthEmbedStartResponse)
    async def auth_embed_start(
        request: Request, body: AuthEmbedStartRequest
    ) -> AuthEmbedStartResponse:
        _require(request, action="core:embed:start")
        auth: AuthRuntime = request.app.state.auth
        principal = auth.require_authenticated(_auth_context(request))
        token, expires_at = auth.create_embed_token(
            user_id=principal.user_id,
            path=body.path,
            ttl_s=body.ttl_seconds,
        )
        base_path = _public_base_path_for_request(request).rstrip("/")
        complete_path = (
            f"{base_path}/api/auth/embed/complete" if base_path else "/api/auth/embed/complete"
        )
        return AuthEmbedStartResponse(
            url=f"{complete_path}?token={token}",
            expires_at=expires_at,
        )

    @app.get("/api/auth/embed/complete")
    async def auth_embed_complete(request: Request, token: str) -> Response:
        auth: AuthRuntime = request.app.state.auth
        user, path = auth.consume_embed_token(token)
        _principal, access_token, refresh_token = auth.issue_session_for_user(
            user_id=user.id,
            device_label="home-assistant-embed",
        )
        response = RedirectResponse(url=path, status_code=303)
        auth.apply_session_cookies(
            response, access_token=access_token, refresh_token=refresh_token, request=request
        )
        return response

    @app.get("/api/access/users", response_model=AccessUsersResponse)
    async def list_access_users(request: Request) -> AccessUsersResponse:
        _require(request, action="core:access:manage")
        auth: AuthRuntime = request.app.state.auth
        users = [
            AuthUserPublic.model_validate(auth.serialize_user(item, include_grants=True))
            for item in auth.store.list_users()
        ]
        return AccessUsersResponse(users=users, grants_catalog=auth.configurable_actions)

    @app.post("/api/access/users/{user_id}/pair/start", response_model=AuthPairStartResponse)
    async def start_access_user_pairing(
        request: Request, user_id: str, body: AuthPairStartRequest
    ) -> AuthPairStartResponse:
        _require(request, action="core:access:manage")
        auth: AuthRuntime = request.app.state.auth
        context = _auth_context(request)
        target = auth.store.get_user_by_id(user_id)
        if target is None:
            raise HTTPException(status_code=404, detail="Unknown user")
        if (
            context.principal is not None
            and context.principal.role != "owner"
            and target.role == "owner"
        ):
            raise HTTPException(status_code=403, detail="Only owners can pair owner accounts")
        try:
            code, expires_at = auth.start_pairing(user_id=target.id, device_label=body.device_label)
        except ValueError as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc
        return AuthPairStartResponse(code=code, expires_at=expires_at)

    @app.get("/api/access/users/{user_id}/sessions", response_model=AccessSessionsResponse)
    async def list_access_user_sessions(request: Request, user_id: str) -> AccessSessionsResponse:
        _require(request, action="core:access:manage")
        auth: AuthRuntime = request.app.state.auth
        context = _auth_context(request)
        target = auth.store.get_user_by_id(user_id)
        if target is None:
            raise HTTPException(status_code=404, detail="Unknown user")
        if (
            context.principal is not None
            and context.principal.role != "owner"
            and target.role == "owner"
        ):
            raise HTTPException(status_code=403, detail="Only owners can manage owner sessions")
        sessions = [
            AccessSessionPublic(
                id=item.id,
                device_label=item.device_label,
                created_at=item.created_at,
                last_used_at=item.last_used_at,
                expires_at=item.expires_at,
            )
            for item in auth.store.list_refresh_sessions(user_id)
        ]
        return AccessSessionsResponse(sessions=sessions)

    @app.delete("/api/access/users/{user_id}/sessions/{session_id}")
    async def revoke_access_user_session(
        request: Request, user_id: str, session_id: str
    ) -> dict[str, bool]:
        _require(request, action="core:access:manage")
        auth: AuthRuntime = request.app.state.auth
        context = _auth_context(request)
        target = auth.store.get_user_by_id(user_id)
        if target is None:
            raise HTTPException(status_code=404, detail="Unknown user")
        if (
            context.principal is not None
            and context.principal.role != "owner"
            and target.role == "owner"
        ):
            raise HTTPException(status_code=403, detail="Only owners can manage owner sessions")
        revoked = auth.store.revoke_refresh_session(token_id=session_id, user_id=user_id)
        if not revoked:
            raise HTTPException(status_code=404, detail="Unknown session")
        return {"ok": True}

    @app.get(
        "/api/access/users/{user_id}/service-tokens",
        response_model=AccessServiceTokensResponse,
    )
    async def list_access_user_service_tokens(
        request: Request, user_id: str
    ) -> AccessServiceTokensResponse:
        _require(request, action="core:access:manage")
        auth: AuthRuntime = request.app.state.auth
        context = _auth_context(request)
        target = auth.store.get_user_by_id(user_id)
        if target is None:
            raise HTTPException(status_code=404, detail="Unknown user")
        if (
            context.principal is not None
            and context.principal.role != "owner"
            and target.role == "owner"
        ):
            raise HTTPException(status_code=403, detail="Only owners can manage owner tokens")
        return AccessServiceTokensResponse(
            tokens=[
                AccessServiceTokenPublic(
                    id=item.id,
                    label=item.label,
                    created_at=item.created_at,
                    last_used_at=item.last_used_at,
                    expires_at=item.expires_at,
                )
                for item in auth.store.list_service_tokens(user_id)
            ]
        )

    @app.delete("/api/access/users/{user_id}/service-tokens/{token_id}")
    async def revoke_access_user_service_token(
        request: Request, user_id: str, token_id: str
    ) -> dict[str, bool]:
        _require(request, action="core:access:manage")
        auth: AuthRuntime = request.app.state.auth
        context = _auth_context(request)
        target = auth.store.get_user_by_id(user_id)
        if target is None:
            raise HTTPException(status_code=404, detail="Unknown user")
        if (
            context.principal is not None
            and context.principal.role != "owner"
            and target.role == "owner"
        ):
            raise HTTPException(status_code=403, detail="Only owners can manage owner tokens")
        revoked = auth.store.revoke_service_token(token_id=token_id, user_id=user_id)
        if not revoked:
            raise HTTPException(status_code=404, detail="Unknown service token")
        return {"ok": True}

    @app.get("/api/access/options", response_model=AccessOptionsResponse)
    async def access_options(request: Request) -> AccessOptionsResponse:
        _require(request, action="core:access:manage")
        config_store: ConfigStore = request.app.state.config_store
        _active_id, compositions = await config_store.list_compositions()

        ext_manager: ExtensionManager = request.app.state.extensions
        extensions: list[AccessOptionItem] = []
        for item in ext_manager.public_extensions():
            if not isinstance(item, dict):
                continue
            ext_id = str(item.get("id") or "").strip()
            if not ext_id:
                continue
            name = str(item.get("name") or "").strip() or ext_id
            extensions.append(AccessOptionItem(id=ext_id, name=name))

        # NOTE: For now, areas are derived from Structural extension's area element type.
        # This keeps the access UX practical without exposing internal element IDs/selector syntax.
        AREA_ELEMENT_TYPE_ID = "com.toposync.structural.area"
        composition_options: list[AccessCompositionOptions] = []
        for comp in compositions:
            areas: list[AccessOptionItem] = []
            for el in comp.elements:
                if el.type != AREA_ELEMENT_TYPE_ID:
                    continue
                area_id = str(el.id or "").strip()
                if not area_id:
                    continue
                area_name = str(el.name or "").strip() or area_id
                areas.append(AccessOptionItem(id=area_id, name=area_name))
            areas.sort(key=lambda a: a.name.lower())
            composition_options.append(
                AccessCompositionOptions(id=comp.id, name=comp.name, areas=areas)
            )

        composition_options.sort(key=lambda c: c.name.lower())
        extensions.sort(key=lambda e: e.name.lower())

        return AccessOptionsResponse(
            extensions=extensions,
            compositions=composition_options,
            event_patterns=list(event_allowlist),
        )

    @app.post("/api/access/users", response_model=AuthUserPublic)
    async def create_access_user(request: Request, body: AccessUserCreateRequest) -> AuthUserPublic:
        _require(request, action="core:access:manage")
        auth: AuthRuntime = request.app.state.auth
        context = _auth_context(request)
        if (
            context.principal is not None
            and context.principal.role != "owner"
            and body.role == "owner"
        ):
            raise HTTPException(status_code=403, detail="Only owners can create another owner")
        try:
            user = auth.store.create_user(
                username=body.username,
                display_name=body.display_name,
                role=body.role,
                password=body.password,
            )
        except ValueError as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc
        return AuthUserPublic.model_validate(auth.serialize_user(user, include_grants=True))

    @app.patch("/api/access/users/{user_id}", response_model=AuthUserPublic)
    async def patch_access_user(
        request: Request, user_id: str, body: AccessUserPatchRequest
    ) -> AuthUserPublic:
        _require(request, action="core:access:manage")
        auth: AuthRuntime = request.app.state.auth
        context = _auth_context(request)
        current = auth.store.get_user_by_id(user_id)
        if current is None:
            raise HTTPException(status_code=404, detail="Unknown user")
        if (
            context.principal is not None
            and user_id == context.principal.user_id
            and body.is_disabled is True
        ):
            raise HTTPException(status_code=400, detail="Cannot disable current user")
        if (
            context.principal is not None
            and user_id == context.principal.user_id
            and body.role
            and body.role != "owner"
        ):
            raise HTTPException(status_code=400, detail="Cannot downgrade current owner session")
        if context.principal is not None and context.principal.role != "owner":
            if current.role == "owner" or body.role == "owner":
                raise HTTPException(status_code=403, detail="Only owners can manage owner role")
        try:
            user = auth.store.update_user(
                user_id,
                display_name=body.display_name,
                role=body.role,
                password=body.password,
                is_disabled=body.is_disabled,
            )
        except KeyError as exc:
            raise HTTPException(status_code=404, detail=str(exc)) from exc
        except ValueError as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc
        await _refresh_result_access(request, user.id)
        return AuthUserPublic.model_validate(auth.serialize_user(user, include_grants=True))

    @app.delete("/api/access/users/{user_id}")
    async def delete_access_user(request: Request, user_id: str) -> dict[str, bool]:
        _require(request, action="core:access:manage")
        auth: AuthRuntime = request.app.state.auth
        context = _auth_context(request)
        target = auth.store.get_user_by_id(user_id)
        if target is None:
            raise HTTPException(status_code=404, detail="Unknown user")
        if context.principal is not None and user_id == context.principal.user_id:
            raise HTTPException(status_code=400, detail="Cannot delete current user")
        if (
            context.principal is not None
            and context.principal.role != "owner"
            and target.role == "owner"
        ):
            raise HTTPException(status_code=403, detail="Only owners can delete owner accounts")
        owners = [item for item in auth.store.list_users() if item.role == "owner"]
        if any(owner.id == user_id for owner in owners) and len(owners) <= 1:
            raise HTTPException(status_code=400, detail="Cannot delete last owner")
        try:
            auth.store.delete_user(user_id)
        except KeyError as exc:
            raise HTTPException(status_code=404, detail=str(exc)) from exc
        await _refresh_result_access(request, user_id)
        return {"ok": True}

    @app.post("/api/access/users/{user_id}/grants", response_model=AuthUserPublic)
    async def upsert_access_grant(
        request: Request,
        user_id: str,
        body: AccessGrantUpsertRequest,
    ) -> AuthUserPublic:
        _require(request, action="core:access:manage")
        auth: AuthRuntime = request.app.state.auth
        action = str(body.action or "").strip()
        resource_type = str(body.resource_type or "").strip()
        if not action or not resource_type:
            raise HTTPException(status_code=400, detail="action and resource_type are required")
        try:
            auth.store.upsert_grant(
                user_id=user_id,
                action=action,
                resource_type=resource_type,
                include=body.include,
                exclude=body.exclude,
            )
        except KeyError as exc:
            raise HTTPException(status_code=404, detail=str(exc)) from exc
        user = auth.store.get_user_by_id(user_id)
        if user is None:
            raise HTTPException(status_code=404, detail="Unknown user")
        await _refresh_result_access(request, user.id)
        return AuthUserPublic.model_validate(auth.serialize_user(user, include_grants=True))

    @app.delete("/api/access/users/{user_id}/grants", response_model=AuthUserPublic)
    async def delete_access_grant(
        request: Request,
        user_id: str,
        action: str,
        resource_type: str,
    ) -> AuthUserPublic:
        _require(request, action="core:access:manage")
        auth: AuthRuntime = request.app.state.auth
        auth.store.delete_grant(user_id=user_id, action=action, resource_type=resource_type)
        user = auth.store.get_user_by_id(user_id)
        if user is None:
            raise HTTPException(status_code=404, detail="Unknown user")
        await _refresh_result_access(request, user.id)
        return AuthUserPublic.model_validate(auth.serialize_user(user, include_grants=True))

    @app.get("/api/system/paths")
    async def system_paths(request: Request) -> dict[str, str]:
        _require(request, action="core:system:paths:read")
        config_store: ConfigStore = request.app.state.config_store
        paths = config_store.paths
        return {
            "data_dir": str(paths.data_dir),
            "config_path": str(paths.config_path),
            "files_dir": str(paths.files_dir),
        }

    @app.get(
        "/api/extensions",
        summary="List installed active extensions and their versions",
        openapi_extra={**AGENT_READ, "x-toposync-action": "core:extensions:list"},
    )
    async def list_extensions(request: Request) -> JSONResponse:
        _require(request, action="core:extensions:list")
        ext_manager: ExtensionManager = request.app.state.extensions
        return JSONResponse(ext_manager.public_extensions())

    @app.get("/api/extensions/diagnostics")
    async def list_extension_diagnostics(request: Request) -> JSONResponse:
        _require(request, action="core:extensions:list")
        ext_manager: ExtensionManager = request.app.state.extensions
        return JSONResponse(ext_manager.public_diagnostics())

    async def _extension_management_response(
        request: Request,
        *,
        ok: bool = True,
        pip: PipOperationResult | None = None,
        error: str | None = None,
    ) -> ExtensionOperationResponse:
        if ok:
            await request.app.state.pipelines_orchestrator._reconcile()
        catalog = await _extension_management_catalog(request)
        return ExtensionOperationResponse(ok=ok, pip=pip, catalog=catalog, error=error)

    async def _extension_management_catalog(request: Request) -> ExtensionManagementCatalog:
        config_store: ConfigStore = request.app.state.config_store
        ext_manager: ExtensionManager = request.app.state.extensions
        catalog = await build_extension_management_catalog(
            config_store=config_store,
            extension_manager=ext_manager,
        )
        principal = _auth_context(request).principal
        if principal is not None and (principal.role == "owner" or _auth_context(request).agent_full):
            dependents = request.app.state.automatic.extension_dependents(await config_store.get_config())
            for item in catalog.items:
                item.dependents = dependents.get(item.extension_id, [])
        return catalog

    @app.get("/api/extensions/manage", response_model=ExtensionManagementCatalog)
    async def extensions_management_catalog(request: Request) -> ExtensionManagementCatalog:
        _require(request, action="core:extensions:list")
        return await _extension_management_catalog(request)

    @app.post(
        "/api/extensions/manage/install",
        response_model=ExtensionOperationResponse,
    )
    async def install_extension_manual(
        request: Request,
        body: ExtensionInstallRequest,
    ) -> ExtensionOperationResponse:
        _require(request, action="core:extensions:manage")
        config_store: ConfigStore = request.app.state.config_store
        try:
            result = await install_manual_extension(config_store, body.pip_spec)
        except ValueError as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc
        return await _extension_management_response(
            request,
            ok=result.ok,
            pip=result,
            error=None if result.ok else result.stderr or result.stdout or "pip install failed",
        )

    @app.post(
        "/api/extensions/manage/recommended/{extension_id}/install",
        response_model=ExtensionOperationResponse,
    )
    async def install_extension_recommended(
        request: Request,
        extension_id: str,
    ) -> ExtensionOperationResponse:
        _require(request, action="core:extensions:manage")
        config_store: ConfigStore = request.app.state.config_store
        try:
            result = await install_recommended_extension(config_store, extension_id)
        except ValueError as exc:
            raise HTTPException(status_code=404, detail=str(exc)) from exc
        return await _extension_management_response(
            request,
            ok=result.ok,
            pip=result,
            error=None if result.ok else result.stderr or result.stdout or "pip install failed",
        )

    @app.post(
        "/api/extensions/manage/{extension_id}/enable",
        response_model=ExtensionOperationResponse,
    )
    async def enable_managed_extension(
        request: Request,
        extension_id: str,
    ) -> ExtensionOperationResponse:
        _require(request, action="core:extensions:manage")
        config_store: ConfigStore = request.app.state.config_store
        try:
            await enable_extension(config_store, extension_id)
        except ValueError as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc
        return await _extension_management_response(request)

    @app.post(
        "/api/extensions/manage/{extension_id}/disable",
        response_model=ExtensionOperationResponse,
    )
    async def disable_managed_extension(
        request: Request,
        extension_id: str,
    ) -> ExtensionOperationResponse:
        _require(request, action="core:extensions:manage")
        config_store: ConfigStore = request.app.state.config_store
        try:
            await disable_extension(config_store, extension_id)
        except ValueError as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc
        return await _extension_management_response(request)

    @app.delete(
        "/api/extensions/manage/{extension_id}",
        response_model=ExtensionOperationResponse,
    )
    async def remove_managed_extension(
        request: Request,
        extension_id: str,
    ) -> ExtensionOperationResponse:
        _require(request, action="core:extensions:manage")
        config_store: ConfigStore = request.app.state.config_store
        try:
            result = await remove_extension(config_store, extension_id)
        except ValueError as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc
        return await _extension_management_response(
            request,
            ok=result.ok,
            pip=result,
            error=None if result.ok else result.stderr or result.stdout or "pip uninstall failed",
        )

    def public_settings(request: Request, settings: AppSettings) -> AppSettings:
        manager = request.app.state.extensions
        return settings.model_copy(update={"extensions": {
            identifier: value for identifier, value in settings.extensions.items()
            if not manager.settings_are_private(identifier)
        }})

    @app.get("/api/settings/diagnostics", response_model=ConfigurationDiagnostics)
    async def settings_diagnostics(request: Request, response: Response) -> ConfigurationDiagnostics:
        can_manage = allowed(request, "core:settings:read")
        config_store: ConfigStore = request.app.state.config_store
        await config_store.load()
        response.headers["Cache-Control"] = "private, no-store"
        return ConfigurationDiagnostics(
            state="degraded" if config_store.degraded else "ok",
            can_manage=can_manage,
            last_confirmed_at=config_store.last_confirmed_at if can_manage else None,
        )

    @app.get(
        "/api/settings",
        response_model=AppSettings,
        summary="Read raw settings, including credentials except for private extensions",
        openapi_extra={"x-toposync-agent": "sensitive", "x-toposync-action": "core:settings:read"},
    )
    async def get_settings(request: Request) -> AppSettings:
        _require(request, action="core:settings:read")
        config_store: ConfigStore = request.app.state.config_store
        return public_settings(request, await config_store.get_settings())

    @app.patch("/api/settings/timezone", response_model=InstallationTimezone)
    async def set_installation_timezone(request: Request, value: InstallationTimezone) -> InstallationTimezone:
        _require(request, action="core:settings:write")
        return await request.app.state.config_store.set_installation_timezone(value)

    @app.put("/api/settings", response_model=AppSettings)
    async def put_settings(request: Request, settings: AppSettings) -> AppSettings:
        _require(request, action="core:settings:write")
        config_store: ConfigStore = request.app.state.config_store
        manager = request.app.state.extensions
        if any(manager.settings_are_private(identifier) for identifier in settings.extensions):
            raise HTTPException(status_code=403, detail="Use the extension's configuration routes")
        snapshot = await config_store.get_config()
        current_settings = snapshot.settings
        for extension_id in sorted(set(current_settings.extensions) | set(settings.extensions)):
            if manager.settings_are_private(extension_id):
                continue
            current_extension_settings = current_settings.extensions.get(extension_id, {})
            proposed_extension_settings = settings.extensions.get(extension_id, {})
            if current_extension_settings == proposed_extension_settings:
                continue
            _require_extension_settings_authorization(
                request,
                extension_id=extension_id,
                current_settings=current_extension_settings,
                proposed_settings=proposed_extension_settings,
            )
        saved = await config_store.replace_settings(
            settings, preserve_extension_settings=manager.settings_are_private, expected_config=snapshot,
        )
        storage_manager = getattr(request.app.state, "pipeline_storage_manager", None)
        if isinstance(storage_manager, PipelineStorageManager):
            storage_manager.configure(storage_settings_from_core_settings(saved))
        return public_settings(request, saved)

    @app.patch("/api/settings/extensions/{extension_id}", response_model=ExtensionSettingsResponse)
    async def patch_extension_settings(
        request: Request,
        extension_id: str,
        patch: dict[str, Any],
    ) -> ExtensionSettingsResponse:
        _require(
            request,
            action="core:extension:settings:write",
            resource_type="core:extension",
            resource_selector=extension_id,
        )
        config_store: ConfigStore = request.app.state.config_store
        if request.app.state.extensions.settings_are_private(extension_id):
            raise HTTPException(status_code=403, detail="Use the extension's configuration routes")
        snapshot = await config_store.get_config()
        current_extension_settings = dict(
            snapshot.settings.extensions.get(extension_id, {})
        )
        proposed_extension_settings = dict(current_extension_settings)
        proposed_extension_settings.update(patch)
        _require_extension_settings_authorization(
            request,
            extension_id=extension_id,
            current_settings=current_extension_settings,
            proposed_settings=proposed_extension_settings,
        )
        settings = await config_store.patch_extension_settings(extension_id, patch, expected_config=snapshot)
        return ExtensionSettingsResponse(extension_id=extension_id, settings=settings)

    @app.get("/api/pipelines/runtime/status", response_model=PipelineRuntimeStatusResponse)
    async def pipelines_runtime_status(request: Request) -> PipelineRuntimeStatusResponse:
        _require(request, action="core:pipelines:runtime:read")
        orchestrator = getattr(request.app.state, "pipelines_orchestrator", None)
        if orchestrator is None:
            return PipelineRuntimeStatusResponse(status={"running": False})
        try:
            status = orchestrator.status()
        except Exception as exc:  # noqa: BLE001
            status = {"running": False, "error": str(exc)}
        return PipelineRuntimeStatusResponse(status=status)

    @app.get("/api/pipelines/runtime/graph-info", response_model=PipelineRuntimeGraphInfoResponse)
    async def pipelines_runtime_graph_info(request: Request) -> PipelineRuntimeGraphInfoResponse:
        _require(request, action="core:pipelines:runtime:read")
        orchestrator = getattr(request.app.state, "pipelines_orchestrator", None)
        if orchestrator is None:
            return PipelineRuntimeGraphInfoResponse(status={"running": False})
        try:
            status = orchestrator.status()
            graph_info = status.get("graph_info") if isinstance(status, dict) else None
            graphs = graph_info.get("graphs", []) if isinstance(graph_info, dict) else []
        except Exception as exc:  # noqa: BLE001
            return PipelineRuntimeGraphInfoResponse(status={"running": False, "error": str(exc)})
        from toposync.runtime.pipelines.execution_observation import pipeline_execution_observation

        observations = {
            pipeline["name"]: pipeline_execution_observation(
                status, pipeline_name=pipeline["name"],
                processing_server_id=pipeline.get("processing_server_id", "local"),
            )
            for pipeline in status.get("pipelines", [])
            if isinstance(pipeline, dict) and isinstance(pipeline.get("name"), str)
        }
        return PipelineRuntimeGraphInfoResponse(
            graphs=list(graphs), status=status, execution_observations=observations,
        )

    @app.post("/api/pipelines/runtime/reload", response_model=PipelineRuntimeStatusResponse)
    async def pipelines_runtime_reload(request: Request) -> PipelineRuntimeStatusResponse:
        _require(request, action="core:pipelines:runtime:write")
        orchestrator = getattr(request.app.state, "pipelines_orchestrator", None)
        if orchestrator is None:
            return PipelineRuntimeStatusResponse(status={"running": False})
        try:
            orchestrator.trigger_reload()
        except Exception as exc:  # noqa: BLE001
            return PipelineRuntimeStatusResponse(status={"running": False, "error": str(exc)})
        return PipelineRuntimeStatusResponse(status=orchestrator.status())

    @app.get("/api/processing-servers", response_model=ProcessingServersListResponse)
    async def list_processing_servers(request: Request) -> ProcessingServersListResponse:
        _require(request, action="core:processing_servers:read")
        config_store: ConfigStore = request.app.state.config_store
        servers = await config_store.list_processing_servers()
        return ProcessingServersListResponse(servers=servers)

    @app.put("/api/processing-servers/{server_id}", response_model=ProcessingServer)
    async def put_processing_server(
        request: Request, server_id: str, body: ProcessingServer
    ) -> ProcessingServer:
        _require(request, action="core:processing_servers:write")
        if body.id != server_id:
            raise HTTPException(status_code=400, detail="server_id mismatch")
        config_store: ConfigStore = request.app.state.config_store
        try:
            saved = await config_store.upsert_processing_server(body)
            orchestrator = getattr(request.app.state, "pipelines_orchestrator", None)
            if orchestrator is not None:
                try:
                    orchestrator.trigger_reload()
                except Exception:
                    pass
            return saved
        except ValueError as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc

    @app.delete("/api/processing-servers/{server_id}", response_model=ProcessingServer)
    async def delete_processing_server(request: Request, server_id: str) -> ProcessingServer:
        _require(request, action="core:processing_servers:write")
        config_store: ConfigStore = request.app.state.config_store
        try:
            removed = await config_store.delete_processing_server(server_id)
            orchestrator = getattr(request.app.state, "pipelines_orchestrator", None)
            if orchestrator is not None:
                try:
                    orchestrator.trigger_reload()
                except Exception:
                    pass
            return removed
        except ValueError as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc
        except KeyError as exc:
            raise HTTPException(status_code=404, detail="Unknown processing server") from exc

    @app.get(
        "/api/processing-servers/{server_id}/status", response_model=ProcessingServerStatusResponse
    )
    async def get_processing_server_status(
        request: Request, server_id: str, preparation_model: str | None = None
    ) -> ProcessingServerStatusResponse:
        _require(request, action="core:processing_servers:read")
        config_store: ConfigStore = request.app.state.config_store

        async def build_response(
            check_cancelled: Callable[[], None],
        ) -> ProcessingServerStatusResponse:
            sid = str(server_id or "").strip().lower()
            check_cancelled()
            servers = await config_store.list_processing_servers()
            check_cancelled()
            server = next((item for item in servers if item.id == sid), None)
            if server is None:
                raise HTTPException(status_code=404, detail="Unknown processing server")

            if server.kind != "http":
                status: dict[str, Any] = {"kind": server.kind, "id": server.id}
                if preparation_model is not None:
                    if not preparation_model.strip() or len(preparation_model) > 256:
                        raise HTTPException(status_code=400, detail="Invalid model identifier")
                    try:
                        item = await request.app.state.services.call(
                            "vision.model_install.preparation", model_id=preparation_model,
                            data_dir=str(config_store.paths.data_dir),
                        )
                    except KeyError as exc:
                        raise HTTPException(status_code=503, detail="Vision service unavailable") from exc
                    check_cancelled()
                    items = [] if item is None else [item]
                    status["vision"] = {"task_catalogs": {"detection": {"items": items}}}
                    return ProcessingServerStatusResponse(ok=True, status=status)
                try:
                    status.update(
                        await collect_processing_server_diagnostics(
                            data_dir=str(config_store.paths.data_dir)
                        )
                    )
                except Exception:
                    pass
                check_cancelled()
                return ProcessingServerStatusResponse(ok=True, status=status)

            try:
                transport = _http_processing_transport(server, timeout_s=5.0)
            except ProcessingTransportError as exc:
                return ProcessingServerStatusResponse(ok=False, error=str(exc))

            try:
                status = await transport.status()
            except Exception as exc:  # noqa: BLE001
                return ProcessingServerStatusResponse(ok=False, error=str(exc))
            finally:
                await _close_processing_transport(transport)
            check_cancelled()
            return ProcessingServerStatusResponse(ok=True, status=status)

        return await _run_cancelable_async_request_work(
            request,
            build_response,
            limiter=request.app.state.processing_server_status_limiter,
        )

    @app.post(
        "/api/processing-servers/{server_id}/vision/manifests/import",
        response_model=ProcessingServerVisionManifestImportResponse,
    )
    async def import_processing_server_vision_manifest(
        request: Request,
        server_id: str,
        body: ProcessingServerVisionManifestImportRequest,
    ) -> ProcessingServerVisionManifestImportResponse:
        _require(request, action="core:processing_servers:write")
        config_store: ConfigStore = request.app.state.config_store
        sid = str(server_id or "").strip().lower()
        servers = await config_store.list_processing_servers()
        server = next((item for item in servers if item.id == sid), None)
        if server is None:
            raise HTTPException(status_code=404, detail="Unknown processing server")

        if server.kind != "http":
            try:
                from toposync_ext_vision.registry import ModelRegistryError, import_custom_manifest
            except Exception as exc:  # noqa: BLE001
                raise HTTPException(
                    status_code=500, detail=f"Vision extension unavailable: {exc}"
                ) from exc
            try:
                result = import_custom_manifest(
                    manifest_text=body.manifest_text,
                    artifact_path_override=body.artifact_path,
                    data_dir=config_store.paths.data_dir,
                    replace_existing=bool(body.replace_existing),
                    imported_by=dict(body.imported_by or {})
                    or _processing_install_requested_by(request),
                    imported_via="api_processing_server_import",
                )
            except (ModelRegistryError, FileNotFoundError, RuntimeError, ValueError) as exc:
                raise HTTPException(status_code=400, detail=str(exc)) from exc
            return ProcessingServerVisionManifestImportResponse.model_validate(result)

        try:
            transport = _http_processing_transport(server, timeout_s=20.0)
        except ProcessingTransportError as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc

        try:
            payload = body.model_dump(mode="json")
            payload["imported_by"] = dict(
                body.imported_by or {}
            ) or _processing_install_requested_by(request)
            result = await transport.import_vision_manifest(payload)
            return ProcessingServerVisionManifestImportResponse.model_validate(result)
        except ProcessingTransportError as exc:
            raise HTTPException(status_code=502, detail=str(exc)) from exc
        finally:
            await _close_processing_transport(transport)

    @app.post("/api/processing-servers/{server_id}/vision/custom-onnx/inspect")
    async def inspect_processing_server_custom_onnx(
        request: Request,
        server_id: str,
        file: UploadFile = File(...),
    ) -> dict[str, Any]:
        _require(request, action="core:processing_servers:write")
        config_store: ConfigStore = request.app.state.config_store
        sid = str(server_id or "").strip().lower()
        servers = await config_store.list_processing_servers()
        server = next((item for item in servers if item.id == sid), None)
        if server is None:
            raise HTTPException(status_code=404, detail="Unknown processing server")

        if server.kind != "http":
            try:
                from toposync_ext_vision.registry.custom_onnx import stage_custom_onnx_upload
                from toposync_ext_vision.registry.manifests import ModelRegistryError
            except Exception as exc:  # noqa: BLE001
                raise HTTPException(
                    status_code=500, detail=f"Vision extension unavailable: {exc}"
                ) from exc
            try:
                result = await asyncio.to_thread(
                    stage_custom_onnx_upload,
                    stream=file.file,
                    filename=file.filename or "custom-model.onnx",
                    data_dir=config_store.paths.data_dir,
                )
            except (ModelRegistryError, FileNotFoundError, RuntimeError, ValueError) as exc:
                raise HTTPException(status_code=400, detail=str(exc)) from exc
            finally:
                await file.close()
            return dict(result or {})

        try:
            transport = _http_processing_transport(server, timeout_s=120.0)
        except ProcessingTransportError as exc:
            await file.close()
            raise HTTPException(status_code=400, detail=str(exc)) from exc

        try:
            file_bytes = await file.read()
            result = await transport.inspect_vision_custom_onnx(
                filename=file.filename or "custom-model.onnx",
                content_type=file.content_type or "application/octet-stream",
                content=file_bytes,
            )
            return dict(result or {})
        except ProcessingTransportError as exc:
            raise HTTPException(status_code=502, detail=str(exc)) from exc
        finally:
            try:
                await file.close()
            except Exception:
                pass
            await _close_processing_transport(transport)

    @app.post("/api/processing-servers/{server_id}/vision/custom-onnx/preview")
    async def preview_processing_server_custom_onnx(
        request: Request,
        server_id: str,
        config_json: str = Form("{}"),
        image: UploadFile = File(...),
    ) -> dict[str, Any]:
        _require(request, action="core:processing_servers:write")
        config_store: ConfigStore = request.app.state.config_store
        sid = str(server_id or "").strip().lower()
        servers = await config_store.list_processing_servers()
        server = next((item for item in servers if item.id == sid), None)
        if server is None:
            raise HTTPException(status_code=404, detail="Unknown processing server")

        try:
            body = ProcessingServerVisionCustomOnnxRequest.model_validate_json(config_json or "{}")
        except Exception as exc:  # noqa: BLE001
            raise HTTPException(
                status_code=400, detail=f"Invalid custom ONNX preview config: {exc}"
            ) from exc

        if server.kind != "http":
            try:
                from toposync_ext_vision.registry.custom_onnx import preview_custom_onnx_model
                from toposync_ext_vision.registry.manifests import ModelRegistryError
            except Exception as exc:  # noqa: BLE001
                raise HTTPException(
                    status_code=500, detail=f"Vision extension unavailable: {exc}"
                ) from exc
            try:
                image_bytes = await image.read()
                result = await asyncio.to_thread(
                    preview_custom_onnx_model,
                    image_bytes=image_bytes,
                    artifact_path=body.artifact_path,
                    display_name=body.display_name,
                    task=body.task,
                    adapter_family=body.adapter_family,
                    uploaded_filename=body.uploaded_filename,
                    tensor_name=body.tensor_name,
                    width=body.width,
                    height=body.height,
                    layout=body.layout,
                    color_order=body.color_order,
                    resize_mode=body.resize_mode,
                    rescale_factor=body.rescale_factor,
                    normalization_mean=body.normalization_mean,
                    normalization_std=body.normalization_std,
                    output_name=body.output_name,
                    label_output_name=body.label_output_name,
                    mask_output_name=body.mask_output_name,
                    box_format=body.box_format,
                    mask_format=body.mask_format,
                    class_labels=body.class_labels,
                    source_url=body.source_url,
                )
            except (ModelRegistryError, FileNotFoundError, RuntimeError, ValueError) as exc:
                raise HTTPException(status_code=400, detail=str(exc)) from exc
            finally:
                await image.close()
            return dict(result or {})

        try:
            transport = _http_processing_transport(server, timeout_s=120.0)
        except ProcessingTransportError as exc:
            await image.close()
            raise HTTPException(status_code=400, detail=str(exc)) from exc

        try:
            image_bytes = await image.read()
            payload = body.model_dump(mode="json")
            result = await transport.preview_vision_custom_onnx(
                payload=payload,
                filename=image.filename or "preview-image.png",
                content_type=image.content_type or "application/octet-stream",
                content=image_bytes,
            )
            return dict(result or {})
        except ProcessingTransportError as exc:
            raise HTTPException(status_code=502, detail=str(exc)) from exc
        finally:
            try:
                await image.close()
            except Exception:
                pass
            await _close_processing_transport(transport)

    @app.post(
        "/api/processing-servers/{server_id}/vision/custom-onnx/import",
        response_model=ProcessingServerVisionManifestImportResponse,
    )
    async def import_processing_server_custom_onnx(
        request: Request,
        server_id: str,
        body: ProcessingServerVisionCustomOnnxRequest,
    ) -> ProcessingServerVisionManifestImportResponse:
        _require(request, action="core:processing_servers:write")
        config_store: ConfigStore = request.app.state.config_store
        sid = str(server_id or "").strip().lower()
        servers = await config_store.list_processing_servers()
        server = next((item for item in servers if item.id == sid), None)
        if server is None:
            raise HTTPException(status_code=404, detail="Unknown processing server")

        if server.kind != "http":
            try:
                from toposync_ext_vision.registry.custom_onnx import import_custom_onnx_model
                from toposync_ext_vision.registry.manifests import ModelRegistryError
            except Exception as exc:  # noqa: BLE001
                raise HTTPException(
                    status_code=500, detail=f"Vision extension unavailable: {exc}"
                ) from exc
            try:
                result = await asyncio.to_thread(
                    import_custom_onnx_model,
                    artifact_path=body.artifact_path,
                    display_name=body.display_name,
                    task=body.task,
                    adapter_family=body.adapter_family,
                    uploaded_filename=body.uploaded_filename,
                    tensor_name=body.tensor_name,
                    width=body.width,
                    height=body.height,
                    layout=body.layout,
                    color_order=body.color_order,
                    resize_mode=body.resize_mode,
                    rescale_factor=body.rescale_factor,
                    normalization_mean=body.normalization_mean,
                    normalization_std=body.normalization_std,
                    output_name=body.output_name,
                    label_output_name=body.label_output_name,
                    mask_output_name=body.mask_output_name,
                    box_format=body.box_format,
                    mask_format=body.mask_format,
                    class_labels=body.class_labels,
                    source_url=body.source_url,
                    replace_existing=body.replace_existing,
                    imported_by=dict(body.imported_by or {})
                    or _processing_install_requested_by(request),
                    data_dir=config_store.paths.data_dir,
                )
            except (ModelRegistryError, FileNotFoundError, RuntimeError, ValueError) as exc:
                raise HTTPException(status_code=400, detail=str(exc)) from exc
            return ProcessingServerVisionManifestImportResponse.model_validate(result)

        try:
            transport = _http_processing_transport(server, timeout_s=120.0)
        except ProcessingTransportError as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc

        try:
            payload = body.model_dump(mode="json")
            payload["imported_by"] = dict(
                body.imported_by or {}
            ) or _processing_install_requested_by(request)
            result = await transport.import_vision_custom_onnx(payload)
            return ProcessingServerVisionManifestImportResponse.model_validate(result)
        except ProcessingTransportError as exc:
            raise HTTPException(status_code=502, detail=str(exc)) from exc
        finally:
            await _close_processing_transport(transport)

    @app.post(
        "/api/processing-servers/{server_id}/vision/huggingface/probe",
        response_model=ProcessingServerVisionHuggingFaceProbeResponse,
    )
    async def probe_processing_server_huggingface(
        request: Request,
        server_id: str,
        body: ProcessingServerVisionHuggingFaceProbeRequest,
    ) -> ProcessingServerVisionHuggingFaceProbeResponse:
        _require(request, action="core:processing_servers:write")
        config_store: ConfigStore = request.app.state.config_store
        sid = str(server_id or "").strip().lower()
        servers = await config_store.list_processing_servers()
        server = next((item for item in servers if item.id == sid), None)
        if server is None:
            raise HTTPException(status_code=404, detail="Unknown processing server")

        if server.kind != "http":
            try:
                from toposync_ext_vision.registry.huggingface import probe_huggingface_repo
                from toposync_ext_vision.registry.manifests import ModelRegistryError
            except Exception as exc:  # noqa: BLE001
                raise HTTPException(
                    status_code=500, detail=f"Vision extension unavailable: {exc}"
                ) from exc
            try:
                result = await asyncio.to_thread(
                    probe_huggingface_repo,
                    repo=body.repo,
                    revision=body.revision,
                )
            except (ModelRegistryError, FileNotFoundError, RuntimeError, ValueError) as exc:
                raise HTTPException(status_code=400, detail=str(exc)) from exc
            return ProcessingServerVisionHuggingFaceProbeResponse.model_validate(result)

        try:
            transport = _http_processing_transport(server, timeout_s=120.0)
        except ProcessingTransportError as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc

        try:
            result = await transport.probe_vision_huggingface(body.model_dump(mode="json"))
            return ProcessingServerVisionHuggingFaceProbeResponse.model_validate(result)
        except ProcessingTransportError as exc:
            raise HTTPException(status_code=502, detail=str(exc)) from exc
        finally:
            await _close_processing_transport(transport)

    @app.post(
        "/api/processing-servers/{server_id}/vision/huggingface/inspect",
        response_model=ProcessingServerVisionHuggingFaceInspectResponse,
    )
    async def inspect_processing_server_huggingface(
        request: Request,
        server_id: str,
        body: ProcessingServerVisionHuggingFaceInspectRequest,
    ) -> ProcessingServerVisionHuggingFaceInspectResponse:
        _require(request, action="core:processing_servers:write")
        config_store: ConfigStore = request.app.state.config_store
        sid = str(server_id or "").strip().lower()
        servers = await config_store.list_processing_servers()
        server = next((item for item in servers if item.id == sid), None)
        if server is None:
            raise HTTPException(status_code=404, detail="Unknown processing server")

        if server.kind != "http":
            try:
                from toposync_ext_vision.registry.huggingface import inspect_huggingface_onnx
                from toposync_ext_vision.registry.manifests import ModelRegistryError
            except Exception as exc:  # noqa: BLE001
                raise HTTPException(
                    status_code=500, detail=f"Vision extension unavailable: {exc}"
                ) from exc
            try:
                result = await asyncio.to_thread(
                    inspect_huggingface_onnx,
                    repo=body.repo_id,
                    revision=body.revision,
                    onnx_filename=body.onnx_filename,
                    task=body.task,
                    data_dir=config_store.paths.data_dir,
                )
            except (ModelRegistryError, FileNotFoundError, RuntimeError, ValueError) as exc:
                raise HTTPException(status_code=400, detail=str(exc)) from exc
            return ProcessingServerVisionHuggingFaceInspectResponse.model_validate(result)

        try:
            transport = _http_processing_transport(server, timeout_s=120.0)
        except ProcessingTransportError as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc

        try:
            result = await transport.inspect_vision_huggingface(body.model_dump(mode="json"))
            return ProcessingServerVisionHuggingFaceInspectResponse.model_validate(result)
        except ProcessingTransportError as exc:
            raise HTTPException(status_code=502, detail=str(exc)) from exc
        finally:
            await _close_processing_transport(transport)

    @app.post(
        "/api/processing-servers/{server_id}/vision/huggingface/export",
        response_model=ProcessingServerVisionHuggingFaceInspectResponse,
    )
    async def export_processing_server_huggingface(
        request: Request,
        server_id: str,
        body: ProcessingServerVisionHuggingFaceExportRequest,
    ) -> ProcessingServerVisionHuggingFaceInspectResponse:
        _require(request, action="core:processing_servers:write")
        config_store: ConfigStore = request.app.state.config_store
        sid = str(server_id or "").strip().lower()
        servers = await config_store.list_processing_servers()
        server = next((item for item in servers if item.id == sid), None)
        if server is None:
            raise HTTPException(status_code=404, detail="Unknown processing server")

        if server.kind != "http":
            try:
                from toposync_ext_vision.registry.huggingface import export_huggingface_model
                from toposync_ext_vision.registry.manifests import ModelRegistryError
            except Exception as exc:  # noqa: BLE001
                raise HTTPException(
                    status_code=500, detail=f"Vision extension unavailable: {exc}"
                ) from exc
            try:
                result = await asyncio.to_thread(
                    export_huggingface_model,
                    repo=body.repo_id,
                    revision=body.revision,
                    task=body.task,
                    recipe_id=body.recipe_id,
                    acknowledge_upstream_terms=bool(body.acknowledge_upstream_terms),
                    data_dir=config_store.paths.data_dir,
                )
            except (ModelRegistryError, FileNotFoundError, RuntimeError, ValueError) as exc:
                raise HTTPException(status_code=400, detail=str(exc)) from exc
            return ProcessingServerVisionHuggingFaceInspectResponse.model_validate(result)

        try:
            transport = _http_processing_transport(server, timeout_s=1200.0)
        except ProcessingTransportError as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc

        try:
            result = await transport.export_vision_huggingface(body.model_dump(mode="json"))
            return ProcessingServerVisionHuggingFaceInspectResponse.model_validate(result)
        except ProcessingTransportError as exc:
            raise HTTPException(status_code=502, detail=str(exc)) from exc
        finally:
            await _close_processing_transport(transport)

    @app.post(
        "/api/processing-servers/{server_id}/vision/huggingface/import",
        response_model=ProcessingServerVisionManifestImportResponse,
    )
    async def import_processing_server_huggingface(
        request: Request,
        server_id: str,
        body: ProcessingServerVisionHuggingFaceImportRequest,
    ) -> ProcessingServerVisionManifestImportResponse:
        _require(request, action="core:processing_servers:write")
        config_store: ConfigStore = request.app.state.config_store
        sid = str(server_id or "").strip().lower()
        servers = await config_store.list_processing_servers()
        server = next((item for item in servers if item.id == sid), None)
        if server is None:
            raise HTTPException(status_code=404, detail="Unknown processing server")

        if server.kind != "http":
            try:
                from toposync_ext_vision.registry.huggingface import import_huggingface_onnx_model
                from toposync_ext_vision.registry.manifests import ModelRegistryError
            except Exception as exc:  # noqa: BLE001
                raise HTTPException(
                    status_code=500, detail=f"Vision extension unavailable: {exc}"
                ) from exc
            try:
                result = await asyncio.to_thread(
                    import_huggingface_onnx_model,
                    artifact_path=body.artifact_path,
                    repo_id=body.repo_id,
                    resolved_revision=body.resolved_revision,
                    onnx_filename=body.onnx_filename,
                    display_name=body.display_name,
                    task=body.task,
                    adapter_family=body.adapter_family,
                    artifact_source_kind=body.artifact_source_kind,
                    uploaded_filename=body.uploaded_filename,
                    tensor_name=body.tensor_name,
                    width=body.width,
                    height=body.height,
                    layout=body.layout,
                    color_order=body.color_order,
                    resize_mode=body.resize_mode,
                    rescale_factor=body.rescale_factor,
                    normalization_mean=body.normalization_mean,
                    normalization_std=body.normalization_std,
                    output_name=body.output_name,
                    label_output_name=body.label_output_name,
                    mask_output_name=body.mask_output_name,
                    box_format=body.box_format,
                    mask_format=body.mask_format,
                    class_labels=body.class_labels,
                    recipe_id=body.recipe_id,
                    replace_existing=body.replace_existing,
                    imported_by=dict(body.imported_by or {})
                    or _processing_install_requested_by(request),
                    data_dir=config_store.paths.data_dir,
                )
            except (ModelRegistryError, FileNotFoundError, RuntimeError, ValueError) as exc:
                raise HTTPException(status_code=400, detail=str(exc)) from exc
            return ProcessingServerVisionManifestImportResponse.model_validate(result)

        try:
            transport = _http_processing_transport(server, timeout_s=120.0)
        except ProcessingTransportError as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc

        try:
            payload = body.model_dump(mode="json")
            payload["imported_by"] = dict(
                body.imported_by or {}
            ) or _processing_install_requested_by(request)
            result = await transport.import_vision_huggingface(payload)
            return ProcessingServerVisionManifestImportResponse.model_validate(result)
        except ProcessingTransportError as exc:
            raise HTTPException(status_code=502, detail=str(exc)) from exc
        finally:
            await _close_processing_transport(transport)

    @app.post("/api/processing-servers/{server_id}/vision/models/builder/cleanup")
    async def cleanup_processing_server_vision_builder(
        request: Request,
        server_id: str,
        body: ProcessingServerVisionBuilderCleanupRequest,
    ) -> dict[str, Any]:
        _require(request, action="core:processing_servers:write")
        config_store: ConfigStore = request.app.state.config_store
        sid = str(server_id or "").strip().lower()
        server = next(
            (item for item in await config_store.list_processing_servers() if item.id == sid),
            None,
        )
        if server is None:
            raise HTTPException(status_code=404, detail="Unknown processing server")
        if not body.acknowledge_cleanup:
            raise HTTPException(status_code=400, detail="Builder cleanup requires confirmation")
        if server.kind != "http":
            try:
                result = await request.app.state.services.call(
                    "vision.model_install.cleanup_builder",
                    **body.model_dump(),
                    data_dir=config_store.paths.data_dir,
                )
            except KeyError as exc:
                raise HTTPException(status_code=500, detail="Vision install service unavailable") from exc
            except ValueError as exc:
                raise HTTPException(status_code=400, detail=str(exc)) from exc
            except RuntimeError as exc:
                raise HTTPException(status_code=409, detail=str(exc)) from exc
            return dict(result or {})
        try:
            transport = _http_processing_transport(server, timeout_s=20.0)
        except ProcessingTransportError as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc
        try:
            return await transport.cleanup_vision_builder(body.model_dump(mode="json"))
        except ProcessingTransportError as exc:
            raise HTTPException(status_code=502, detail=str(exc)) from exc
        finally:
            await _close_processing_transport(transport)

    @app.post("/api/processing-servers/{server_id}/vision/runtime/probe")
    async def probe_processing_server_vision_runtime(
        request: Request,
        server_id: str,
        body: ProcessingServerVisionRuntimeProbeRequest,
    ) -> dict[str, Any]:
        _require(request, action="core:processing_servers:write")
        config_store: ConfigStore = request.app.state.config_store
        sid = str(server_id or "").strip().lower()
        server = next(
            (item for item in await config_store.list_processing_servers() if item.id == sid),
            None,
        )
        if server is None:
            raise HTTPException(status_code=404, detail="Unknown processing server")
        if server.kind != "http":
            try:
                result = await request.app.state.services.call(
                    "vision.runtime.probe",
                    provider=body.provider,
                    data_dir=config_store.paths.data_dir,
                )
            except KeyError as exc:
                raise HTTPException(status_code=500, detail="Vision runtime service unavailable") from exc
            except ValueError as exc:
                raise HTTPException(status_code=400, detail=str(exc)) from exc
            except RuntimeError as exc:
                raise HTTPException(status_code=409, detail=str(exc)) from exc
            return dict(result or {})
        try:
            transport = _http_processing_transport(server, timeout_s=120.0)
        except ProcessingTransportError as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc
        try:
            return await transport.probe_vision_runtime(body.model_dump(mode="json"))
        except ProcessingTransportError as exc:
            raise HTTPException(status_code=502, detail=str(exc)) from exc
        finally:
            await _close_processing_transport(transport)

    @app.post(
        "/api/processing-servers/{server_id}/vision/models/{model_id}/install",
        response_model=ProcessingServerVisionModelInstallResponse,
    )
    async def install_processing_server_vision_model(
        request: Request,
        server_id: str,
        model_id: str,
        body: ProcessingServerVisionModelInstallRequest,
    ) -> ProcessingServerVisionModelInstallResponse:
        _require(request, action="core:processing_servers:write")
        config_store: ConfigStore = request.app.state.config_store
        sid = str(server_id or "").strip().lower()
        servers = await config_store.list_processing_servers()
        server = next((item for item in servers if item.id == sid), None)
        if server is None:
            raise HTTPException(status_code=404, detail="Unknown processing server")

        if server.kind != "http":
            services = getattr(request.app.state, "services", None)
            if services is None:
                raise HTTPException(status_code=500, detail="Service registry unavailable")
            try:
                requested_by = dict(body.requested_by or {}) or _processing_install_requested_by(
                    request
                )
                result = await services.call(
                    "vision.model_install.start",
                    model_id=model_id,
                    force=bool(body.force),
                    mode=str(body.mode or "").strip(),
                    acknowledge_upstream_terms=bool(body.acknowledge_upstream_terms),
                    requested_by=requested_by,
                    data_dir=config_store.paths.data_dir,
                )
            except KeyError as exc:
                raise HTTPException(
                    status_code=500, detail=f"Vision install service unavailable: {exc}"
                ) from exc
            except (RuntimeError, ValueError) as exc:
                raise HTTPException(status_code=400, detail=str(exc)) from exc
            return ProcessingServerVisionModelInstallResponse.model_validate(result)

        try:
            transport = _http_processing_transport(server, timeout_s=20.0)
        except ProcessingTransportError as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc

        try:
            payload = body.model_dump(mode="json")
            payload["requested_by"] = dict(
                body.requested_by or {}
            ) or _processing_install_requested_by(request)
            result = await transport.install_vision_model(model_id=model_id, payload=payload)
            return ProcessingServerVisionModelInstallResponse.model_validate(result)
        except ProcessingTransportError as exc:
            raise HTTPException(status_code=502, detail=str(exc)) from exc
        finally:
            await _close_processing_transport(transport)

    @app.post(
        "/api/processing-servers/{server_id}/vision/models/{model_id}/cancel",
        response_model=ProcessingServerVisionModelInstallResponse,
    )
    async def cancel_processing_server_vision_model(
        request: Request,
        server_id: str,
        model_id: str,
        body: ProcessingServerVisionModelInstallRequest,
    ) -> ProcessingServerVisionModelInstallResponse:
        _require(request, action="core:processing_servers:write")
        config_store: ConfigStore = request.app.state.config_store
        sid = str(server_id or "").strip().lower()
        servers = await config_store.list_processing_servers()
        server = next((item for item in servers if item.id == sid), None)
        if server is None:
            raise HTTPException(status_code=404, detail="Unknown processing server")

        if server.kind != "http":
            services = getattr(request.app.state, "services", None)
            if services is None:
                raise HTTPException(status_code=500, detail="Service registry unavailable")
            try:
                requested_by = dict(body.requested_by or {}) or _processing_install_requested_by(
                    request
                )
                result = await services.call(
                    "vision.model_install.cancel",
                    model_id=model_id,
                    requested_by=requested_by,
                    data_dir=config_store.paths.data_dir,
                )
            except KeyError as exc:
                raise HTTPException(
                    status_code=500, detail=f"Vision install service unavailable: {exc}"
                ) from exc
            except (RuntimeError, ValueError) as exc:
                raise HTTPException(status_code=400, detail=str(exc)) from exc
            return ProcessingServerVisionModelInstallResponse.model_validate(result)

        try:
            transport = _http_processing_transport(server, timeout_s=20.0)
        except ProcessingTransportError as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc

        try:
            payload = body.model_dump(mode="json")
            payload["requested_by"] = dict(
                body.requested_by or {}
            ) or _processing_install_requested_by(request)
            result = await transport.cancel_vision_model(model_id=model_id, payload=payload)
            return ProcessingServerVisionModelInstallResponse.model_validate(result)
        except ProcessingTransportError as exc:
            raise HTTPException(status_code=502, detail=str(exc)) from exc
        finally:
            await _close_processing_transport(transport)

    @app.post(
        "/api/processing-servers/{server_id}/vision/models/{model_id}/retry",
        response_model=ProcessingServerVisionModelInstallResponse,
    )
    async def retry_processing_server_vision_model(
        request: Request,
        server_id: str,
        model_id: str,
        body: ProcessingServerVisionModelInstallRequest,
    ) -> ProcessingServerVisionModelInstallResponse:
        _require(request, action="core:processing_servers:write")
        config_store: ConfigStore = request.app.state.config_store
        sid = str(server_id or "").strip().lower()
        servers = await config_store.list_processing_servers()
        server = next((item for item in servers if item.id == sid), None)
        if server is None:
            raise HTTPException(status_code=404, detail="Unknown processing server")

        if server.kind != "http":
            services = getattr(request.app.state, "services", None)
            if services is None:
                raise HTTPException(status_code=500, detail="Service registry unavailable")
            try:
                requested_by = dict(body.requested_by or {}) or _processing_install_requested_by(
                    request
                )
                result = await services.call(
                    "vision.model_install.retry",
                    model_id=model_id,
                    requested_by=requested_by,
                    data_dir=config_store.paths.data_dir,
                )
            except KeyError as exc:
                raise HTTPException(
                    status_code=500, detail=f"Vision install service unavailable: {exc}"
                ) from exc
            except (RuntimeError, ValueError) as exc:
                raise HTTPException(status_code=400, detail=str(exc)) from exc
            return ProcessingServerVisionModelInstallResponse.model_validate(result)

        try:
            transport = _http_processing_transport(server, timeout_s=20.0)
        except ProcessingTransportError as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc

        try:
            payload = body.model_dump(mode="json")
            payload["requested_by"] = dict(
                body.requested_by or {}
            ) or _processing_install_requested_by(request)
            result = await transport.retry_vision_model(model_id=model_id, payload=payload)
            return ProcessingServerVisionModelInstallResponse.model_validate(result)
        except ProcessingTransportError as exc:
            raise HTTPException(status_code=502, detail=str(exc)) from exc
        finally:
            await _close_processing_transport(transport)

    @app.post(
        "/api/processing-servers/{server_id}/vision/models/{model_id}/artifact",
        response_model=ProcessingServerVisionModelArtifactUploadResponse,
    )
    async def upload_processing_server_vision_model_artifact(
        request: Request,
        server_id: str,
        model_id: str,
        file: UploadFile = File(...),
    ) -> ProcessingServerVisionModelArtifactUploadResponse:
        _require(request, action="core:processing_servers:write")
        config_store: ConfigStore = request.app.state.config_store
        sid = str(server_id or "").strip().lower()
        servers = await config_store.list_processing_servers()
        server = next((item for item in servers if item.id == sid), None)
        if server is None:
            raise HTTPException(status_code=404, detail="Unknown processing server")

        if server.kind != "http":
            try:
                from toposync_ext_vision.registry.artifact_upload import upload_model_artifact
                from toposync_ext_vision.registry.manifests import ModelRegistryError
            except Exception as exc:  # noqa: BLE001
                raise HTTPException(
                    status_code=500, detail=f"Vision extension unavailable: {exc}"
                ) from exc
            try:
                result = await asyncio.to_thread(
                    upload_model_artifact,
                    model_id=model_id,
                    stream=file.file,
                    filename=file.filename or "",
                    data_dir=config_store.paths.data_dir,
                )
            except (ModelRegistryError, FileNotFoundError, RuntimeError, ValueError) as exc:
                raise HTTPException(status_code=400, detail=str(exc)) from exc
            finally:
                await file.close()
            return ProcessingServerVisionModelArtifactUploadResponse.model_validate(result)

        try:
            transport = _http_processing_transport(server, timeout_s=120.0)
        except ProcessingTransportError as exc:
            await file.close()
            raise HTTPException(status_code=400, detail=str(exc)) from exc

        try:
            file_bytes = await file.read()
            result = await transport.upload_vision_model_artifact(
                model_id=model_id,
                filename=file.filename or f"{model_id}.onnx",
                content_type=file.content_type or "application/octet-stream",
                content=file_bytes,
            )
            return ProcessingServerVisionModelArtifactUploadResponse.model_validate(result)
        except ProcessingTransportError as exc:
            raise HTTPException(status_code=502, detail=str(exc)) from exc
        finally:
            try:
                await file.close()
            except Exception:
                pass
            await _close_processing_transport(transport)

    @app.get(
        "/api/pipeline-summaries",
        summary="List pipeline names and enabled state without code or graphs",
        openapi_extra={**AGENT_READ, "x-toposync-action": "core:pipelines:read"},
    )
    async def pipeline_summary(request: Request) -> dict[str, list[dict[str, str | bool]]]:
        _require(request, action="core:pipelines:read")
        pipelines = await request.app.state.config_store.list_pipelines()
        return {
            "pipelines": [
                {"name": item.name, "display_name": item.display_name, "enabled": item.enabled}
                for item in pipelines
            ]
        }

    @app.get("/api/pipelines", response_model=PipelinesListResponse)
    async def list_pipelines(request: Request) -> PipelinesListResponse:
        _require(request, action="core:pipelines:read")
        config_store: ConfigStore = request.app.state.config_store
        pipelines = await config_store.list_pipelines()
        return PipelinesListResponse(pipelines=[PipelineRead.from_pipeline(pipeline) for pipeline in pipelines])

    @app.get("/api/pipelines/operators", response_model=OperatorsListResponse)
    async def list_pipeline_operators(request: Request) -> OperatorsListResponse:
        _require(request, action="core:pipelines:read")
        registry: OperatorRegistry = request.app.state.pipeline_operator_registry
        return OperatorsListResponse(operators=registry.list_operators())

    @app.post(
        "/api/pipelines/filter-expression/validate", response_model=FilterExpressionValidateResponse
    )
    async def validate_filter_expression(
        request: Request,
        body: FilterExpressionValidateRequest,
    ) -> FilterExpressionValidateResponse:
        _require(request, action="core:pipelines:compile")
        expression = str(body.expression or "")
        try:
            compiled = SafeExpression.compile(expression)
        except SafeExpressionError as exc:
            text = expression.splitlines() or [""]
            start_line = max(1, int(exc.lineno or 1))
            safe_line_index = min(len(text), start_line) - 1
            line_text = text[safe_line_index] if 0 <= safe_line_index < len(text) else ""
            line_len = len(line_text)
            start_col = max(1, min(line_len + 1, int(exc.col_offset or 0) + 1))
            end_line = max(start_line, int(exc.end_lineno or start_line))
            end_col = int(exc.end_col_offset or 0) + 1
            if end_line == start_line:
                end_col = max(start_col + 1, min(line_len + 1, end_col))
            else:
                end_col = max(1, end_col)
            return FilterExpressionValidateResponse(
                ok=False,
                normalized_expression=str(expression),
                error=str(exc),
                marker=FilterExpressionValidationMarker(
                    start_line_number=start_line,
                    start_column=start_col,
                    end_line_number=end_line,
                    end_column=end_col,
                ),
            )

        return FilterExpressionValidateResponse(
            ok=True,
            normalized_expression=compiled.source,
            error=None,
            marker=None,
        )

    async def _pipeline_compile_catalog(request: Request, pipeline: Pipeline) -> list[Pipeline]:
        if not any(node.get("operator") == "core.result_input" for node in pipeline.graph.get("nodes", [])):
            return [pipeline]
        # Expanded compilation exposes producer configuration, not just its public result.
        _inspection_owner(request)
        stored = await request.app.state.config_store.list_pipelines()
        return [item for item in stored if item.name != pipeline.name] + [pipeline]

    @app.post("/api/pipelines/compile", response_model=PipelineCompileResponse)
    async def compile_pipeline_graph(
        request: Request, body: PipelineCompileRequest
    ) -> PipelineCompileResponse:
        _require(request, action="core:pipelines:compile")
        compiler: PipelineGraphCompiler = request.app.state.pipeline_graph_compiler
        registry: OperatorRegistry = request.app.state.pipeline_operator_registry
        config_store: ConfigStore = request.app.state.config_store

        async def build_response(check_cancelled: Callable[[], None]) -> PipelineCompileResponse:
            pipeline = body.pipeline
            check_cancelled()
            if str(getattr(pipeline, "editor_mode", "json")) == "python":
                source = str(getattr(pipeline, "python_source", "") or "")
                if not source.strip():
                    raise HTTPException(
                        status_code=400,
                        detail="python_source is required when editor_mode='python'",
                    )
                try:
                    graph = await asyncio.to_thread(
                        compile_python_source_to_graph,
                        python_source=source,
                        pipeline_name=pipeline.name,
                        registry=registry,
                        filename=f"<pipeline:{pipeline.name}>",
                    )
                except PythonDslCompileError as exc:
                    raise HTTPException(status_code=400, detail=str(exc)) from exc
                check_cancelled()
                pipeline = pipeline.model_copy(update={"graph": graph})
            try:
                compiled = await asyncio.to_thread(
                    compiler.compile_many,
                    [pipeline],
                    catalog=await _pipeline_compile_catalog(request, pipeline),
                    cancel_check=check_cancelled,
                )
            except GraphCompileError as exc:
                raise PipelineValidationError(str(exc)) from exc
            check_cancelled()
            if not compiled.pipelines:
                return PipelineCompileResponse(pipeline={}, shared_signatures={})
            pipeline = compiled.pipelines[0]
            compiled_dict = _serialize_compiled_pipeline(pipeline)
            shared_signatures = {
                signature: [
                    {
                        "pipeline_name": occ.pipeline_name,
                        "node_id": occ.node_id,
                        "signature": occ.signature,
                    }
                    for occ in occurrences
                ]
                for signature, occurrences in compiled.shared_signatures.items()
            }
            check_cancelled()
            context = await _build_pipeline_diagnostics_context(
                config_store, processing_server_id=body.pipeline.processing_server_id
            )
            check_cancelled()
            alerts = await asyncio.to_thread(
                analyze_compiled_pipeline,
                pipeline=pipeline,
                registry=registry,
                context=context,
                cancel_check=check_cancelled,
            )
            check_cancelled()
            return PipelineCompileResponse(
                pipeline=compiled_dict, shared_signatures=shared_signatures, alerts=alerts
            )

        return await _run_cancelable_async_request_work(
            request,
            build_response,
            limiter=request.app.state.pipeline_compile_limiter,
        )

    @app.post("/api/pipelines/compile-python", response_model=PipelineCompilePythonResponse)
    async def compile_pipeline_python(
        request: Request, body: PipelineCompileRequest
    ) -> PipelineCompilePythonResponse:
        _require(request, action="core:pipelines:compile")
        compiler: PipelineGraphCompiler = request.app.state.pipeline_graph_compiler
        registry: OperatorRegistry = request.app.state.pipeline_operator_registry
        config_store: ConfigStore = request.app.state.config_store

        async def build_response(
            check_cancelled: Callable[[], None],
        ) -> PipelineCompilePythonResponse:
            pipeline = body.pipeline
            source = str(getattr(pipeline, "python_source", "") or "")
            if not source.strip():
                raise HTTPException(status_code=400, detail="python_source is required")

            check_cancelled()
            try:
                graph = await asyncio.to_thread(
                    compile_python_source_to_graph,
                    python_source=source,
                    pipeline_name=pipeline.name,
                    registry=registry,
                    filename=f"<pipeline:{pipeline.name}>",
                )
            except PythonDslCompileError as exc:
                raise HTTPException(status_code=400, detail=str(exc)) from exc

            check_cancelled()
            try:
                compiled = await asyncio.to_thread(
                    compiler.compile_many,
                    [pipeline.model_copy(update={"graph": graph})],
                    catalog=await _pipeline_compile_catalog(request, pipeline.model_copy(update={"graph": graph})),
                    cancel_check=check_cancelled,
                )
            except GraphCompileError as exc:
                raise PipelineValidationError(str(exc)) from exc

            check_cancelled()
            if not compiled.pipelines:
                return PipelineCompilePythonResponse(graph=graph, pipeline={}, shared_signatures={})

            compiled_pipeline = compiled.pipelines[0]
            compiled_dict = _serialize_compiled_pipeline(compiled_pipeline)
            shared_signatures = {
                signature: [
                    {
                        "pipeline_name": occ.pipeline_name,
                        "node_id": occ.node_id,
                        "signature": occ.signature,
                    }
                    for occ in occurrences
                ]
                for signature, occurrences in compiled.shared_signatures.items()
            }
            check_cancelled()
            context = await _build_pipeline_diagnostics_context(
                config_store, processing_server_id=body.pipeline.processing_server_id
            )
            check_cancelled()
            alerts = await asyncio.to_thread(
                analyze_compiled_pipeline,
                pipeline=compiled_pipeline,
                registry=registry,
                context=context,
                cancel_check=check_cancelled,
            )
            check_cancelled()
            return PipelineCompilePythonResponse(
                graph=graph,
                pipeline=compiled_dict,
                shared_signatures=shared_signatures,
                alerts=alerts,
            )

        return await _run_cancelable_async_request_work(
            request,
            build_response,
            limiter=request.app.state.pipeline_compile_limiter,
        )

    @app.post("/api/pipelines/preview/frame")
    async def preview_pipeline_frame(
        request: Request, body: PipelinePreviewFrameRequest
    ) -> Response:
        _require(request, action="core:pipelines:read")
        if automatic_policy.suspended_graph(body.pipeline.graph):
            raise HTTPException(409, "automatic_source_unavailable")
        reference_capture = body.purpose == "reference"
        reference_owner = None
        if reference_capture:
            reference_owner = _inspection_owner(request)
            _require(request, action="core:pipelines:write")
        compiler: PipelineGraphCompiler = request.app.state.pipeline_graph_compiler
        registry: OperatorRegistry = request.app.state.pipeline_operator_registry

        async def build_response(check_cancelled: Callable[[], None]) -> Response:
            check_cancelled()
            try:
                preview_pipeline = prepare_preview_pipeline(
                    pipeline=body.pipeline, registry=registry, reference_capture=reference_capture
                )
            except PipelinePreviewError as exc:
                fallback_response = _pipeline_preview_fallback_response(
                    request,
                    None if reference_capture else body.fallback_snapshot,
                )
                if fallback_response is not None:
                    return fallback_response
                raise HTTPException(
                    status_code=409 if exc.code == "preview_requires_fallback" else 400,
                    detail=exc.detail,
                ) from exc

            check_cancelled()
            try:
                compiled = compiler.compile_pipeline(preview_pipeline)
            except GraphCompileError as exc:
                raise PipelineValidationError(str(exc)) from exc

            check_cancelled()
            loop = asyncio.get_running_loop()
            captured_image: asyncio.Future[Any] = loop.create_future()
            last_capture_issue: str | None = None

            async def _collector(packet: Any, _node_id: str, _pipeline_name: str) -> None:
                nonlocal last_capture_issue
                if captured_image.done():
                    return
                image = resolve_preview_packet_image(packet)
                if image is None:
                    return
                if reference_capture:
                    try:
                        reference_capture_evidence(packet, body.pipeline)
                    except PipelinePreviewError as exc:
                        last_capture_issue = exc.code
                        return
                    packet = freeze_reference_packet(packet)
                    image = resolve_preview_packet_image(packet)
                captured_image.set_result((image, packet))

            deps = _build_preview_runtime_dependencies(request, pipeline=preview_pipeline, collector=_collector)
            if reference_capture:
                deps.pipeline_snapshot_store = None
                deps.pipeline_stats_store = None
                deps.pipeline_telemetry_store = None
                deps.pipeline_storage_manager = None
                deps.pipeline_observability_sink = None
                deps.inspection_store = None
            preview_registry = build_preview_registry(registry)
            runtime = PipelineRuntime(
                compiled=compiled,
                registry=preview_registry,
                dependencies=deps,
                logger=logging.getLogger("toposync.pipelines.preview"),
            )

            try:
                check_cancelled()
                await runtime.start()
                try:
                    image, captured_packet = await asyncio.wait_for(
                        captured_image,
                        timeout=float(body.timeout_seconds),
                    )
                except TimeoutError as exc:
                    fallback_response = _pipeline_preview_fallback_response(
                        request,
                        None if reference_capture else body.fallback_snapshot,
                    )
                    if fallback_response is not None:
                        return fallback_response
                    raise HTTPException(
                        status_code=504,
                        detail=last_capture_issue or ("reference_capture_timeout" if reference_capture else (
                            "Timed out waiting for a preview frame. Check the source and the selected step. Use passive inspection of a "
                            "running pipeline or explicitly capture a step snapshot; stored snapshots are optional."
                        )),
                    ) from exc
            finally:
                await runtime.stop()

            check_cancelled()
            if image is None:
                fallback_response = _pipeline_preview_fallback_response(
                    request,
                    None if reference_capture else body.fallback_snapshot,
                )
                if fallback_response is not None:
                    return fallback_response
                raise HTTPException(
                    status_code=422,
                    detail=(
                        "Preview execution finished without an in-memory image. Leave the pipeline running until "
                        "this point so a stored snapshot can be collected, then try again."
                    ),
                )

            blob, _ext, mime_type = await asyncio.to_thread(
                _encode_image_bytes,
                image,
                fmt="png" if reference_capture else str(body.format or "png"),
                jpeg_quality=int(body.jpeg_quality),
            )
            capture_headers = {}
            if reference_capture:
                try:
                    evidence = reference_capture_evidence(captured_packet, body.pipeline)
                except PipelinePreviewError as exc:
                    raise HTTPException(status_code=409, detail=exc.code) from exc
                capture_headers["X-Toposync-Capture-Evidence"] = json.dumps(evidence, separators=(",", ":"))
                if len(blob) > 8 * 1024 * 1024:
                    raise HTTPException(status_code=413, detail="reference_capture_image_limit")
                capture_headers["X-Toposync-Capture-Receipt"] = request.app.state.capture_receipts.issue(
                    reference_owner, blob, evidence
                )
            return Response(
                content=blob,
                media_type=mime_type,
                headers={
                    "Cache-Control": "no-store",
                    "X-Toposync-Pipeline-Preview-Mode": "runtime",
                    **capture_headers,
                },
            )

        return await _run_cancelable_async_request_work(
            request,
            build_response,
            limiter=request.app.state.pipeline_preview_frame_limiter,
        )

    @app.post(
        "/api/pipelines/templates/apply-cameras",
        response_model=PipelineTemplateApplyCamerasResponse,
    )
    async def apply_pipeline_template_to_cameras(
        request: Request,
        body: PipelineTemplateApplyCamerasRequest,
    ) -> PipelineTemplateApplyCamerasResponse:
        _require(request, action="core:pipelines:write")
        config_store: ConfigStore = request.app.state.config_store
        compiler: PipelineGraphCompiler = request.app.state.pipeline_graph_compiler
        registry: OperatorRegistry = request.app.state.pipeline_operator_registry

        template_name = str(body.template_pipeline_name or "").strip()
        if not template_name:
            raise HTTPException(status_code=400, detail="template_pipeline_name is required")

        template = await config_store.get_pipeline(template_name)
        if template is None:
            raise HTTPException(status_code=404, detail="Unknown template pipeline")

        camera_ids = [str(item or "").strip() for item in (body.camera_ids or [])]
        camera_ids = [cid for cid in camera_ids if cid]
        if not camera_ids:
            raise HTTPException(status_code=400, detail="camera_ids is required")

        conflict = str(body.conflict or "skip").strip().lower()
        if conflict not in {"skip", "replace", "error"}:
            raise HTTPException(
                status_code=400, detail="conflict must be one of: skip, replace, error"
            )

        template_graph = template.graph
        if str(getattr(template, "editor_mode", "json")) == "python":
            source = str(getattr(template, "python_source", "") or "")
            if not source.strip():
                raise HTTPException(
                    status_code=400, detail="Template python pipeline is missing python_source"
                )
            try:
                template_graph = compile_python_source_to_graph(
                    python_source=source,
                    pipeline_name=template.name,
                    registry=registry,
                    filename=f"<pipeline:{template.name}>",
                )
            except PythonDslCompileError as exc:
                raise HTTPException(status_code=400, detail=str(exc)) from exc

        created: list[str] = []
        updated: list[str] = []
        skipped: list[dict[str, Any]] = []

        existing_names = {p.name for p in await config_store.list_pipelines()}
        app_settings = await config_store.get_settings()
        default_source_by_camera_id = camera_default_source_ids_by_id(app_settings.extensions)

        seen_camera_ids: set[str] = set()
        for camera_id in camera_ids:
            if camera_id in seen_camera_ids:
                continue
            seen_camera_ids.add(camera_id)
            camera_source_id = str(default_source_by_camera_id.get(camera_id) or "").strip()
            if not camera_source_id:
                skipped.append(
                    {
                        "camera_id": camera_id,
                        "pipeline_name": "",
                        "reason": "no_default_camera_source",
                    }
                )
                continue
            instance_name = default_instance_name(
                template_name=template.name,
                camera_id=camera_id,
                camera_source_id="",
            )

            exists = instance_name in existing_names
            if exists and conflict == "skip":
                skipped.append(
                    {
                        "camera_id": camera_id,
                        "pipeline_name": instance_name,
                        "reason": "already_exists",
                    }
                )
                continue
            if exists and conflict == "error":
                raise HTTPException(
                    status_code=409, detail=f"Pipeline already exists: {instance_name}"
                )

            try:
                graph = instantiate_camera_template_graph(
                    template_graph=template_graph,
                    camera_id=camera_id,
                    camera_source_id=camera_source_id,
                )
            except PipelineTemplateError as exc:
                raise HTTPException(status_code=400, detail=str(exc)) from exc

            instance = Pipeline(
                name=instance_name,
                enabled=bool(body.enabled),
                processing_server_id=str(
                    body.processing_server_id or template.processing_server_id or "local"
                ).strip()
                or "local",
                editor_mode="interactive",
                python_source="",
                graph=graph,
            )

            try:
                compiler.compile_pipeline(instance)
            except GraphCompileError as exc:
                raise PipelineValidationError(str(exc)) from exc

            if body.dry_run:
                created.append(instance_name) if not exists else updated.append(instance_name)
                continue

            try:
                if exists:
                    await config_store.replace_pipeline(instance_name, instance)
                    updated.append(instance_name)
                else:
                    await config_store.create_pipeline(instance)
                    existing_names.add(instance_name)
                    created.append(instance_name)
            except PipelineValidationError as exc:
                raise HTTPException(status_code=400, detail=str(exc)) from exc
            except PipelineAlreadyExistsError:
                skipped.append(
                    {
                        "camera_id": camera_id,
                        "pipeline_name": instance_name,
                        "reason": "already_exists",
                    }
                )

        orchestrator = getattr(request.app.state, "pipelines_orchestrator", None)
        if orchestrator is not None and not body.dry_run:
            try:
                orchestrator.trigger_reload()
            except Exception:
                pass

        return PipelineTemplateApplyCamerasResponse(
            dry_run=bool(body.dry_run),
            created=created,
            updated=updated,
            skipped=skipped,
        )

    def _normalize_server_id(value: str) -> str:
        normalized = str(value or "").strip().lower()
        return normalized or "local"

    def _extract_publish_video_transmission_ids(pipeline: Pipeline) -> set[str]:
        graph = pipeline.graph if isinstance(pipeline.graph, dict) else {}
        nodes = graph.get("nodes") if isinstance(graph.get("nodes"), list) else []
        transmission_ids: set[str] = set()
        for node in nodes:
            if not isinstance(node, dict):
                continue
            operator_id = str(node.get("operator") or "").strip()
            if operator_id != "stream.publish_video":
                continue
            config = node.get("config") if isinstance(node.get("config"), dict) else {}
            transmission_id = str(config.get("transmission_id") or "").strip()
            if transmission_id:
                transmission_ids.add(transmission_id)
        return transmission_ids

    async def _validate_publish_video_host_affinity(
        config_store: ConfigStore, pipeline: Pipeline
    ) -> None:
        transmission_ids = _extract_publish_video_transmission_ids(pipeline)
        if not transmission_ids:
            return

        pipeline_server_id = _normalize_server_id(
            getattr(pipeline, "processing_server_id", "local")
        )
        settings = await config_store.get_settings()
        ext_settings = settings.extensions if isinstance(settings.extensions, dict) else {}
        streaming_settings = (
            ext_settings.get("com.toposync.streaming") if isinstance(ext_settings, dict) else None
        )
        transmissions = (
            streaming_settings.get("transmissions")
            if isinstance(streaming_settings, dict)
            and isinstance(streaming_settings.get("transmissions"), list)
            else []
        )
        host_by_transmission_id: dict[str, str] = {}
        for item in transmissions:
            if not isinstance(item, dict):
                continue
            transmission_id = str(item.get("id") or "").strip()
            if not transmission_id:
                continue
            host_by_transmission_id[transmission_id] = _normalize_server_id(
                str(item.get("host_server_id") or "local")
            )

        mismatches: list[str] = []
        for transmission_id in sorted(transmission_ids):
            host_server_id = host_by_transmission_id.get(transmission_id)
            if not host_server_id:
                continue
            if host_server_id != pipeline_server_id:
                mismatches.append(
                    f"{transmission_id} (host_server_id={host_server_id}, processing_server_id={pipeline_server_id})"
                )
        if mismatches:
            joined = "; ".join(mismatches)
            raise HTTPException(
                status_code=400,
                detail=(
                    "stream.publish_video host mismatch: each referenced transmission must run on the same "
                    f"processing_server_id as the pipeline. {joined}"
                ),
            )

    async def _emit_pipeline_lifecycle_event(
        request: Request,
        event_name: str,
        *,
        operation: str,
        pipeline: Pipeline,
        previous_name: str | None = None,
    ) -> None:
        bus: EventBus | None = getattr(request.app.state, "bus", None)
        if bus is None:
            return
        try:
            await bus.emit(
                event_name,
                {
                    "operation": operation,
                    "pipeline_name": pipeline.name,
                    "previous_name": previous_name,
                    "pipeline": pipeline.model_dump(mode="json"),
                },
                context={"source": "core.pipelines.api"},
            )
        except Exception:
            logger.warning("Pipeline lifecycle event '%s' failed.", event_name, exc_info=True)

    async def _reload_pipeline_after_lifecycle_handlers(
        config_store: ConfigStore,
        pipeline: Pipeline,
    ) -> Pipeline:
        try:
            latest = await config_store.get_pipeline(pipeline.name)
        except PipelineValidationError:
            return pipeline
        return latest or pipeline

    def _suggest_duplicate_pipeline_name(*, base_name: str, existing_names: set[str]) -> str:
        base = str(base_name or "").strip() or "pipeline"
        suffix = 2
        while True:
            candidate = f"{base}_{suffix}"
            if candidate not in existing_names:
                return candidate
            suffix += 1

    def _maybe_add_python_pipeline_alias(python_source: str, *, source_name: str) -> str:
        source = str(python_source or "")
        if not source.strip():
            return source
        if re.search(r"(?m)^[ \t]*PIPELINE[ \t]*=", source):
            return source
        if re.search(rf"(?m)^[ \t]*{re.escape(str(source_name))}[ \t]*=", source):
            return source.rstrip() + f"\n\nPIPELINE = {source_name}\n"
        return source

    @app.post("/api/pipelines", response_model=PipelineRead, status_code=201)
    async def create_pipeline(request: Request, body: Pipeline) -> Pipeline:
        _require(request, action="core:pipelines:write")
        config_store: ConfigStore = request.app.state.config_store
        compiler: PipelineGraphCompiler = request.app.state.pipeline_graph_compiler
        registry: OperatorRegistry = request.app.state.pipeline_operator_registry
        try:
            if str(getattr(body, "editor_mode", "json")) == "python":
                source = str(getattr(body, "python_source", "") or "")
                if not source.strip():
                    raise HTTPException(
                        status_code=400,
                        detail="python_source is required when editor_mode='python'",
                    )
                try:
                    graph = compile_python_source_to_graph(
                        python_source=source,
                        pipeline_name=body.name,
                        registry=registry,
                        filename=f"<pipeline:{body.name}>",
                    )
                except PythonDslCompileError as exc:
                    raise HTTPException(status_code=400, detail=str(exc)) from exc
                body = body.model_copy(update={"graph": graph})
            await _validate_publish_video_host_affinity(config_store, body)
            _validate_client_pipeline(request, body)
            catalog = [item for item in await config_store.list_pipelines() if item.name != body.name] + [body]
            compiler.compile_many([body], catalog=catalog)
            saved = await config_store.create_pipeline(body)
            await _emit_pipeline_lifecycle_event(
                request,
                "core.pipeline.saved",
                operation="create",
                pipeline=saved,
            )
            saved = await _reload_pipeline_after_lifecycle_handlers(config_store, saved)
            orchestrator = getattr(request.app.state, "pipelines_orchestrator", None)
            if orchestrator is not None:
                try:
                    orchestrator.trigger_reload()
                except Exception:
                    pass
            return PipelineRead.from_pipeline(saved)
        except GraphCompileError as exc:
            raise PipelineValidationError(str(exc)) from exc
        except PipelineAlreadyExistsError as exc:
            raise HTTPException(status_code=409, detail=str(exc)) from exc

    @app.post("/api/pipelines/{pipeline_name}/duplicate", response_model=PipelineRead, status_code=201)
    async def duplicate_pipeline(
        request: Request,
        pipeline_name: str,
        body: PipelineDuplicateRequest | None = None,
    ) -> Pipeline:
        _require(request, action="core:pipelines:write")
        config_store: ConfigStore = request.app.state.config_store
        compiler: PipelineGraphCompiler = request.app.state.pipeline_graph_compiler

        try:
            source = await config_store.get_pipeline(pipeline_name)
        except PipelineValidationError as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc
        if source is None:
            raise HTTPException(status_code=404, detail="Unknown pipeline")

        existing_names = {p.name for p in await config_store.list_pipelines()}
        requested_name = (
            str(getattr(body, "new_name", "") or "").strip() if body is not None else ""
        )
        new_name = requested_name or _suggest_duplicate_pipeline_name(
            base_name=source.name, existing_names=existing_names
        )
        if new_name in existing_names:
            raise HTTPException(status_code=409, detail=f"Pipeline already exists: {new_name}")

        payload = source.model_dump(mode="json")
        payload["name"] = new_name
        payload["display_name"] = str(getattr(body, "display_name", "") or "")
        if str(getattr(source, "editor_mode", "json")) == "python":
            payload["python_source"] = _maybe_add_python_pipeline_alias(
                str(payload.get("python_source") or ""),
                source_name=source.name,
            )

        try:
            duplicated = Pipeline.model_validate(payload)
            duplicated = prepare_pipeline_duplicate(duplicated, request.app.state.pipeline_operator_registry)
        except Exception as exc:  # noqa: BLE001
            raise HTTPException(status_code=400, detail=str(exc)) from exc

        try:
            await _validate_publish_video_host_affinity(config_store, duplicated)
            compiler.compile_pipeline(duplicated)
            saved = await config_store.create_pipeline(duplicated)
            await _emit_pipeline_lifecycle_event(
                request,
                "core.pipeline.saved",
                operation="duplicate",
                pipeline=saved,
                previous_name=source.name,
            )
            saved = await _reload_pipeline_after_lifecycle_handlers(config_store, saved)
        except GraphCompileError as exc:
            raise PipelineValidationError(str(exc)) from exc
        except PipelineAlreadyExistsError as exc:
            raise HTTPException(status_code=409, detail=str(exc)) from exc

        orchestrator = getattr(request.app.state, "pipelines_orchestrator", None)
        if orchestrator is not None:
            try:
                orchestrator.trigger_reload()
            except Exception:
                pass
        return PipelineRead.from_pipeline(saved)

    @app.get("/api/pipelines/{pipeline_name}", response_model=PipelineRead)
    async def get_pipeline(request: Request, pipeline_name: str) -> Pipeline:
        _require(request, action="core:pipelines:read")
        config_store: ConfigStore = request.app.state.config_store
        try:
            pipeline = await config_store.get_pipeline(pipeline_name)
        except PipelineValidationError as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc
        if pipeline is None:
            raise HTTPException(status_code=404, detail="Unknown pipeline")
        return PipelineRead.from_pipeline(pipeline)

    @app.get("/api/pipelines/{pipeline_name}/stats", response_model=PipelineStatsResponse)
    async def get_pipeline_stats(request: Request, pipeline_name: str) -> PipelineStatsResponse:
        _require(request, action="core:pipelines:read")
        config_store: ConfigStore = request.app.state.config_store
        try:
            pipeline = await config_store.get_pipeline(pipeline_name)
        except PipelineValidationError as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc
        if pipeline is None:
            raise HTTPException(status_code=404, detail="Unknown pipeline")
        stats_store: PipelineStatsStore | None = getattr(
            request.app.state, "pipeline_stats_store", None
        )
        if stats_store is None:
            return PipelineStatsResponse(pipeline_name=pipeline.name)
        node_ids: set[str] = set()
        raw_nodes = pipeline.graph.get("nodes")
        if isinstance(raw_nodes, list):
            for node in raw_nodes:
                if not isinstance(node, dict):
                    continue
                node_id = str(node.get("id") or "").strip()
                if node_id:
                    node_ids.add(node_id)
        snapshot = stats_store.snapshot(pipeline.name, node_ids=node_ids or None)
        return PipelineStatsResponse.model_validate(snapshot)

    @app.post("/api/pipelines/{pipeline_name}/stats/reset", response_model=PipelineStatsResponse)
    async def reset_pipeline_stats(request: Request, pipeline_name: str) -> PipelineStatsResponse:
        _require(request, action="core:pipelines:write")
        config_store: ConfigStore = request.app.state.config_store
        try:
            pipeline = await config_store.get_pipeline(pipeline_name)
        except PipelineValidationError as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc
        if pipeline is None:
            raise HTTPException(status_code=404, detail="Unknown pipeline")
        stats_store: PipelineStatsStore | None = getattr(
            request.app.state, "pipeline_stats_store", None
        )
        if stats_store is None:
            return PipelineStatsResponse(pipeline_name=pipeline.name)
        stats_store.reset(pipeline.name)
        telemetry_store = getattr(request.app.state, "pipeline_telemetry_store", None)
        if telemetry_store is not None:
            try:
                telemetry_store.reset(pipeline.name)
            except Exception:
                pass
        node_ids: set[str] = set()
        raw_nodes = pipeline.graph.get("nodes")
        if isinstance(raw_nodes, list):
            for node in raw_nodes:
                if not isinstance(node, dict):
                    continue
                node_id = str(node.get("id") or "").strip()
                if node_id:
                    node_ids.add(node_id)
        snapshot = stats_store.snapshot(pipeline.name, node_ids=node_ids or None)
        return PipelineStatsResponse.model_validate(snapshot)

    @app.get("/api/pipeline-image-evidence")
    async def read_pipeline_image_evidence(request: Request, rel_path: str = Query(max_length=2048)):
        # Reuse the file's current authorization, including notification visibility.
        await get_user_file(request, rel_path)
        manager = request.app.state.pipeline_storage_manager
        evidence = await asyncio.to_thread(manager.image_evidence, rel_path)
        return JSONResponse({"evidence": evidence}, headers={"Cache-Control": "no-store"})

    @app.get("/api/pipelines/{pipeline_name}/storage", response_model=PipelineStorageResponse)
    async def get_pipeline_storage(
        request: Request,
        pipeline_name: str,
    ) -> PipelineStorageResponse:
        _require(request, action="core:pipelines:read")
        config_store: ConfigStore = request.app.state.config_store
        try:
            pipeline = await config_store.get_pipeline(pipeline_name)
        except PipelineValidationError as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc
        if pipeline is None:
            raise HTTPException(status_code=404, detail="Unknown pipeline")
        storage_manager = getattr(request.app.state, "pipeline_storage_manager", None)
        if not isinstance(storage_manager, PipelineStorageManager):
            return PipelineStorageResponse(pipeline_name=pipeline.name)

        settings = storage_settings_from_core_settings(await config_store.get_settings())
        storage_manager.configure(settings)
        limits = storage_limits_from_pipeline(pipeline, settings=settings)
        summary = await asyncio.to_thread(
            storage_manager.summarize_pipeline,
            pipeline.name,
            limits=limits,
        )
        return PipelineStorageResponse.model_validate(summary)

    @app.post(
        "/api/pipelines/{pipeline_name}/storage/cleanup", response_model=PipelineStorageResponse
    )
    async def cleanup_pipeline_storage(
        request: Request,
        pipeline_name: str,
        purge: bool = Query(default=False),
    ) -> PipelineStorageResponse:
        _require(request, action="core:pipelines:write")
        config_store: ConfigStore = request.app.state.config_store
        try:
            pipeline = await config_store.get_pipeline(pipeline_name)
        except PipelineValidationError as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc
        if pipeline is None:
            raise HTTPException(status_code=404, detail="Unknown pipeline")
        storage_manager = getattr(request.app.state, "pipeline_storage_manager", None)
        if not isinstance(storage_manager, PipelineStorageManager):
            return PipelineStorageResponse(pipeline_name=pipeline.name)

        settings = storage_settings_from_core_settings(await config_store.get_settings())
        storage_manager.configure(settings)
        limits = storage_limits_from_pipeline(pipeline, settings=settings)
        if purge:
            cleanup_result = await asyncio.to_thread(
                storage_manager.purge_pipeline,
                pipeline.name,
            )
        else:
            cleanup_result = await asyncio.to_thread(
                storage_manager.cleanup_pipeline,
                pipeline.name,
                limits=limits,
            )
        telemetry_store = getattr(request.app.state, "pipeline_telemetry_store", None)
        if telemetry_store is not None and cleanup_result.deleted_rel_paths:
            remove = getattr(telemetry_store, "remove_image_markers_by_rel_paths", None)
            if callable(remove):
                try:
                    remove(pipeline.name, cleanup_result.deleted_rel_paths)
                except Exception:
                    pass
        summary = await asyncio.to_thread(
            storage_manager.summarize_pipeline,
            pipeline.name,
            limits=limits,
        )
        return PipelineStorageResponse.model_validate(summary)

    @app.get(
        "/api/pipelines/telemetry/all/numeric",
        response_model=PipelinesTelemetryNumericOverviewResponse,
    )
    async def get_pipelines_telemetry_numeric_overview(
        request: Request,
        metric_id: list[str] | None = Query(default=None),
        pipeline_name: list[str] | None = Query(default=None),
        aggregation: str = Query(default="max"),
        window_seconds: int | None = Query(default=None, ge=1, le=30 * 24 * 60 * 60),
        point_limit: int = Query(default=720, ge=50, le=5000),
    ) -> PipelinesTelemetryNumericOverviewResponse:
        _require(request, action="core:pipelines:read")
        aggregation_name = _normalize_telemetry_aggregation(aggregation)
        metric_ids: list[str] = []
        for item in metric_id or DEFAULT_PIPELINES_TELEMETRY_METRICS:
            normalized = str(item or "").strip().lower()
            if normalized and normalized not in metric_ids:
                metric_ids.append(normalized)
        pipeline_names: list[str] = []
        for item in pipeline_name or []:
            normalized = str(item or "").strip()
            if normalized and normalized not in pipeline_names:
                pipeline_names.append(normalized)
        telemetry_store = getattr(request.app.state, "pipeline_telemetry_store", None)
        if telemetry_store is None or not metric_ids:
            return PipelinesTelemetryNumericOverviewResponse(aggregation=aggregation_name)

        def build_response(
            check_cancelled: Callable[[], None],
        ) -> PipelinesTelemetryNumericOverviewResponse:
            series: list[PipelineTelemetryAggregateNumericResponse] = []
            for metric_name in metric_ids:
                check_cancelled()
                snapshot = telemetry_store.snapshot_numeric_metric_aggregate(
                    metric_name,
                    aggregation=aggregation_name,
                    pipeline_names=(pipeline_names or None),
                    max_points=int(point_limit),
                    window_seconds=(int(window_seconds) if window_seconds is not None else None),
                    cancel_check=check_cancelled,
                )
                if snapshot is None:
                    series.append(
                        PipelineTelemetryAggregateNumericResponse(
                            metric_id=metric_name,
                            aggregation=aggregation_name,
                        )
                    )
                    continue
                series.append(PipelineTelemetryAggregateNumericResponse.model_validate(snapshot))
            return PipelinesTelemetryNumericOverviewResponse(
                aggregation=aggregation_name, series=series
            )

        return await _run_cancelable_request_work(
            request,
            build_response,
            limiter=request.app.state.pipeline_telemetry_read_limiters["aggregate_numeric"],
        )

    @app.get(
        "/api/pipelines/telemetry/all/image-markers",
        response_model=PipelinesTelemetryImageMarkersResponse,
    )
    async def get_pipelines_telemetry_image_markers(
        request: Request,
        aggregation: str = Query(default="max"),
        limit: int = Query(default=500, ge=1, le=MAX_IMAGE_MARKER_QUERY_LIMIT),
        node_id: str | None = Query(default=None),
        metric_id: str | None = Query(default=METRIC_STORE_IMAGE),
        pipeline_name: list[str] | None = Query(default=None),
        window_seconds: int | None = Query(default=None, ge=1, le=7 * 24 * 60 * 60),
    ) -> PipelinesTelemetryImageMarkersResponse:
        _require(request, action="core:pipelines:read")
        aggregation_name = _normalize_telemetry_aggregation(aggregation)
        telemetry_store = getattr(request.app.state, "pipeline_telemetry_store", None)
        if telemetry_store is None:
            return PipelinesTelemetryImageMarkersResponse(aggregation=aggregation_name)
        pipeline_names: list[str] = []
        for item in pipeline_name or []:
            normalized = str(item or "").strip()
            if normalized and normalized not in pipeline_names:
                pipeline_names.append(normalized)

        def build_response(
            check_cancelled: Callable[[], None],
        ) -> PipelinesTelemetryImageMarkersResponse:
            markers = telemetry_store.list_all_image_markers(
                limit=int(limit),
                node_id=(str(node_id or "").strip() or None),
                metric_id=(str(metric_id or "").strip() or None),
                pipeline_names=(pipeline_names or None),
                window_seconds=(int(window_seconds) if window_seconds is not None else None),
                cancel_check=check_cancelled,
            )
            check_cancelled()
            pipeline_count = len(
                {
                    str(item.get("pipeline_name") or "").strip()
                    for item in markers
                    if str(item.get("pipeline_name") or "").strip()
                }
            )
            return PipelinesTelemetryImageMarkersResponse(
                aggregation=aggregation_name,
                pipeline_count=int(pipeline_count),
                markers=[PipelineTelemetryImageMarker.model_validate(item) for item in markers],
            )

        return await _run_cancelable_request_work(
            request,
            build_response,
            limiter=request.app.state.pipeline_telemetry_read_limiters["aggregate_image_markers"],
        )

    @app.get(
        "/api/pipelines/{pipeline_name}/telemetry/numeric",
        response_model=PipelineTelemetryNumericResponse,
    )
    async def get_pipeline_telemetry_numeric(
        request: Request,
        pipeline_name: str,
        node_id: str = Query(min_length=1),
        metric_id: str = Query(min_length=1),
        window_seconds: int | None = Query(default=None, ge=1, le=30 * 24 * 60 * 60),
        point_limit: int = Query(default=720, ge=50, le=5000),
    ) -> PipelineTelemetryNumericResponse:
        _require(request, action="core:pipelines:read")
        config_store: ConfigStore = request.app.state.config_store
        try:
            pipeline = await config_store.get_pipeline(pipeline_name)
        except PipelineValidationError as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc
        if pipeline is None:
            raise HTTPException(status_code=404, detail="Unknown pipeline")
        telemetry_store = getattr(request.app.state, "pipeline_telemetry_store", None)
        if telemetry_store is None:
            return PipelineTelemetryNumericResponse(
                pipeline_name=pipeline.name,
                node_id=str(node_id),
                metric_id=str(metric_id),
            )

        def build_response(check_cancelled: Callable[[], None]) -> PipelineTelemetryNumericResponse:
            snapshot = telemetry_store.snapshot_numeric_metric(
                pipeline.name,
                node_id=str(node_id),
                metric_id=str(metric_id),
                max_points=int(point_limit),
                window_seconds=(int(window_seconds) if window_seconds is not None else None),
                cancel_check=check_cancelled,
            )
            if snapshot is None:
                return PipelineTelemetryNumericResponse(
                    pipeline_name=pipeline.name,
                    node_id=str(node_id),
                    metric_id=str(metric_id),
                )
            return PipelineTelemetryNumericResponse.model_validate(snapshot)

        return await _run_cancelable_request_work(
            request,
            build_response,
            limiter=request.app.state.pipeline_telemetry_read_limiters["pipeline_numeric"],
        )

    @app.get(
        "/api/pipelines/{pipeline_name}/telemetry/image-markers",
        response_model=PipelineTelemetryImageMarkersResponse,
    )
    async def get_pipeline_telemetry_image_markers(
        request: Request,
        pipeline_name: str,
        limit: int = Query(default=500, ge=1, le=MAX_IMAGE_MARKER_QUERY_LIMIT),
        node_id: str | None = Query(default=None),
        metric_id: str | None = Query(default=None),
        window_seconds: int | None = Query(default=None, ge=1, le=7 * 24 * 60 * 60),
    ) -> PipelineTelemetryImageMarkersResponse:
        _require(request, action="core:pipelines:read")
        config_store: ConfigStore = request.app.state.config_store
        try:
            pipeline = await config_store.get_pipeline(pipeline_name)
        except PipelineValidationError as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc
        if pipeline is None:
            raise HTTPException(status_code=404, detail="Unknown pipeline")
        telemetry_store = getattr(request.app.state, "pipeline_telemetry_store", None)
        if telemetry_store is None:
            return PipelineTelemetryImageMarkersResponse(pipeline_name=pipeline.name)

        def build_response(
            check_cancelled: Callable[[], None],
        ) -> PipelineTelemetryImageMarkersResponse:
            markers = telemetry_store.list_image_markers(
                pipeline.name,
                limit=int(limit),
                node_id=(str(node_id or "").strip() or None),
                metric_id=(str(metric_id or "").strip() or None),
                window_seconds=(int(window_seconds) if window_seconds is not None else None),
                cancel_check=check_cancelled,
            )
            check_cancelled()
            return PipelineTelemetryImageMarkersResponse(
                pipeline_name=pipeline.name,
                markers=[
                    PipelineTelemetryImageMarker.model_validate(
                        {**item, "pipeline_name": pipeline.name}
                    )
                    for item in markers
                ],
            )

        return await _run_cancelable_request_work(
            request,
            build_response,
            limiter=request.app.state.pipeline_telemetry_read_limiters["pipeline_image_markers"],
        )

    @app.put("/api/pipelines/{pipeline_name}", response_model=PipelineRead)
    async def replace_pipeline(request: Request, pipeline_name: str, body: PipelineEditRequest) -> Pipeline:
        _require(request, action="core:pipelines:write")
        config_store: ConfigStore = request.app.state.config_store
        compiler: PipelineGraphCompiler = request.app.state.pipeline_graph_compiler
        registry: OperatorRegistry = request.app.state.pipeline_operator_registry
        try:
            expected = await config_store.get_pipeline(pipeline_name)
            if expected is None:
                raise HTTPException(404, detail="Unknown pipeline")
            if body.revision is not None and body.revision != pipeline_revision(expected):
                raise HTTPException(409, detail="pipeline_revision_conflict")
            revision = body.revision
            body = Pipeline.model_validate(body.model_dump(exclude={"revision"}))
            if str(getattr(body, "editor_mode", "json")) == "python":
                source = str(getattr(body, "python_source", "") or "")
                if not source.strip():
                    raise HTTPException(
                        status_code=400,
                        detail="python_source is required when editor_mode='python'",
                    )
                try:
                    graph = compile_python_source_to_graph(
                        python_source=source,
                        pipeline_name=body.name,
                        registry=registry,
                        filename=f"<pipeline:{body.name}>",
                    )
                except PythonDslCompileError as exc:
                    raise HTTPException(status_code=400, detail=str(exc)) from exc
                body = body.model_copy(update={"graph": graph})
            # Operators opt in; old clients can still edit ordinary legacy pipelines.
            if revision is None and any(
                registered and "edit_precondition" in registered.definition.capabilities
                for pipeline in (expected, body)
                for nodes in [pipeline.graph.get("nodes", [])] if isinstance(nodes, (list, tuple))
                for node in nodes if isinstance(node, dict)
                for registered in [registry.get(str(node.get("operator", "")))]
            ):
                raise HTTPException(428, detail="pipeline_revision_required")
            await _validate_publish_video_host_affinity(config_store, body)
            _validate_client_pipeline(request, body)
            catalog = [item for item in await config_store.list_pipelines() if item.name not in {body.name, pipeline_name}] + [body]
            compiler.compile_many([body], catalog=catalog)
            saved = await config_store.replace_pipeline(pipeline_name, body, expected_pipeline=expected)
            await _emit_pipeline_lifecycle_event(
                request,
                "core.pipeline.saved",
                operation="replace",
                pipeline=saved,
                previous_name=pipeline_name if pipeline_name != saved.name else None,
            )
            saved = await _reload_pipeline_after_lifecycle_handlers(config_store, saved)
            orchestrator = getattr(request.app.state, "pipelines_orchestrator", None)
            if orchestrator is not None:
                try:
                    orchestrator.trigger_reload()
                except Exception:
                    pass
            return PipelineRead.from_pipeline(saved)
        except PipelineRevisionConflictError as exc:
            raise HTTPException(409, detail="pipeline_revision_conflict") from exc
        except GraphCompileError as exc:
            raise PipelineValidationError(str(exc)) from exc
        except PipelineValidationError as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc
        except PipelineAlreadyExistsError as exc:
            raise HTTPException(status_code=409, detail=str(exc)) from exc
        except KeyError as exc:
            raise HTTPException(status_code=404, detail="Unknown pipeline") from exc

    @app.patch(
        "/api/pipelines/{pipeline_name}/enabled",
        summary="Start or stop an existing graph without reading or replacing its configuration",
        openapi_extra={
            "x-toposync-example": {"enabled": True},
            "x-toposync-verify": "Check GET /api/pipelines/{pipeline_name}/stats for advancing frames. Enabled alone does not confirm video.",
        },
    )
    async def set_pipeline_enabled(request: Request, pipeline_name: str, body: PipelineActivation) -> dict:
        _require(request, action="core:pipelines:write")
        pipeline = await request.app.state.config_store.get_pipeline(pipeline_name)
        if not pipeline:
            raise HTTPException(404, "Unknown pipeline")
        if pipeline.editor_mode == "python" and _auth_context(request).agent_token and not _auth_context(request).agent_full:
            raise HTTPException(403, {"code": "agent_permission_required", "requires": ["full"]})
        if pipeline.enabled != body.enabled:
            edit = PipelineEditRequest(**pipeline.model_dump(), revision=pipeline_revision(pipeline))
            pipeline = await replace_pipeline(request, pipeline_name, edit.model_copy(update={"enabled": body.enabled}))
        return {"name": pipeline.name, "enabled": pipeline.enabled}

    @app.delete("/api/pipelines/{pipeline_name}", response_model=Pipeline)
    async def delete_pipeline(request: Request, pipeline_name: str) -> Pipeline:
        _require(request, action="core:pipelines:write")
        config_store: ConfigStore = request.app.state.config_store
        try:
            removed = await config_store.delete_pipeline(pipeline_name)
            telemetry_store = getattr(request.app.state, "pipeline_telemetry_store", None)
            if telemetry_store is not None:
                try:
                    telemetry_store.reset(removed.name)
                except Exception:
                    pass
            await _emit_pipeline_lifecycle_event(
                request,
                "core.pipeline.deleted",
                operation="delete",
                pipeline=removed,
            )
            orchestrator = getattr(request.app.state, "pipelines_orchestrator", None)
            if orchestrator is not None:
                try:
                    orchestrator.trigger_reload()
                except Exception:
                    pass
            if _auth_context(request).agent_scopes and "sensitive" not in _auth_context(request).agent_scopes:
                from toposync.runtime.pipelines.templates import build_pipeline_graph_v2

                empty = build_pipeline_graph_v2(graph_uid=removed.name, nodes=[], edges=[])
                return removed.model_copy(update={"graph": empty, "python_source": ""})
            return removed
        except PipelineValidationError as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc
        except KeyError as exc:
            raise HTTPException(status_code=404, detail="Unknown pipeline") from exc

    async def authorize_user_file(request: Request, path: str) -> Path:
        _require(request, action="core:files:read")
        base_dir = request.app.state.config_store.paths.files_dir.resolve()
        candidate = (base_dir / path).resolve()
        if not candidate.is_relative_to(base_dir) or not candidate.is_file():
            raise HTTPException(status_code=404, detail="File not found")
        if candidate.is_relative_to((base_dir / "pipelines" / "activity-media").resolve()):
            raise HTTPException(status_code=404, detail="File not found")
        principal = _auth_context(request).principal
        context = _auth_context(request)
        if context.agent_scopes and not context.agent_full:
            # A binary model upload is separate from notification and camera media.
            relative = candidate.relative_to(base_dir)
            if len(relative.parts) == 2 and candidate.suffix.lower() == ".glb":
                with candidate.open("rb") as model:
                    if model.read(4) == b"glTF":
                        return candidate
            if "images" not in context.agent_scopes:
                raise HTTPException(403, {"code": "agent_permission_required", "requires": ["images"]})
            if await preview_asset(request, relative):
                return candidate
        if not principal.bypass and principal.role != "owner" and not context.agent_full:
            if not await asyncio.to_thread(
                request.app.state.notifications.store.file_visible,
                candidate.relative_to(base_dir).as_posix(), read_filter=NotificationAccess(request),
            ):
                raise HTTPException(status_code=404, detail="File not found")
        return candidate

    from .runtime.composition_packages import install_composition_package_routes
    install_composition_package_routes(app, _require, authorize_file=authorize_user_file)

    @app.get("/api/composition", response_model=Composition)
    async def get_composition(request: Request, response: Response) -> Composition:
        _require(request, action="core:compositions:read")
        config_store: ConfigStore = request.app.state.config_store
        current = await config_store.get_active_composition()
        if _auth_context(request).agent_scopes:
            response.headers["ETag"] = etag(current)
        return current

    @app.put("/api/composition", response_model=Composition)
    async def put_composition(request: Request, composition: Composition, response: Response) -> Composition:
        _require(request, action="core:compositions:write")
        config_store: ConfigStore = request.app.state.config_store
        scopes = _auth_context(request).agent_scopes
        if not scopes:
            return await config_store.set_active_composition(composition)
        current = await config_store.get_active_composition()
        candidate = prepare_candidate(current, composition, request.headers.get("if-match"), scopes)
        try:
            saved = await config_store.set_active_composition(candidate, expected=current)
        except ValueError as exc:
            if str(exc) != "composition_revision_conflict":
                raise
            raise HTTPException(409, "Active composition changed. Read it again.") from exc
        response.headers["ETag"] = etag(saved)
        return saved

    @app.patch("/api/compositions/{composition_id}/meta", response_model=Composition)
    async def patch_composition_meta(
        request: Request, composition_id: str, body: PatchCompositionMetaRequest
    ) -> Composition:
        _require(request, action="core:compositions:write")
        config_store: ConfigStore = request.app.state.config_store
        if not set(body.changes).issubset(body.expected):
            raise HTTPException(status_code=400, detail="Expected values required for all changed keys")
        try:
            return await config_store.patch_composition_meta(
                composition_id, changes=body.changes, expected=body.expected
            )
        except KeyError as exc:
            raise HTTPException(status_code=404, detail="Unknown composition") from exc
        except ValueError as exc:
            raise HTTPException(status_code=409, detail=str(exc)) from exc

    @app.get(
        "/api/compositions",
        response_model=CompositionsIndexResponse,
        response_model_exclude_none=True,
        summary="List composition names and IDs without their contents",
        openapi_extra={**AGENT_READ, "x-toposync-action": "core:compositions:read"},
    )
    async def list_compositions(request: Request) -> CompositionsIndexResponse:
        _require(request, action="core:compositions:read")
        config_store: ConfigStore = request.app.state.config_store
        config = await config_store.get_config()
        return CompositionsIndexResponse(
            active_composition_id=config.active_composition_id,
            compositions=[CompositionSummary.from_composition(c) for c in config.compositions],
            first_space_pending=config.first_space_pending,
            can_manage=allowed(request, "core:compositions:manage"),
        )

    @app.get("/api/maps/compositions", response_model=list[Composition])
    async def geographic_compositions(request: Request) -> list[Composition]:
        _require(request, action="core:compositions:read")
        _active_id, compositions = await request.app.state.config_store.list_compositions()
        return [item.model_copy(update={"meta": {"georeference": item.meta.get("georeference")}})
                for item in compositions]

    @app.get("/api/maps/config")
    async def geographic_configuration(request: Request) -> dict:
        _require(request, action="core:compositions:read")
        settings = await request.app.state.config_store.get_settings()
        try:
            config = map_configuration(settings.core)
        except (ValueError, TypeError, KeyError) as exc:
            raise HTTPException(status_code=503, detail="map_configuration_invalid") from exc
        return {key: value for key, value in config.items() if key != "geocoding_url"}

    @app.post("/api/maps/search")
    async def geographic_search(request: Request, body: GeographicSearchRequest) -> list[dict]:
        _require(request, action="core:compositions:read")
        query = body.query.strip()
        if not query:
            raise HTTPException(status_code=400, detail="map_query_required")
        store = request.app.state.config_store
        try:
            config = map_configuration((await store.get_settings()).core)
            return await asyncio.to_thread(GeographicSearch(store.paths.data_dir / "geographic-search.sqlite3").search,
                                           config["geocoding_url"], query, body.language)
        except GeographicRateLimit as exc:
            raise HTTPException(status_code=429, detail="map_search_rate_limit", headers={"Retry-After": "2"}) from exc
        except (ValueError, TypeError, KeyError, OSError, sqlite3.Error) as exc:
            raise HTTPException(status_code=502, detail="map_search_unavailable") from exc

    @app.post("/api/compositions", response_model=Composition)
    async def create_composition(request: Request, body: CreateCompositionRequest) -> Composition:
        _require(request, action="core:compositions:manage")
        name = body.name.strip()
        if not name:
            raise HTTPException(status_code=400, detail="name is required")

        config_store: ConfigStore = request.app.state.config_store
        try:
            return await config_store.create_composition(name=name, composition_id=body.id)
        except ValueError as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc

    @app.post("/api/compositions/{composition_id}/activate", response_model=Composition)
    async def activate_composition(request: Request, composition_id: str) -> Composition:
        _require(request, action="core:compositions:manage")
        config_store: ConfigStore = request.app.state.config_store
        try:
            return await config_store.activate_composition(composition_id)
        except KeyError as exc:
            raise HTTPException(status_code=404, detail="Unknown composition") from exc

    @app.patch("/api/compositions/{composition_id}", response_model=Composition)
    async def rename_composition(
        request: Request, composition_id: str, body: RenameCompositionRequest
    ) -> Composition:
        _require(request, action="core:compositions:manage")
        name = body.name.strip()
        if not name:
            raise HTTPException(status_code=400, detail="name is required")

        config_store: ConfigStore = request.app.state.config_store
        try:
            return await config_store.rename_composition(composition_id, name=name, first_space=body.first_space)
        except ValueError as exc:
            if str(exc) != "first_space_changed":
                raise
            raise HTTPException(status_code=409, detail="first_space_changed") from exc
        except KeyError as exc:
            raise HTTPException(status_code=404, detail="Unknown composition") from exc

    @app.delete("/api/compositions/{composition_id}", response_model=DeleteCompositionResponse, response_model_exclude_none=True)
    async def delete_composition(
        request: Request, composition_id: str
    ) -> DeleteCompositionResponse:
        _require(request, action="core:compositions:manage")
        config_store: ConfigStore = request.app.state.config_store
        try:
            cfg: AppConfig = await config_store.delete_composition(composition_id)
        except KeyError as exc:
            raise HTTPException(status_code=404, detail="Unknown composition") from exc
        except ValueError as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc

        active = next(
            (c for c in cfg.compositions if c.id == cfg.active_composition_id), cfg.compositions[0]
        )
        return DeleteCompositionResponse(
            active_composition_id=cfg.active_composition_id,
            compositions=[CompositionSummary.from_composition(c) for c in cfg.compositions],
            active_composition=active,
        )

    @app.get("/extensions/{extension_id}/{path:path}")
    async def get_extension_asset(request: Request, extension_id: str, path: str) -> Response:
        _require(
            request,
            action="core:extension:use",
            resource_type="core:extension",
            resource_selector=extension_id,
        )
        ext_manager: ExtensionManager = request.app.state.extensions
        extension = ext_manager.get(extension_id)
        if extension is None:
            raise HTTPException(status_code=404, detail="Unknown extension")

        blob = await extension.read_static_asset(path)
        if blob is None:
            raise HTTPException(status_code=404, detail="Asset not found")

        return Response(
            content=blob,
            media_type=_guess_media_type(path),
            headers={"Cache-Control": "no-store"},
        )

    @app.get("/api/files/exists", response_model=FileExistsResponse)
    async def file_exists(request: Request, path: str) -> FileExistsResponse:
        _require(request, action="core:files:read")
        config_store: ConfigStore = request.app.state.config_store
        base_dir = config_store.paths.files_dir.resolve()
        candidate = (base_dir / path).resolve()

        if not candidate.is_relative_to(base_dir):
            return FileExistsResponse(exists=False)

        return FileExistsResponse(exists=candidate.is_file())

    @app.post("/api/files/upload", response_model=UploadFileResponse)
    async def upload_file(
        request: Request,
        file: UploadFile = File(...),
        dir: str | None = Form(default=None),
        filename: str | None = Form(default=None),
    ) -> UploadFileResponse:
        _require(request, action="core:files:write")
        config_store: ConfigStore = request.app.state.config_store
        context = _auth_context(request)
        restricted = bool(context.agent_scopes and not context.agent_full)
        dir_id = _safe_dir_id(dir)
        if restricted and not dir and "images" in context.agent_scopes:
            dir_id = f"kit-{context.agent_id}-{dir_id}"
        target_dir = config_store.paths.files_dir / dir_id
        target_dir.mkdir(parents=True, exist_ok=True)

        safe_name = _safe_filename(filename or file.filename, fallback="upload.bin")
        target_path = target_dir / safe_name
        if restricted and target_path.suffix.lower() not in {".glb", ".jpg", ".jpeg", ".png", ".webp"}:
            raise HTTPException(403, "Unsupported asset type for this kit")

        size = 0
        try:
            output_file = target_path.open("xb" if restricted else "wb")
        except FileExistsError as exc:
            raise HTTPException(409, "Asset already exists") from exc
        with output_file as f:
            while True:
                chunk = await file.read(1024 * 1024)
                if not chunk:
                    break
                size += len(chunk)
                f.write(chunk)
        await file.close()

        rel_path = f"{dir_id}/{safe_name}"
        return UploadFileResponse(
            dir=dir_id,
            path=rel_path,
            url=f"/files/{rel_path}",
            filename=safe_name,
            content_type=file.content_type,
            size_bytes=size,
        )

    @app.get("/files/{path:path}")
    async def get_user_file(request: Request, path: str) -> Response:
        candidate = await authorize_user_file(request, path)

        return FileResponse(
            path=candidate,
            media_type=_guess_media_type(candidate.name),
            headers={"Cache-Control": "no-store"},
        )

    @app.post("/api/events/{event_name}", response_model=EmitEventResponse, openapi_extra={
        "x-toposync-example": {"payload": {"device_id": "<device_id>", "action": "toggle"}},
        "x-toposync-verify": "For device.action_requested read /api/devices/{device_id} before and after. Do not retry a toggle after a timeout.",
    })
    async def emit_event(
        request: Request, event_name: str, body: EmitEventRequest
    ) -> EmitEventResponse:
        if not _event_is_allowed(event_name):
            raise HTTPException(status_code=403, detail="Event is not allowed for external emit")
        _require(
            request,
            action="core:events:emit",
            resource_type="core:event",
            resource_selector=event_name,
        )
        bus: EventBus = request.app.state.bus

        if event_name == "device.action_requested" and not isinstance(body.payload, dict):
            raise HTTPException(status_code=400, detail="payload must be an object")

        result = await bus.emit(event_name, body.payload, context=body.context)
        if isinstance(result.outcome, EventOutcome) and isinstance(
            result.outcome.exception, Exception
        ):
            raise result.outcome.exception

        return EmitEventResponse(
            payload=result.payload,
            result=result.result,
            prevented_default=result.prevented_default,
            stopped=result.stopped,
        )

    @app.get("/api/devices/{device_id}")
    async def get_device(request: Request, device_id: str) -> dict[str, Any]:
        _require(request, action="core:devices:read")
        store: DeviceStore = request.app.state.store
        return {"device_id": device_id, "state": store.peek(device_id)}

    @app.get(
        "/api/notifications",
        summary="List event history and notifications. Kits can include silent events with include_silent=true",
        openapi_extra={"x-toposync-verify": (
            "Use include_silent=true for kit history and pass next_cursor as before. "
            "Without images only id, type, priority, createdAt and updatedAt are available. "
            "Filter by time, priority or type."
        )},
    )
    async def list_notifications(
        request: Request,
        include_silent: bool = False,
        before: int | None = None,
        limit: int = 50,
        priority: list[str] | None = Query(default=None),
        notification_type: list[str] | None = Query(default=None, alias="type"),
        query: str | None = None,
        automatic_rule_id: str | None = Query(default=None, min_length=1, max_length=128),
        data_filter: str | None = Query(default=None, max_length=8192),
        created_after: float | None = Query(default=None, ge=0, allow_inf_nan=False),
        created_before: float | None = Query(default=None, ge=0, allow_inf_nan=False),
    ) -> dict[str, Any]:
        _require(request, action="core:notifications:read")
        if created_after is not None and created_before is not None and created_after >= created_before:
            raise HTTPException(422, "Notification time interval must have positive duration")
        from toposync.runtime.notifications.store import parse_data_filter
        try:
            filters = parse_data_filter(data_filter)
        except ValueError as exc:
            raise HTTPException(422, str(exc)) from exc
        scopes = _auth_context(request).agent_scopes
        metadata_only = bool(scopes and "images" not in scopes)
        if metadata_only and (query or filters or automatic_rule_id):
            raise HTTPException(403, {"code": "agent_permission_required", "requires": ["images"]})
        access = NotificationAccess(request)
        read_filter = access
        if automatic_rule_id is not None:
            from toposync.runtime.notifications.automatic_origin import matches_automatic_notice

            controller = request.app.state.automatic
            rule = controller.managed_rules.get(automatic_rule_id, {})
            selection = rule.get("summary", {}).get("notice_filter")
            if not selection and controller.available:
                return {"notifications": [], "next_cursor": None}
            # Suspended providers no longer discover rules. Historical origin and
            # the notification's own access scope are still verified below.
            selection = selection or {}
            if any(key in filters and filters[key] != value for key, value in selection.items()):
                return {"notifications": [], "next_cursor": None}
            try:
                filters = parse_data_filter({**filters, **selection})
            except ValueError as exc:
                raise HTTPException(422, str(exc)) from exc
            owner_id = controller._managed_owner(controller.state)

            def matches_selection(payload):
                return access(payload) and matches_automatic_notice(payload, automatic_rule_id, owner_id)

            read_filter = matches_selection

        runtime: NotificationsRuntime = request.app.state.notifications
        interpretation = None
        if query and (created_after is not None or created_before is not None):
            query, _ = resolve_history_time(query, None, explicit_range=True)
        if query and created_after is None and created_before is None:
            settings = await request.app.state.config_store.get_settings()
            query, interpretation = resolve_history_time(query, settings.core.get("timezone"))
            if interpretation and interpretation.get("reason"):
                return {"notifications": [], "next_cursor": None,
                        "search": {"mode": "literal", "status": "degraded", **interpretation}}
            if interpretation:
                created_after = interpretation["time_range"]["created_after"]
                created_before = interpretation["time_range"]["created_before"]

        def build_response(check_cancelled: Callable[[], None]) -> dict[str, Any]:
            items, next_cursor = runtime.list_sync(
                before=before,
                limit=limit,
                priorities=priority,
                types=notification_type,
                query=query,
                include_silent=include_silent and "v2" in scopes,
                data_filter=filters,
                created_after=created_after,
                created_before=created_before,
                read_filter=read_filter,
                cancel_check=check_cancelled,
            )
            if metadata_only:
                fields = ("id", "type", "priority", "createdAt", "updatedAt")
                items = [{key: item[key] for key in fields} for item in items]
            return {"notifications": items, "next_cursor": next_cursor,
                    **({"search": {"mode": "literal", "status": "ready", **interpretation}} if interpretation else {})}

        return await _run_cancelable_request_work(
            request,
            build_response,
            limiter=request.app.state.notification_read_limiters["list"],
        )

    @app.get("/api/notifications/data-options")
    async def notification_data_options(request: Request, field: str = Query(max_length=256), label_field: str = Query(max_length=256)) -> dict[str, Any]:
        _require(request, action="core:notifications:read")
        from toposync.runtime.notifications.store import parse_data_filter
        try:
            parse_data_filter({field: "value", label_field: "label"})
        except ValueError as exc:
            raise HTTPException(422, str(exc)) from exc
        def build_response(check_cancelled: Callable[[], None]) -> dict[str, Any]:
            return {"options": request.app.state.notifications.store.data_options(field, label_field, cancel_check=check_cancelled, read_filter=NotificationAccess(request))}
        return await _run_cancelable_request_work(request, build_response,
            limiter=request.app.state.notification_read_limiters["list"])

    @app.get(
        "/api/notifications/count",
        summary="Count visible notifications without their media or contents",
        openapi_extra={**AGENT_READ, "x-toposync-action": "core:notifications:read"},
    )
    async def count_notifications(request: Request) -> dict[str, Any]:
        _require(request, action="core:notifications:read")
        runtime: NotificationsRuntime = request.app.state.notifications

        def build_response(check_cancelled: Callable[[], None]) -> dict[str, Any]:
            return runtime.count_summary_sync(cancel_check=check_cancelled, read_filter=NotificationAccess(request), viewer_id=_auth_context(request).principal.user_id)

        return await _run_cancelable_request_work(
            request,
            build_response,
            limiter=request.app.state.notification_read_limiters["count"],
        )

    @app.post("/api/notifications/viewed")
    async def mark_notifications_viewed(request: Request) -> dict[str, Any]:
        _require(request, action="core:notifications:read")
        runtime: NotificationsRuntime = request.app.state.notifications
        return await runtime.mark_all_viewed(read_filter=NotificationAccess(request), viewer_id=_auth_context(request).principal.user_id)

    @app.get("/api/notifications/stream")
    async def notifications_stream(request: Request) -> StreamingResponse:
        _require(request, action="core:notifications:stream")
        runtime: NotificationsRuntime = request.app.state.notifications
        access = NotificationAccess(request)
        async def gen():
            q = runtime.broadcaster.subscribe()
            try:
                yield "retry: 1000\n\n"
                yield "event: ready\ndata: {}\n\n"
                while True:
                    try:
                        access.principal("core:notifications:stream")
                    except HTTPException:
                        break
                    if await request.is_disconnected():
                        break
                    try:
                        event = await asyncio.wait_for(q.get(), timeout=15)
                    except asyncio.TimeoutError:
                        yield ": ping\n\n"
                        continue
                    try:
                        access.principal("core:notifications:stream")
                    except HTTPException:
                        break
                    notification = event.get("notification") if isinstance(event, dict) else None
                    if notification is None:
                        if isinstance(event, dict) and event.get("op") == "invalidate" and await runtime.event_visible(event, read_filter=access):
                            yield f'data: {json.dumps({"op": "invalidate", "notification_id": event["notification_id"]})}\n\n'
                        if isinstance(event, dict) and event.get("op") == "resync" and await runtime.event_visible(event, read_filter=access):
                            yield 'data: {"op":"resync"}\n\n'
                        continue
                    if not await runtime.event_visible(event, read_filter=access):
                        continue
                    if _auth_context(request).agent_scopes:
                        event = project(event, _auth_context(request).agent_scopes)
                    yield f"data: {json.dumps(event, ensure_ascii=False)}\n\n"
            except asyncio.CancelledError:
                raise
            finally:
                runtime.broadcaster.unsubscribe(q)

        return _NotificationStreamingResponse(
            gen(),
            media_type="text/event-stream",
            headers={"Cache-Control": "no-cache, no-transform", "X-Accel-Buffering": "no"},
        )

    @app.get("/api/notifications/{notification_id}/stream")
    async def notification_stream(
        request: Request, notification_id: str, include_ephemeral_image: bool = False
    ) -> StreamingResponse:
        _require(request, action="core:notifications:stream")
        runtime: NotificationsRuntime = request.app.state.notifications
        wanted = notification_id.strip()
        if not wanted:
            raise HTTPException(status_code=400, detail="notification_id is required")

        if await runtime.get(wanted, read_filter=NotificationAccess(request)) is None:
            raise HTTPException(status_code=404, detail="Unknown notification")

        if include_ephemeral_image and runtime.broadcaster.ephemeral_image_stream_count >= 16:
            raise HTTPException(status_code=429, detail="Too many ephemeral image streams")

        access = NotificationAccess(request)
        async def gen():
            # Allocate only once streaming begins. A cancelled response whose
            # iterator never starts must not reserve live-image capacity.
            try:
                q = runtime.broadcaster.subscribe(
                    notification_id=wanted, include_ephemeral_image=include_ephemeral_image
                )
            except ValueError:
                yield 'event: error\ndata: {"code":"ephemeral_image_stream_limit"}\n\n'
                return
            try:
                yield "retry: 1000\n\n"
                yield "event: ready\ndata: {}\n\n"
                while True:
                    try:
                        access.principal("core:notifications:stream")
                    except HTTPException:
                        break
                    if await request.is_disconnected():
                        break
                    try:
                        event = await asyncio.wait_for(q.get(), timeout=15)
                    except asyncio.TimeoutError:
                        yield ": ping\n\n"
                        continue
                    notif = event.get("notification") if isinstance(event, dict) else None
                    if isinstance(notif, dict) and str(notif.get("id") or "") != wanted:
                        continue
                    try:
                        access.principal("core:notifications:stream")
                    except HTTPException:
                        break
                    notification = event.get("notification") if isinstance(event, dict) else None
                    if notification is None:
                        if isinstance(event, dict) and event.get("op") == "invalidate" and await runtime.event_visible(event, read_filter=access):
                            yield f'data: {json.dumps({"op": "invalidate", "notification_id": event["notification_id"]})}\n\n'
                        if isinstance(event, dict) and event.get("op") == "resync" and await runtime.event_visible(event, read_filter=access):
                            yield 'data: {"op":"resync"}\n\n'
                        continue
                    if not await runtime.event_visible(event, read_filter=access):
                        continue
                    if _auth_context(request).agent_scopes:
                        event = project(event, _auth_context(request).agent_scopes)
                    yield f"data: {json.dumps(event, ensure_ascii=False)}\n\n"
            except asyncio.CancelledError:
                raise
            finally:
                runtime.broadcaster.unsubscribe(q)

        return _NotificationStreamingResponse(
            gen(),
            media_type="text/event-stream",
            headers={"Cache-Control": "no-store, no-transform", "X-Accel-Buffering": "no"},
        )

    @app.get("/api/notifications/{notification_id}")
    async def get_notification(request: Request, notification_id: str) -> dict[str, Any]:
        _require(request, action="core:notifications:read")
        runtime: NotificationsRuntime = request.app.state.notifications

        def build_response(check_cancelled: Callable[[], None]) -> dict[str, Any]:
            notif = runtime.get_sync(notification_id, cancel_check=check_cancelled, read_filter=NotificationAccess(request))
            if notif is None:
                raise HTTPException(status_code=404, detail="Unknown notification")
            return notif

        return await _run_cancelable_request_work(
            request,
            build_response,
            limiter=request.app.state.notification_read_limiters["detail"],
        )

    install_activity_routes(app)

    frontend_dir = _resolve_frontend_dir()
    if frontend_dir:
        index_path = frontend_dir / "index.html"
        app.state.frontend_dir = frontend_dir

        @app.middleware("http")
        async def spa_fallback(
            request: Request,
            call_next: Callable[[Request], Awaitable[Response]],
        ) -> Response:
            if request.method in {"GET", "HEAD"} and request.url.path in {"/", "/index.html"}:
                return _render_frontend_index(index_path, request)

            response = await call_next(request)
            if response.status_code != 404:
                path = request.url.path
                if (
                    request.method in {"GET", "HEAD"}
                    and response.status_code < 400
                    and path not in {"/", "/index.html"}
                    and not path.startswith(("/api", "/extensions", "/files"))
                ):
                    response.headers["Cache-Control"] = "no-cache"
                return response

            if request.method not in {"GET", "HEAD"}:
                return response

            path = request.url.path
            if path.startswith(("/api", "/extensions", "/files")):
                return response

            accept = request.headers.get("accept", "")
            if "text/html" not in accept:
                return response

            return _render_frontend_index(index_path, request)

    return app
