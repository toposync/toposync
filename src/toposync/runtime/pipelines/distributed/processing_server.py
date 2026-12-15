from __future__ import annotations

import asyncio
import base64
import hmac
import json
import logging
import os
import uuid
from collections import deque
from collections.abc import Callable
from dataclasses import dataclass
from typing import Any, Literal

from fastapi import FastAPI, File, Form, HTTPException, Request, UploadFile
from pydantic import BaseModel, Field
from starlette.responses import Response, StreamingResponse

from toposync.extensions import run_extension_shutdown_callbacks
from toposync.extensions.manager import ExtensionManager, register_extension_services
from toposync.runtime.automatic import result_producers, suspended_graph
from toposync.runtime.config_api import install_config_error_handler
from toposync.runtime.config_store import AppSettings, ConfigStore, Pipeline, UserDataPaths
from toposync.runtime.event_bus import EventBus
from toposync.runtime.extension_management import disabled_extension_ids_from_settings
from toposync.runtime.notifications.events import EventBroadcaster
from toposync.runtime.services import ServiceRegistry
from toposync.runtime.processing_diagnostics import collect_processing_server_diagnostics

from ..builtins import register_builtin_operators
from ..compiler import PipelineGraphCompiler
from ..execution import PipelineRuntimeDependencies
from ..execution_scheduler import ExecutionScheduler
from ..observability import OBSERVABILITY_BATCH_EVENT_TYPE, PROJECTED_PACKET_EVENT_TYPE
from ..operator_registry import OperatorRegistry
from ..shared_runtime import PipelineBundleRuntime
from ..runtime import ArtifactMemoryCounter
from ..step_snapshots import PipelineStepSnapshotStore
from ..telemetry import (
    PipelineTelemetryStore,
    create_default_pipeline_telemetry_disk_checkpoint,
    create_default_pipeline_telemetry_store,
)
from .orchestrator import MANAGED_EXTENSION_SETTINGS_CAPABILITY
from .plan import build_distributed_graphs, required_operator_configs, required_transport_capabilities
from .stream_contract import (
    PRIVATE_EVENT_MAX_BYTES, PRIVATE_REPLAY_MAX_BYTES, PRIVATE_STREAM_CAPABILITY,
    PRIVATE_STREAM_MAX_CONNECTIONS, ProcessingContinuityError,
)
from .transport import PROCESSING_READY_EVENT_TYPE


logger = logging.getLogger("toposync.processing")


class ProcessingEventBroadcaster(EventBroadcaster):
    @classmethod
    def _bounded_event(cls, event: dict[str, Any]) -> dict[str, Any]:
        # Processing uses its own artifact limits and cannot consume a notification resync.
        return event


def _env_float(name: str, default: float) -> float:
    raw = str(os.getenv(name, "")).strip()
    if not raw:
        return default
    try:
        value = float(raw)
    except ValueError:
        return default
    return value if value > 0 else default


def _env_int(name: str, default: int, *, min_value: int, max_value: int) -> int:
    raw = str(os.getenv(name, "")).strip()
    if not raw:
        return int(default)
    try:
        value = int(raw)
    except ValueError:
        return int(default)
    return max(int(min_value), min(int(max_value), value))


class ProcessingSettings(AppSettings):
    # Missing on earlier origins. Only explicit values can then be updated.
    managed_extension_ids: list[str] | None = None


class ProcessingConfig(BaseModel):
    required_operator_configs: dict[str, str] = Field(default_factory=dict, max_length=256)
    required_capabilities: list[str] = Field(default_factory=list, max_length=16)
    pipelines: list[Pipeline] = Field(default_factory=list)
    settings: ProcessingSettings | None = None


class ProcessingConfigRelease(BaseModel):
    stream_instance_id: str = Field(min_length=1, max_length=64)


class ProcessingAck(BaseModel):
    last_event_id: int = Field(default=0, ge=0)
    event_epoch: str = Field(default="", max_length=128)
    stream_instance_id: str | None = Field(default=None, max_length=64)


class ProcessingVisionManifestImportRequest(BaseModel):
    manifest_text: str = ""
    artifact_path: str = ""
    replace_existing: bool = False
    imported_by: dict[str, Any] = Field(default_factory=dict)


class ProcessingVisionCustomOnnxRequest(BaseModel):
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


class ProcessingVisionHuggingFaceProbeRequest(BaseModel):
    repo: str = ""
    revision: str = ""


class ProcessingVisionHuggingFaceInspectRequest(BaseModel):
    repo_id: str = ""
    revision: str = ""
    onnx_filename: str = ""
    task: Literal["classification", "detection", "segmentation"] = "detection"


class ProcessingVisionHuggingFaceExportRequest(BaseModel):
    repo_id: str = ""
    revision: str = ""
    task: Literal["classification", "detection", "segmentation"] = "detection"
    recipe_id: str = ""
    acknowledge_upstream_terms: bool = False


class ProcessingVisionHuggingFaceImportRequest(BaseModel):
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


class ProcessingVisionModelInstallRequest(BaseModel):
    force: bool = False
    mode: str = ""
    acknowledge_upstream_terms: bool = False
    requested_by: dict[str, Any] = Field(default_factory=dict)


class ProcessingVisionBuilderCleanupRequest(BaseModel):
    model_id: str
    acknowledge_cleanup: bool = False


class ProcessingVisionRuntimeProbeRequest(BaseModel):
    provider: Literal[
        "CPUExecutionProvider", "CUDAExecutionProvider", "DmlExecutionProvider"
    ] = "CPUExecutionProvider"


@dataclass(slots=True)
class _ActiveBundle:
    runtime: PipelineBundleRuntime
    pipelines: list[Pipeline]


class ProcessingServerRuntime:
    def __init__(
        self,
        *,
        config_store: ConfigStore,
        services: ServiceRegistry,
        operator_registry: OperatorRegistry,
        compiler: PipelineGraphCompiler,
        pipeline_telemetry_store: PipelineTelemetryStore | None = None,
        max_recent_events: int = 2500,
        max_replay_events: int = 500,
        can_share_settings: Callable[[str], bool] | None = None,
    ) -> None:
        self._config_store = config_store
        self._can_share_settings = can_share_settings
        self._services = services
        self._registry = operator_registry
        self._compiler = compiler
        self._execution_scheduler = ExecutionScheduler()
        self._pipeline_telemetry_store = pipeline_telemetry_store
        self._snapshot_store = PipelineStepSnapshotStore(files_dir=config_store.paths.files_dir)
        self.broadcaster = ProcessingEventBroadcaster(max_queue_size=500)
        self._recent_events: deque[dict[str, Any]] = deque(maxlen=max(200, int(max_recent_events)))
        self._replay_events: deque[dict[str, Any]] = deque(maxlen=max(50, int(max_replay_events)))
        self._event_seq = 0
        self._event_epoch = uuid.uuid4().hex
        self._stream_instance_id = uuid.uuid4().hex
        self._private_mode = False
        self._private_error: str | None = None
        self._private_connections = 0
        self._private_payloads: dict[int, str] = {}
        self._replay_bytes = 0
        self._private_event_max_bytes = PRIVATE_EVENT_MAX_BYTES
        self._private_replay_max_bytes = PRIVATE_REPLAY_MAX_BYTES
        self._config_lock = asyncio.Lock()
        self._last_acked_event_id = 0
        self._active: _ActiveBundle | None = None
        self._loop: asyncio.AbstractEventLoop | None = None
        self._observability_buffer: deque[dict[str, Any]] = deque()
        self._observability_flush_handle: asyncio.TimerHandle | None = None
        self._observability_flush_interval_s = (
            _env_float(
                "TOPOSYNC_PROCESSING_OBSERVABILITY_FLUSH_INTERVAL_MS",
                1000.0,
            )
            / 1000.0
        )
        self._observability_batch_size = _env_int(
            "TOPOSYNC_PROCESSING_OBSERVABILITY_BATCH_SIZE",
            200,
            min_value=1,
            max_value=10_000,
        )
        self._observability_max_buffer = _env_int(
            "TOPOSYNC_PROCESSING_OBSERVABILITY_MAX_BUFFER",
            10_000,
            min_value=100,
            max_value=1_000_000,
        )
        self._observability_emitted_batches = 0
        self._observability_emitted_records = 0
        self._observability_dropped_records = 0

    def start(self) -> None:
        if self._loop is not None:
            return
        self._loop = asyncio.get_running_loop()

    async def stop(self, *, shutdown_scheduler: bool = True) -> None:
        active = self._active
        self._active = None
        if active is not None:
            try:
                await active.runtime.stop()
            except Exception:
                pass
        if shutdown_scheduler:
            await self._execution_scheduler.shutdown()
        self._recent_events.clear()
        self._replay_events.clear()
        self._private_payloads.clear()
        self._replay_bytes = 0
        self._private_error = None
        self._stream_instance_id = uuid.uuid4().hex
        self.broadcaster.publish({"event_type": "stream_reset"})
        self._private_mode = False
        self._event_seq = 0
        self._last_acked_event_id = 0
        self._cancel_observability_flush()
        self._observability_buffer.clear()
        self._event_epoch = uuid.uuid4().hex
        # Wake existing subscribers when configuration resets the counter even
        # if the new bundle will not produce another packet.
        self.broadcaster.publish(self.ready_event())

    def ready_event(self) -> dict[str, Any]:
        return {"event_type": PROCESSING_READY_EVENT_TYPE, "event_epoch": self._event_epoch}

    def status(self) -> dict[str, Any]:
        active = self._active
        return {
            "active": bool(active),
            "pipelines": [p.name for p in (active.pipelines if active else [])],
            "runtime": active.runtime.snapshot() if active else None,
            "last_event_id": self._event_seq,
            "event_epoch": self._event_epoch,
            "last_acked_event_id": self._last_acked_event_id,
            "recent_events": len(self._recent_events),
            "replay_events": len(self._replay_events),
            "stream_instance_id": self._stream_instance_id,
            "private_stream": {
                "enabled": self._private_mode,
                "replay_bytes": self._replay_bytes,
                "max_replay_bytes": self._private_replay_max_bytes,
                "max_event_bytes": self._private_event_max_bytes,
                "connections": self._private_connections,
                "continuity_error": self._private_error,
            },
            "observability": {
                "buffered_records": len(self._observability_buffer),
                "emitted_batches": self._observability_emitted_batches,
                "emitted_records": self._observability_emitted_records,
                "dropped_records": self._observability_dropped_records,
                "batch_size": self._observability_batch_size,
                "flush_interval_s": self._observability_flush_interval_s,
                "max_buffer": self._observability_max_buffer,
            },
        }

    async def apply_config(self, payload: dict[str, Any]) -> None:
        parsed = ProcessingConfig.model_validate(payload)
        async with self._config_lock:
            if parsed.settings is not None:
                managed = parsed.settings.managed_extension_ids
                origin_ids = set(parsed.settings.extensions if managed is None else managed)

                def preserve_local(identifier: str) -> bool:
                    return (
                        identifier not in origin_ids
                        or self._can_share_settings is None
                        or not self._can_share_settings(identifier)
                    )

                await self._config_store.replace_settings(
                    parsed.settings, preserve_extension_settings=preserve_local, preserve_local_core=True,
                )
            producers = result_producers(parsed.pipelines)
            desired = [p for p in parsed.pipelines if p.enabled and not suspended_graph(p.graph, producers)]
            await self._reconcile(desired)

    async def release_config(self, stream_instance_id: str) -> bool:
        async with self._config_lock:
            if stream_instance_id != self._stream_instance_id:
                return False
            await self._reconcile([])
            return True

    async def _reconcile(self, desired: list[Pipeline]) -> None:
        active = self._active
        if active is not None:
            existing_sig = json.dumps(
                [p.model_dump(mode="json") for p in active.pipelines], sort_keys=True
            )
        else:
            existing_sig = ""
        desired_sig = json.dumps([p.model_dump(mode="json") for p in desired], sort_keys=True)
        if desired_sig == existing_sig:
            return

        loop = self._loop
        if loop is None:
            return
        await self._apply(desired)

    async def _apply(self, desired: list[Pipeline]) -> None:
        await self.stop(shutdown_scheduler=False)
        self._private_mode = "private_artifacts_v1" in required_transport_capabilities(desired, self._registry)
        if not desired:
            return

        processing_pipelines: list[Pipeline] = []
        for pipeline in desired:
            graphs = build_distributed_graphs(pipeline, self._registry)
            if graphs.processing_graph is None:
                continue
            processing_pipelines.append(
                Pipeline(
                    name=f"{pipeline.name}__processing",
                    graph=graphs.processing_graph,
                ),
            )

        if not processing_pipelines:
            return

        report = self._compiler.compile_many(processing_pipelines)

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
        deps = PipelineRuntimeDependencies(
            config_store=self._config_store,
            services=self._services,
            logger=logger,
            files_dir=self._config_store.paths.files_dir,
            pipeline_snapshot_store=self._snapshot_store,
            processing_emit_projected_event=self._emit_projected_event,
            pipeline_telemetry_store=self._pipeline_telemetry_store,
            pipeline_observability_sink=self._enqueue_observability_record,
            execution_scheduler=self._execution_scheduler,
            artifact_max_bytes_per_packet=artifact_max_bytes_per_packet,
            artifact_max_total_bytes_per_pipeline=artifact_max_total_bytes_per_pipeline,
            artifact_global_counter=artifact_global_counter,
        )
        bundle = PipelineBundleRuntime(
            report=report,
            registry=self._registry,
            dependencies=deps,
            bundle_name="processing_bundle",
        )
        await bundle.start()
        self._active = _ActiveBundle(runtime=bundle, pipelines=list(desired))

    async def _emit_projected_event(self, event: dict[str, Any]) -> None:
        if not isinstance(event, dict):
            return
        pipeline_name = str(event.get("pipeline_name") or "").strip()
        if not pipeline_name:
            return
        target_node_id = str(event.get("target_node_id") or "").strip()
        if not target_node_id:
            return

        enriched = dict(event)
        enriched["event_type"] = PROJECTED_PACKET_EVENT_TYPE
        self._publish_processing_event(
            enriched,
            recent={
                "pipeline_name": pipeline_name,
                "target_node_id": target_node_id,
                "target_port": str(event.get("target_port") or "in"),
            },
        )

    def _publish_processing_event(
        self,
        event: dict[str, Any],
        *,
        recent: dict[str, Any] | None = None,
    ) -> None:
        if not isinstance(event, dict):
            return
        self._event_seq += 1
        enriched = dict(event)
        event_type = str(enriched.get("event_type") or PROJECTED_PACKET_EVENT_TYPE).strip()
        enriched["event_type"] = event_type
        enriched["event_id"] = self._event_seq
        enriched["event_epoch"] = self._event_epoch
        summary = dict(recent or {})
        summary["event_id"] = self._event_seq
        summary["event_type"] = event_type
        self._recent_events.append(summary)
        if self._private_mode:
            if self._private_error:
                return
            serialized = json.dumps(enriched, ensure_ascii=True, separators=(",", ":"))
            if len(serialized) > self._private_event_max_bytes:
                self._private_error = "event_size_limit_exceeded"
                self.broadcaster.publish({"event_id": self._event_seq})
                return
            while self._replay_events and (
                len(self._replay_events) >= self._replay_events.maxlen
                or self._replay_bytes + len(serialized) > self._private_replay_max_bytes
            ):
                self._discard_replay_first()
            if len(serialized) > self._private_replay_max_bytes:
                self._private_error = "replay_size_limit_exceeded"
                self.broadcaster.publish({"event_id": self._event_seq})
                return
            self._private_payloads[self._event_seq] = serialized
            self._replay_bytes += len(serialized)
            # Assinantes retêm só identificadores; o corpo tem um único dono no replay.
            self._replay_events.append({"event_id": self._event_seq})
            self.broadcaster.publish({"event_id": self._event_seq})
        else:
            self._replay_events.append(enriched)
            self.broadcaster.publish(enriched)

    def _discard_replay_first(self) -> None:
        event = self._replay_events.popleft()
        serialized = self._private_payloads.pop(int(event["event_id"]), None)
        if serialized is not None:
            self._replay_bytes -= len(serialized)

    def next_private_event(self, after: int, stream_instance_id: str) -> str | None:
        if stream_instance_id != self._stream_instance_id:
            raise ProcessingContinuityError("processing_stream_restarted")
        if not self._private_mode:
            raise ProcessingContinuityError("private_stream_disabled")
        if self._private_error:
            raise ProcessingContinuityError(self._private_error)
        if after > self._event_seq or after < self._last_acked_event_id:
            raise ProcessingContinuityError("replay_cursor_unavailable")
        if after == self._event_seq:
            return None
        serialized = self._private_payloads.get(after + 1)
        if serialized is None:
            raise ProcessingContinuityError("replay_gap")
        return serialized

    def _enqueue_observability_record(self, record: dict[str, Any]) -> None:
        if not isinstance(record, dict):
            return
        while len(self._observability_buffer) >= self._observability_max_buffer:
            self._observability_buffer.popleft()
            self._observability_dropped_records += 1
        self._observability_buffer.append(dict(record))
        if len(self._observability_buffer) >= self._observability_batch_size:
            self._cancel_observability_flush()
            self._flush_observability()
            return
        self._schedule_observability_flush()

    def _schedule_observability_flush(self) -> None:
        if self._observability_flush_handle is not None:
            return
        loop = self._loop
        if loop is None or loop.is_closed():
            return
        self._observability_flush_handle = loop.call_later(
            max(0.001, float(self._observability_flush_interval_s)),
            self._flush_observability,
        )

    def _cancel_observability_flush(self) -> None:
        handle = self._observability_flush_handle
        self._observability_flush_handle = None
        if handle is not None:
            handle.cancel()

    def _flush_observability(self) -> None:
        self._observability_flush_handle = None
        if not self._observability_buffer:
            return
        records: list[dict[str, Any]] = []
        while self._observability_buffer and len(records) < self._observability_batch_size:
            records.append(self._observability_buffer.popleft())
        if not records:
            return
        self._observability_emitted_batches += 1
        self._observability_emitted_records += len(records)
        self._publish_processing_event(
            {
                "event_type": OBSERVABILITY_BATCH_EVENT_TYPE,
                "schema_version": 1,
                "records": records,
            },
            recent={"record_count": len(records)},
        )
        if self._observability_buffer:
            self._schedule_observability_flush()

    def replay_after(self, last_event_id: int, *, event_epoch: str = "") -> list[dict[str, Any]]:
        if self._private_mode:
            raise ProcessingContinuityError("Private replay must be read one event at a time")
        after = max(0, int(last_event_id))
        if event_epoch and event_epoch != self._event_epoch:
            after = 0
        if after <= 0:
            return list(self._replay_events)
        out: list[dict[str, Any]] = []
        for rec in self._replay_events:
            try:
                rid = int(rec.get("event_id") or 0)
            except Exception:
                rid = 0
            if rid > after:
                out.append(rec)
        return out

    def ack(self, last_event_id: int, *, event_epoch: str = "", stream_instance_id: str | None = None) -> None:
        if not self._private_mode and event_epoch and event_epoch != self._event_epoch:
            return
        acked = max(0, int(last_event_id))
        if self._private_mode or stream_instance_id is not None:
            if stream_instance_id != self._stream_instance_id:
                raise ProcessingContinuityError("processing_stream_restarted")
            if acked > self._event_seq:
                raise ProcessingContinuityError("ack_ahead_of_stream")
        if acked <= self._last_acked_event_id:
            return
        self._last_acked_event_id = acked
        while self._replay_events:
            try:
                rid = int(self._replay_events[0].get("event_id") or 0)
            except Exception:
                rid = 0
            if rid <= acked:
                self._discard_replay_first()
                continue
            break

    @property
    def last_acked_event_id(self) -> int:
        return self._last_acked_event_id

    @property
    def telemetry_store(self) -> PipelineTelemetryStore | None:
        return self._pipeline_telemetry_store


def create_processing_app() -> FastAPI:
    app = FastAPI(title="Toposync Processing Server", version="0.1.0")
    install_config_error_handler(app)
    bus = EventBus()
    services = ServiceRegistry()
    operator_registry = OperatorRegistry()
    register_builtin_operators(operator_registry)
    pipeline_compiler = PipelineGraphCompiler(operator_registry)
    config_store = ConfigStore(paths=UserDataPaths.resolve())

    runtime = ProcessingServerRuntime(
        config_store=config_store,
        services=services,
        operator_registry=operator_registry,
        compiler=pipeline_compiler,
        pipeline_telemetry_store=create_default_pipeline_telemetry_store(),
        can_share_settings=lambda identifier: app.state.extensions.can_share_settings(identifier),
    )
    telemetry_checkpoint = None

    def _processing_basic_auth() -> tuple[str, str] | None:
        username = str(os.getenv("TOPOSYNC_PROCESSING_USERNAME") or "").strip()
        password = str(os.getenv("TOPOSYNC_PROCESSING_PASSWORD") or "").strip()
        if not username and not password:
            return None
        return (username, password)

    @app.middleware("http")
    async def _basic_auth(request: Request, call_next):  # noqa: ANN001
        expected = _processing_basic_auth()
        if expected is None:
            return await call_next(request)

        expected_user, expected_pass = expected
        header = str(request.headers.get("authorization") or "")
        if header.lower().startswith("basic "):
            token = header.split(" ", 1)[1].strip()
            decoded = ""
            try:
                decoded = base64.b64decode(token).decode("utf-8")
            except Exception:
                decoded = ""
            provided_user, _, provided_pass = decoded.partition(":")
            if hmac.compare_digest(provided_user, expected_user) and hmac.compare_digest(
                provided_pass, expected_pass
            ):
                return await call_next(request)

        return Response(
            status_code=401, headers={"WWW-Authenticate": "Basic"}, content="Unauthorized"
        )

    @app.on_event("startup")
    async def _startup() -> None:
        nonlocal telemetry_checkpoint
        os.environ.setdefault("TOPOSYNC_ROLE", "processing")
        config = await config_store.load()
        register_extension_services(services, config_store, operator_registry)
        runtime.start()
        telemetry_checkpoint = create_default_pipeline_telemetry_disk_checkpoint(
            runtime.telemetry_store,
            data_dir=config_store.paths.data_dir,
        )
        app.state.pipeline_telemetry_checkpoint = telemetry_checkpoint
        if telemetry_checkpoint is not None:
            try:
                await telemetry_checkpoint.load()
            except Exception as exc:  # noqa: BLE001
                logger.warning("Failed to load telemetry checkpoint: %s", exc)
            try:
                telemetry_checkpoint.start()
            except Exception as exc:  # noqa: BLE001
                logger.warning("Failed to start telemetry checkpoint loop: %s", exc)

        ext_manager = ExtensionManager(
            group="toposync.extensions",
            disabled_extension_ids=disabled_extension_ids_from_settings(config.settings),
        )
        app.state.bus = bus
        app.state.services = services
        app.state.config_store = config_store
        app.state.pipeline_operator_registry = operator_registry
        app.state.pipeline_graph_compiler = pipeline_compiler
        await ext_manager.load(app=app, bus=bus, services=services)
        app.state.extensions = ext_manager

    @app.on_event("shutdown")
    async def _shutdown() -> None:
        try:
            await runtime.stop()
        finally:
            await run_extension_shutdown_callbacks(app)
            if telemetry_checkpoint is not None:
                try:
                    await telemetry_checkpoint.close()
                except Exception:
                    pass

    @app.post("/api/processing/config")
    async def set_processing_config(body: ProcessingConfig) -> dict[str, Any]:
        if required_operator_configs(body.pipelines, operator_registry) != body.required_operator_configs:
            raise HTTPException(status_code=409, detail="Processing operator configuration is incompatible")
        required = required_transport_capabilities(body.pipelines, operator_registry)
        if "private_artifacts_v1" in required:
            required.add(PRIVATE_STREAM_CAPABILITY)
        if required:
            if not all(_processing_basic_auth() or ()) or _processing_basic_auth() is None:
                raise HTTPException(
                    status_code=409, detail="Private artifacts require processing authentication"
                )
            if not required.issubset(set(body.required_capabilities)):
                raise HTTPException(
                    status_code=409, detail="Origin did not negotiate the private artifact protocol"
                )
        supported = {"private_artifacts_v1", PRIVATE_STREAM_CAPABILITY, MANAGED_EXTENSION_SETTINGS_CAPABILITY}
        if set(body.required_capabilities) - supported:
            raise HTTPException(status_code=409, detail="Unsupported transport capability")
        managed = body.settings is not None and body.settings.managed_extension_ids is not None
        if managed != (MANAGED_EXTENSION_SETTINGS_CAPABILITY in body.required_capabilities):
            raise HTTPException(status_code=409, detail="Extension settings management contract is incomplete")
        await runtime.apply_config(body.model_dump(mode="json"))
        return {"ok": True, "stream_instance_id": runtime._stream_instance_id}

    @app.post("/api/processing/config/release")
    async def release_processing_config(body: ProcessingConfigRelease) -> dict[str, bool]:
        if not await runtime.release_config(body.stream_instance_id):
            raise HTTPException(status_code=409, detail="Processing configuration instance changed")
        return {"ok": True}

    @app.get("/api/processing/status")
    async def get_processing_status() -> dict[str, Any]:
        status = runtime.status()
        status["operator_config_signatures"] = operator_registry.remote_config_signatures()
        status["transport_capabilities"] = [MANAGED_EXTENSION_SETTINGS_CAPABILITY]
        if _processing_basic_auth() and all(_processing_basic_auth()):
            status["transport_capabilities"].extend(["private_artifacts_v1", PRIVATE_STREAM_CAPABILITY])
        timeout_s = _env_float("TOPOSYNC_PROCESSING_STATUS_DIAGNOSTICS_TIMEOUT", 3.5)
        try:
            status.update(
                await asyncio.wait_for(
                    collect_processing_server_diagnostics(
                        data_dir=str(config_store.paths.data_dir)
                    ),
                    timeout=timeout_s,
                )
            )
        except asyncio.TimeoutError:
            status["diagnostics"] = {
                "ok": False,
                "error": "processing diagnostics timed out",
                "timeout_s": timeout_s,
            }
        except Exception:
            status["diagnostics"] = {"ok": False, "error": "processing diagnostics failed"}
        return status

    @app.post("/api/processing/vision/manifests/import")
    async def import_processing_vision_manifest(
        body: ProcessingVisionManifestImportRequest,
    ) -> dict[str, Any]:
        try:
            from toposync_ext_vision.registry import ModelRegistryError, import_custom_manifest
        except Exception as exc:  # noqa: BLE001
            raise HTTPException(
                status_code=500, detail=f"Vision extension unavailable: {exc}"
            ) from exc

        try:
            return import_custom_manifest(
                manifest_text=body.manifest_text,
                artifact_path_override=body.artifact_path,
                data_dir=config_store.paths.data_dir,
                replace_existing=bool(body.replace_existing),
                imported_by=dict(body.imported_by or {}),
                imported_via="api_processing_server_import",
            )
        except (ModelRegistryError, FileNotFoundError, RuntimeError, ValueError) as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc

    @app.post("/api/processing/vision/custom-onnx/inspect")
    async def inspect_processing_custom_onnx(
        file: UploadFile = File(...),
    ) -> dict[str, Any]:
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

    @app.post("/api/processing/vision/custom-onnx/preview")
    async def preview_processing_custom_onnx(
        config_json: str = Form("{}"),
        image: UploadFile = File(...),
    ) -> dict[str, Any]:
        try:
            from toposync_ext_vision.registry.custom_onnx import preview_custom_onnx_model
            from toposync_ext_vision.registry.manifests import ModelRegistryError
        except Exception as exc:  # noqa: BLE001
            raise HTTPException(
                status_code=500, detail=f"Vision extension unavailable: {exc}"
            ) from exc

        try:
            body = ProcessingVisionCustomOnnxRequest.model_validate_json(config_json or "{}")
        except Exception as exc:  # noqa: BLE001
            raise HTTPException(
                status_code=400, detail=f"Invalid custom ONNX preview config: {exc}"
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

    @app.post("/api/processing/vision/custom-onnx/import")
    async def import_processing_custom_onnx(
        body: ProcessingVisionCustomOnnxRequest,
    ) -> dict[str, Any]:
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
                imported_by=dict(body.imported_by or {}),
                data_dir=config_store.paths.data_dir,
            )
        except (ModelRegistryError, FileNotFoundError, RuntimeError, ValueError) as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc
        return dict(result or {})

    @app.post("/api/processing/vision/huggingface/probe")
    async def probe_processing_huggingface(
        body: ProcessingVisionHuggingFaceProbeRequest,
    ) -> dict[str, Any]:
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
        return dict(result or {})

    @app.post("/api/processing/vision/huggingface/inspect")
    async def inspect_processing_huggingface(
        body: ProcessingVisionHuggingFaceInspectRequest,
    ) -> dict[str, Any]:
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
        return dict(result or {})

    @app.post("/api/processing/vision/huggingface/export")
    async def export_processing_huggingface(
        body: ProcessingVisionHuggingFaceExportRequest,
    ) -> dict[str, Any]:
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
        return dict(result or {})

    @app.post("/api/processing/vision/huggingface/import")
    async def import_processing_huggingface(
        body: ProcessingVisionHuggingFaceImportRequest,
    ) -> dict[str, Any]:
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
                imported_by=dict(body.imported_by or {}),
                data_dir=config_store.paths.data_dir,
            )
        except (ModelRegistryError, FileNotFoundError, RuntimeError, ValueError) as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc
        return dict(result or {})

    @app.post("/api/processing/vision/models/builder/cleanup")
    async def cleanup_processing_vision_builder(
        body: ProcessingVisionBuilderCleanupRequest,
    ) -> dict[str, Any]:
        if _processing_basic_auth() is None:
            raise HTTPException(status_code=403, detail="Builder cleanup requires processing authentication")
        if not body.acknowledge_cleanup:
            raise HTTPException(status_code=400, detail="Builder cleanup requires confirmation")
        try:
            result = await services.call(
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

    @app.post("/api/processing/vision/runtime/probe")
    async def probe_processing_vision_runtime(
        body: ProcessingVisionRuntimeProbeRequest,
    ) -> dict[str, Any]:
        if _processing_basic_auth() is None:
            raise HTTPException(status_code=403, detail="Runtime probe requires processing authentication")
        try:
            result = await services.call(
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

    @app.post("/api/processing/vision/models/{model_id}/install")
    async def install_processing_vision_model(
        model_id: str,
        body: ProcessingVisionModelInstallRequest,
    ) -> dict[str, Any]:
        try:
            result = await services.call(
                "vision.model_install.start",
                model_id=model_id,
                force=bool(body.force),
                mode=str(body.mode or "").strip(),
                acknowledge_upstream_terms=bool(body.acknowledge_upstream_terms),
                requested_by=dict(body.requested_by or {}),
                data_dir=config_store.paths.data_dir,
            )
        except KeyError as exc:
            raise HTTPException(
                status_code=500, detail=f"Vision install service unavailable: {exc}"
            ) from exc
        except (RuntimeError, ValueError) as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc
        return dict(result or {})

    @app.post("/api/processing/vision/models/{model_id}/cancel")
    async def cancel_processing_vision_model(
        model_id: str,
        body: ProcessingVisionModelInstallRequest,
    ) -> dict[str, Any]:
        try:
            result = await services.call(
                "vision.model_install.cancel",
                model_id=model_id,
                requested_by=dict(body.requested_by or {}),
                data_dir=config_store.paths.data_dir,
            )
        except KeyError as exc:
            raise HTTPException(
                status_code=500, detail=f"Vision install service unavailable: {exc}"
            ) from exc
        except (RuntimeError, ValueError) as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc
        return dict(result or {})

    @app.post("/api/processing/vision/models/{model_id}/retry")
    async def retry_processing_vision_model(
        model_id: str,
        body: ProcessingVisionModelInstallRequest,
    ) -> dict[str, Any]:
        try:
            result = await services.call(
                "vision.model_install.retry",
                model_id=model_id,
                requested_by=dict(body.requested_by or {}),
                data_dir=config_store.paths.data_dir,
            )
        except KeyError as exc:
            raise HTTPException(
                status_code=500, detail=f"Vision install service unavailable: {exc}"
            ) from exc
        except (RuntimeError, ValueError) as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc
        return dict(result or {})

    @app.post("/api/processing/vision/models/{model_id}/artifact")
    async def upload_processing_vision_model_artifact(
        model_id: str,
        file: UploadFile = File(...),
    ) -> dict[str, Any]:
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
        return dict(result or {})

    @app.post("/api/processing/events/ack")
    async def ack_processing_events(body: ProcessingAck) -> dict[str, Any]:
        try:
            runtime.ack(body.last_event_id, event_epoch=body.event_epoch, stream_instance_id=body.stream_instance_id)
        except ProcessingContinuityError as exc:
            raise HTTPException(status_code=409, detail=str(exc)) from exc
        return {"ok": True, "last_acked_event_id": runtime.last_acked_event_id,
                "event_epoch": runtime.ready_event()["event_epoch"]}

    @app.get("/api/processing/events/stream")
    async def stream_processing_events(request: Request) -> StreamingResponse:
        private = runtime._private_mode
        if private:
            if request.headers.get("X-Toposync-Private-Stream") != PRIVATE_STREAM_CAPABILITY:
                raise HTTPException(status_code=409, detail="Private stream negotiation required")
            if runtime._private_connections >= PRIVATE_STREAM_MAX_CONNECTIONS:
                raise HTTPException(status_code=429, detail="Private stream connection limit")
        last_event_id = 0
        try:
            last_event_id = int(request.headers.get("Last-Event-ID") or 0)
        except Exception:
            last_event_id = 0
        stream_instance_id = runtime._stream_instance_id
        if private:
            async def private_gen():
                # Alocar somente após os headers serem enviados: falha no envio inicial
                # não pode consumir uma vaga cujo generator nunca será iniciado.
                if runtime._private_connections >= PRIVATE_STREAM_MAX_CONNECTIONS:
                    yield 'data: {"event_type":"continuity_error","reason":"private_stream_connection_limit"}\n\n'
                    return
                q = runtime.broadcaster.subscribe()
                runtime._private_connections += 1
                cursor = last_event_id
                try:
                    yield "retry: 1000\n\n"
                    while True:
                        serialized = runtime.next_private_event(cursor, stream_instance_id)
                        if serialized is not None:
                            cursor += 1
                            yield f"data: {serialized}\n\n"
                            serialized = None
                            continue
                        try:
                            await asyncio.wait_for(q.get(), timeout=15)
                        except TimeoutError:
                            yield ": heartbeat\n\n"
                except ProcessingContinuityError as exc:
                    yield "data: " + json.dumps({"event_type": "continuity_error", "reason": str(exc)}) + "\n\n"
                finally:
                    runtime._private_connections -= 1
                    runtime.broadcaster.unsubscribe(q)

            return StreamingResponse(
                private_gen(), media_type="text/event-stream",
                headers={"X-Toposync-Stream-Instance": stream_instance_id},
            )
        q = runtime.broadcaster.subscribe()
        replay = deque(runtime.replay_after(
            last_event_id, event_epoch=request.headers.get("Last-Event-Epoch") or "",
        ))

        async def gen():
            try:
                yield "retry: 1000\n\n"
                ready = runtime.ready_event()
                stream_epoch = ready["event_epoch"]
                yield f"event: ready\ndata: {json.dumps(ready)}\n\n"
                while True:
                    event = replay.popleft() if replay else await q.get()
                    if runtime._private_mode:
                        return
                    ready = runtime.ready_event()
                    if ready["event_epoch"] != stream_epoch:
                        stream_epoch = ready["event_epoch"]
                        yield f"event: ready\ndata: {json.dumps(ready)}\n\n"
                    if event.get("event_epoch") != stream_epoch or event.get("event_type") == PROCESSING_READY_EVENT_TYPE:
                        continue
                    yield f"data: {json.dumps(event, ensure_ascii=False)}\n\n"
            except asyncio.CancelledError:
                raise
            finally:
                runtime.broadcaster.unsubscribe(q)

        return StreamingResponse(gen(), media_type="text/event-stream")

    return app
