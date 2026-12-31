from __future__ import annotations

import asyncio
import logging
import hashlib
import math
import time
import uuid
from collections import deque
from dataclasses import asdict, dataclass, field
from pathlib import Path
from typing import Any, Awaitable, Callable, Protocol

from toposync.runtime.commit import finish_commit
from toposync.runtime.services import ServiceRegistry

from .compiler import CompiledPipeline
from .execution_scheduler import ExecutionMode, ExecutionScheduler
from .flow_limiter import FlowLimiter, FlowLimiterMetrics, FlowLimiterPermit
from .operator_registry import OperatorRegistry
from .observability import (
    PipelineObservabilitySink,
    normalize_pipeline_name,
    stats_node_output_record,
    telemetry_image_marker_record,
    telemetry_numeric_record,
)
from .runtime import (
    ArtifactMemoryCounter,
    BoundedChannel,
    ChannelMetricsSnapshot,
    KeyedBoundedChannel,
    Packet,
    packet_occurrence_id,
    QueueOperationStatus,
)
from .runtime_info import build_graph_runtime_info
from .stats import PipelineStatsStore
from .telemetry import PipelineTelemetryStore, METRIC_MOTION_SCORE, NumericMetricSpec
from .inspection import PipelineInspectionStore, InspectionChannel


ActivationCommit = Callable[[], Awaitable[None]]


class PipelineExecutionError(RuntimeError):
    pass


@dataclass(slots=True)
class PipelineRuntimeDependencies:
    config_store: Any | None = None
    services: ServiceRegistry | None = None
    logger: logging.Logger | None = None
    classifier_backend_factory: Callable[[Any], Any] | None = None
    detector_backend_factory: Callable[[Any], Any] | None = None
    segmenter_backend_factory: Callable[[Any], Any] | None = None
    pose_backend_factory: Callable[[Any], Any] | None = None
    tracker_backend_factory: Callable[[Any], Any] | None = None
    vision_model_registry: Any | None = None
    files_dir: Path | None = None
    pipeline_snapshot_store: Any | None = None
    notifications_upsert: Callable[..., Any] | None = None
    origin_inbox: BoundedChannel[dict[str, Any]] | None = None
    processing_emit_projected_event: Callable[[dict[str, Any]], Awaitable[None]] | None = None
    pipeline_stats_store: PipelineStatsStore | None = None
    pipeline_stats_node_occurrences: dict[str, tuple[tuple[str, str], ...]] | None = None
    pipeline_telemetry_store: PipelineTelemetryStore | None = None
    pipeline_observability_sink: PipelineObservabilitySink | None = None
    pipeline_storage_manager: Any | None = None
    pipeline_graph_limits_by_pipeline: dict[str, dict[str, Any]] | None = None
    preview_packet_collector: Callable[[Packet, str, str], Awaitable[None] | None] | None = None
    inspection_store: PipelineInspectionStore | None = None
    inspection_revisions: dict[str, str] = field(default_factory=dict)
    demand_registry: Any | None = None
    inspection_node_occurrences: dict[str, tuple[tuple[str, str], ...]] | None = None
    inspection_edge_occurrences: dict[str, tuple[tuple[str, str, str, str, str], ...]] | None = None
    execution_scheduler: ExecutionScheduler | None = None
    artifact_max_bytes_per_packet: int | None = 128 * 1024 * 1024
    artifact_max_total_bytes_per_pipeline: int | None = 512 * 1024 * 1024
    artifact_global_counter: ArtifactMemoryCounter | None = None


@dataclass(slots=True)
class NodeRuntimeMetrics:
    processed_packets: int = 0
    completed_packets: int = 0
    emitted_packets: int = 0
    physical_emissions: int = 0
    last_received_at: float | None = None
    last_completed_at: float | None = None
    last_emitted_at: float | None = None
    dropped_packets: int = 0
    timeout_count: int = 0
    canceled_count: int = 0
    error_count: int = 0
    last_error: str | None = None
    last_error_at: float | None = None
    unavailable_reason: str | None = None
    process_latency_ms: deque[float] = field(default_factory=lambda: deque(maxlen=4096))
    flow_limiter: FlowLimiterMetrics | None = None

    def record_latency(self, latency_ms: float) -> None:
        self.process_latency_ms.append(max(0.0, float(latency_ms)))

    def record_completion(self) -> None:
        # Normal processor return, including an empty filter result. Availability
        # and semantic quality remain separate from execution completion.
        self.completed_packets += 1
        self.last_completed_at = time.time()

    def record_error(self, exc: BaseException) -> None:
        self.error_count += 1
        self.last_error = f"{exc.__class__.__name__}: {exc}"
        self.last_error_at = time.time()

    def snapshot(self) -> dict[str, Any]:
        samples = list(self.process_latency_ms)
        avg = (sum(samples) / len(samples)) if samples else 0.0
        p95 = _percentile(samples, 95.0)
        return {
            "processed_packets": self.processed_packets,
            "completed_packets": self.completed_packets,
            "emitted_packets": self.emitted_packets,
            "physical_emissions": self.physical_emissions,
            "last_received_at": self.last_received_at,
            "last_completed_at": self.last_completed_at,
            "last_emitted_at": self.last_emitted_at,
            "dropped_packets": self.dropped_packets,
            "timeout_count": self.timeout_count,
            "canceled_count": self.canceled_count,
            "error_count": self.error_count,
            "last_error": self.last_error,
            "last_error_at": self.last_error_at,
            "unavailable_reason": self.unavailable_reason,
            "avg_process_latency_ms": avg,
            "p95_process_latency_ms": p95,
            "flow_limiter": (
                self.flow_limiter.snapshot() if self.flow_limiter is not None else None
            ),
        }


class OperatorRuntime(Protocol):
    async def run(self, context: "NodeExecutionContext") -> None:
        ...

    async def shutdown(self) -> None:
        ...


@dataclass(slots=True)
class NodeExecutionContext:
    node_id: str
    operator_id: str
    execution_mode: ExecutionMode
    max_concurrency: int | None
    scheduler: ExecutionScheduler
    pipeline_name: str
    inputs: dict[str, BoundedChannel[Packet] | KeyedBoundedChannel[Packet]]
    outputs: dict[str, list[BoundedChannel[Packet] | KeyedBoundedChannel[Packet]]]
    cancel_event: asyncio.Event
    metrics: NodeRuntimeMetrics
    logger: logging.Logger
    stats_store: PipelineStatsStore | None = None
    telemetry_store: PipelineTelemetryStore | None = None
    observability_sink: PipelineObservabilitySink | None = None
    storage_manager: Any | None = None
    pipeline_graph_limits_by_pipeline: dict[str, dict[str, Any]] = field(default_factory=dict)
    stats_node_occurrences: tuple[tuple[str, str], ...] = ()
    stats_count_outputs_on_read: bool = False
    stats_count_terminal_outputs_on_emit: bool = False
    flow_limiter: FlowLimiter | None = None
    inspection_store: PipelineInspectionStore | None = None
    inspection_epoch: str = field(default_factory=lambda: uuid.uuid4().hex)
    inspection_filter_reason: str | None = None
    inspection_revisions: dict[str, str] = field(default_factory=dict)
    inspection_occurrences: tuple[tuple[str, str], ...] = ()
    inspection_channels: dict[str, InspectionChannel] = field(default_factory=dict)
    downstream_max_packet_age_ms: float | None = None
    downstream_requirements: tuple[object, ...] = ()

    def inspect_delivery(self, channel: Any, state: str, packet: Packet) -> None:
        if self.inspection_store is None or (self.cancel_event.is_set() and state != "canceled"):
            return
        try:
            projection = self.inspection_channels.get(channel.name)
            if projection is None:
                return
            for pipeline, source, source_port, target, target_port in projection.occurrences:
                self.inspection_store.observe_delivery(pipeline=pipeline,
                    revision=self.inspection_revisions.get(pipeline), channel=projection,
                    source=source, source_port=source_port, target=target, target_port=target_port,
                    state=state, packet=packet)
        except Exception:
            # Diagnostic failures cannot change channel delivery.
            pass

    def inspection_active(self) -> bool:
        if self.inspection_store is None or self.cancel_event.is_set():
            return False
        self.inspection_store.expire()
        occurrences = self.inspection_occurrences or self.stats_node_occurrences or ((self.pipeline_name, self.node_id),)
        return any(session.pipeline == pipeline and node in session.nodes and session.revision == self.inspection_revisions.get(pipeline)
                   for session in self.inspection_store.sessions.values() for pipeline, node in occurrences)

    def inspect(self, state: str, packet: Packet | None = None, *, reason: str | None = None,
                frame: Any = None, detections: Any = None, model_id: str | None = None,
                geometry: Any = None, visuals: Any = None, masks: Any = None,
                processing_ms: float | None = None, received_from: InspectionChannel | None = None) -> None:
        if self.cancel_event.is_set() and state != "closed":
            return
        if state == "filtered":
            self.inspection_filter_reason = reason
        if self.inspection_store is None:
            return
        try:
            for pipeline, node in self.inspection_occurrences or self.stats_node_occurrences or ((self.pipeline_name, self.node_id),):
                self.inspection_store.observe(pipeline=pipeline, node=node, physical=self.node_id,
                    operator=self.operator_id, producer_epoch=self.inspection_epoch, state=state,
                    packet=packet, reason=reason, frame=frame, detections=detections, model_id=model_id,
                    geometry=geometry, visuals=visuals, masks=masks, processing_ms=processing_ms,
                    revision=self.inspection_revisions.get(pipeline), received_from=received_from)
        except Exception:
            # A diagnostic failure must never change functional processing.
            pass

    async def run_blocking(
        self,
        func: Callable[..., Any],
        /,
        *args: Any,
        mode: ExecutionMode | None = None,
        concurrency_key: str | None = None,
        max_concurrency: int | None = None,
        **kwargs: Any,
    ) -> Any:
        execution_mode = mode or self.execution_mode
        limit = max_concurrency if max_concurrency is not None else self.max_concurrency
        key = str(concurrency_key or self.operator_id or "").strip() or None
        return await self.scheduler.run_sync(
            func,
            *args,
            mode=execution_mode,
            concurrency_key=key,
            max_concurrency=limit,
            cancel_event=self.cancel_event,
            **kwargs,
        )

    async def read(self, *, port: str = "in", timeout_s: float = 0.2) -> Packet | None:
        channel = self.inputs.get(port)
        if channel is None:
            raise PipelineExecutionError(f"Input port '{port}' not found for node '{self.node_id}'")

        result = await channel.get(timeout_s=timeout_s, cancel_event=self.cancel_event)
        if result.status == QueueOperationStatus.ACCEPTED:
            self.inspect_delivery(channel, "received", result.item)
            self.inspection_filter_reason = None
            self.inspect("received", result.item, received_from=self.inspection_channels.get(channel.name)
                if self.operator_id == "core.demand_consumer" else None)
            self.metrics.processed_packets += 1
            self.metrics.last_received_at = time.time()
            if self.stats_count_outputs_on_read and self.stats_node_occurrences:
                now_s = time.time()
                for pipeline_name, node_id in self.stats_node_occurrences:
                    self._record_node_output(pipeline_name, node_id, now_s=now_s, value=1)
            return result.item
        if result.status == QueueOperationStatus.TIMEOUT:
            self.metrics.timeout_count += 1
            return None
        if result.status == QueueOperationStatus.CANCELED:
            self.metrics.canceled_count += 1
            self.cancel_event.set()
            return None
        self.metrics.dropped_packets += 1
        return None

    async def emit(
        self,
        packet: Packet,
        *,
        port: str = "out",
        timeout_s: float = 0.1,
    ) -> int:
        if self.cancel_event.is_set():
            return 0
        self.metrics.physical_emissions += 1
        channels = self.outputs.get(port, [])
        accepted = 0
        for channel in channels:
            result = await channel.put(packet, timeout_s=timeout_s, cancel_event=self.cancel_event)
            self.inspect_delivery(channel, result.status.value, packet)
            if result.status == QueueOperationStatus.ACCEPTED:
                accepted += 1
                self.metrics.emitted_packets += 1
                self.metrics.last_emitted_at = time.time()
            elif result.status == QueueOperationStatus.DROPPED:
                self.metrics.dropped_packets += 1
            elif result.status == QueueOperationStatus.TIMEOUT:
                self.metrics.timeout_count += 1
            elif result.status == QueueOperationStatus.CANCELED:
                self.metrics.canceled_count += 1
        should_count_outputs = accepted > 0 or (not channels and self.stats_count_terminal_outputs_on_emit)
        self.inspect("closed" if packet.lifecycle.value == "close" else "emitted", packet,
                     reason=None if accepted or not channels else "delivery_not_accepted")
        if should_count_outputs and self.stats_node_occurrences:
            now_s = time.time()
            for pipeline_name, node_id in self.stats_node_occurrences:
                self._record_node_output(pipeline_name, node_id, now_s=now_s, value=1)
        return accepted

    def _emit_observability_record(self, record: dict[str, Any] | None) -> None:
        if not record:
            return
        sink = self.observability_sink
        if not callable(sink):
            return
        try:
            sink(record)
        except Exception:
            return

    def _record_node_output(
        self,
        pipeline_name: str,
        node_id: str,
        *,
        now_s: float,
        value: int,
    ) -> None:
        if self.stats_store is not None:
            try:
                self.stats_store.increment_node_output(pipeline_name, node_id, now_s=now_s, value=value)
            except Exception:
                pass
        self._emit_observability_record(
            stats_node_output_record(pipeline_name, node_id, value=value, ts_s=now_s)
        )

    async def sleep(self, seconds: float) -> None:
        if seconds <= 0:
            return
        try:
            await asyncio.wait_for(self.cancel_event.wait(), timeout=max(0.0, float(seconds)))
        except TimeoutError:
            return

    def is_cancelled(self) -> bool:
        return self.cancel_event.is_set()

    def _telemetry_occurrences(self) -> tuple[tuple[str, str], ...]:
        if self.stats_node_occurrences:
            return self.stats_node_occurrences
        return ((self.pipeline_name, self.node_id),)

    def _normalize_telemetry_pipeline_name(self, pipeline_name: str) -> str:
        return normalize_pipeline_name(pipeline_name)

    def observe_telemetry_numeric(self, metric_id: str, value: float, *, now_s: float | None = None, packet: Packet | None = None) -> None:
        if self.inspection_store is not None and metric_id == METRIC_MOTION_SCORE:
            try:
                for pipeline, node in self.stats_node_occurrences or ((self.pipeline_name, self.node_id),):
                    self.inspection_store.observe_motion(pipeline, node, value, packet, self.inspection_revisions.get(pipeline))
            except Exception:
                pass
        timestamp = time.time() if now_s is None else now_s
        store = self.telemetry_store
        for pipeline_name, node_id in self._telemetry_occurrences():
            normalized_pipeline = self._normalize_telemetry_pipeline_name(pipeline_name)
            normalized_node = str(node_id or "").strip()
            self._emit_observability_record(
                telemetry_numeric_record(
                    normalized_pipeline,
                    normalized_node,
                    metric_id,
                    value,
                    ts_s=timestamp,
                )
            )
            if store is None:
                continue
            try:
                store.observe_numeric(
                    normalized_pipeline,
                    normalized_node,
                    metric_id,
                    float(value),
                    now_s=timestamp,
                )
            except Exception:
                continue

    def record_telemetry_image_marker(
        self,
        metric_id: str,
        *,
        rel_path: str,
        ts_s: float | None = None,
        image_key: str | None = None,
        confidence: float | None = None,
        layer_label: str | None = None,
        size_bytes: int | None = None,
        image_width: int | None = None,
        image_height: int | None = None,
        event_id: str | None = None,
        event_code: str | None = None,
        tracking_id: str | None = None,
        camera_id: str | None = None,
        world: dict[str, Any] | None = None,
        capture_evidence: dict[str, Any] | None = None,
    ) -> None:
        store = self.telemetry_store
        if store is None:
            store = None
        for pipeline_name, node_id in self._telemetry_occurrences():
            normalized_pipeline = self._normalize_telemetry_pipeline_name(pipeline_name)
            normalized_node = str(node_id or "").strip()
            self._emit_observability_record(
                telemetry_image_marker_record(
                    normalized_pipeline,
                    normalized_node,
                    rel_path=rel_path,
                    metric_id=metric_id,
                    ts_s=ts_s,
                    image_key=image_key,
                    confidence=confidence,
                    layer_label=layer_label,
                    size_bytes=size_bytes,
                    event_id=event_id,
                    event_code=event_code,
                    tracking_id=tracking_id,
                    origin_accessible=False,
                )
            )
            if store is None:
                continue
            try:
                store.record_image_marker(
                    normalized_pipeline,
                    node_id=normalized_node,
                    rel_path=rel_path,
                    metric_id=metric_id,
                    ts_s=ts_s,
                    image_key=image_key,
                    confidence=confidence,
                    layer_label=layer_label,
                    size_bytes=size_bytes,
                    event_id=event_id,
                    event_code=event_code,
                    tracking_id=tracking_id,
                    image_width=image_width,
                    image_height=image_height,
                    camera_id=camera_id,
                    world=world,
                    capture_evidence=capture_evidence,
                )
            except Exception:
                continue

    def graph_limits_for_pipeline(self, pipeline_name: str) -> dict[str, Any]:
        name = self._normalize_telemetry_pipeline_name(str(pipeline_name or "").strip())
        if name in self.pipeline_graph_limits_by_pipeline:
            return dict(self.pipeline_graph_limits_by_pipeline.get(name) or {})
        return dict(self.pipeline_graph_limits_by_pipeline.get(self.pipeline_name) or {})


class BaseOperatorRuntime:
    # Optional preflight for a producer of the same extension on the adjacent edge.
    input_requirement: object | None = None

    async def invalidate_occurrence(self, identifier: str) -> None:
        """Release work retained for a deleted, expired or revoked activity."""
        return None

    async def prepare(self, context: NodeExecutionContext) -> None:
        """Prepare resources without consuming packets or running effects."""
        return None

    async def run(self, context: NodeExecutionContext) -> None:  # pragma: no cover - interface default
        raise NotImplementedError

    async def shutdown(self) -> None:
        return None


class SourceOperatorRuntime(BaseOperatorRuntime):
    async def produce(self, context: NodeExecutionContext) -> Packet | None:  # pragma: no cover - interface default
        raise NotImplementedError

    async def idle_sleep(self, context: NodeExecutionContext) -> None:
        await context.sleep(0.01)

    async def run(self, context: NodeExecutionContext) -> None:
        while not context.is_cancelled():
            started_ns = time.monotonic_ns()
            packet = await self.produce(context)
            latency_ms = _elapsed_ms(started_ns)
            context.metrics.record_latency(latency_ms)
            if packet is None:
                await self.idle_sleep(context)
                continue
            context.metrics.record_completion()
            context.inspect("completed", packet, processing_ms=latency_ms)
            await context.emit(packet, port="out")


class TransformOperatorRuntime(BaseOperatorRuntime):
    input_port: str = "in"
    output_port: str = "out"
    read_timeout_s: float = 0.2
    # A delayed transform can release a different input, including during idle reads.
    inspect_output_packets: bool = False

    async def process_packet(self, packet: Packet, context: NodeExecutionContext) -> list[Packet]:
        return [packet]

    async def on_idle(self, context: NodeExecutionContext) -> list[Packet]:
        return []

    async def run(self, context: NodeExecutionContext) -> None:
        while not context.is_cancelled():
            packet = await context.read(port=self.input_port, timeout_s=self.read_timeout_s)
            if packet is None:
                try:
                    for out_packet in await self.on_idle(context):
                        if self.inspect_output_packets:
                            context.inspect("passed", out_packet, reason="released")
                        await context.emit(out_packet, port=self.output_port)
                except asyncio.CancelledError:
                    raise
                except Exception as exc:
                    context.metrics.record_error(exc)
                    context.logger.exception("Node '%s' failed during idle processing", context.node_id)
                continue
            permit: FlowLimiterPermit | None = None
            limiter = context.flow_limiter
            if limiter is not None:
                decision = limiter.acquire(packet)
                if not decision.accepted:
                    context.metrics.dropped_packets += 1
                    context.inspect("dropped", packet, reason="flow_limit")
                    continue
                permit = decision.permit
            started_ns = time.monotonic_ns()
            try:
                context.inspect("started", packet)
                out_packets = await self.process_packet(packet, context)
                latency_ms = _elapsed_ms(started_ns)
                context.metrics.record_latency(latency_ms)
                context.metrics.record_completion()
                context.inspect("completed", packet, processing_ms=latency_ms,
                                reason="reason_uninstrumented" if not out_packets and context.inspection_filter_reason is None else None)
                if out_packets and not self.inspect_output_packets:
                    context.inspect("passed", packet)
                for out_packet in out_packets:
                    if self.inspect_output_packets:
                        context.inspect("passed", out_packet, reason="released")
                    await context.emit(out_packet, port=self.output_port)
            except asyncio.CancelledError:
                context.inspect("closed", packet, reason="execution_stopped")
                if permit is not None:
                    permit.finish(canceled=True)
                raise
            except Exception as exc:
                if permit is not None:
                    permit.finish(error=True)
                context.metrics.record_error(exc)
                context.inspect("error", packet, reason="operator_error")
                context.logger.exception("Node '%s' failed to process packet", context.node_id)
                continue
            if permit is not None:
                permit.finish()


class PassThroughRuntime(TransformOperatorRuntime):
    async def process_packet(self, packet: Packet, context: NodeExecutionContext) -> list[Packet]:
        return [packet]


class SinkRuntime(TransformOperatorRuntime):
    output_port = "out"

    async def process_packet(self, packet: Packet, context: NodeExecutionContext) -> list[Packet]:
        return []


@dataclass(slots=True)
class PipelineRuntime:
    compiled: CompiledPipeline
    registry: OperatorRegistry
    dependencies: PipelineRuntimeDependencies = field(default_factory=PipelineRuntimeDependencies)
    logger: logging.Logger = field(default_factory=lambda: logging.getLogger("toposync.pipelines.runtime"))
    _reuse_from: PipelineRuntime | None = field(default=None, repr=False)
    _defer_build: bool = field(default=False, repr=False)
    _retained_nodes: set[str] = field(init=False, default_factory=set)
    last_reconciliation: dict[str, Any] = field(init=False, default_factory=dict)
    channel_map: dict[str, BoundedChannel[Packet] | KeyedBoundedChannel[Packet]] = field(init=False, default_factory=dict)
    node_metrics: dict[str, NodeRuntimeMetrics] = field(init=False, default_factory=dict)
    _runtime_by_node: dict[str, BaseOperatorRuntime] = field(init=False, default_factory=dict)
    _context_by_node: dict[str, NodeExecutionContext] = field(init=False, default_factory=dict)
    _tasks: list[asyncio.Task[None]] = field(init=False, default_factory=list)
    _task_by_node: dict[str, asyncio.Task[None]] = field(init=False, default_factory=dict)
    _runtimes: list[BaseOperatorRuntime] = field(init=False, default_factory=list)
    _cancel_event: asyncio.Event = field(init=False, default_factory=asyncio.Event)
    _artifact_pipeline_counter: ArtifactMemoryCounter = field(init=False)

    def __post_init__(self) -> None:
        if self.dependencies.execution_scheduler is None:
            self.dependencies.execution_scheduler = ExecutionScheduler()
        self._artifact_pipeline_counter = self._reuse_from._artifact_pipeline_counter if self._reuse_from else ArtifactMemoryCounter(
            limit_bytes=self.dependencies.artifact_max_total_bytes_per_pipeline,
        )
        if self._reuse_from:
            old_nodes = {node.node_id: node for node in self._reuse_from.compiled.nodes}
            for node in self.compiled.nodes:
                old = old_nodes.get(node.node_id)
                incoming = tuple(edge for edge in self.compiled.edges if edge.target_node_id == node.node_id)
                previous = tuple(edge for edge in self._reuse_from.compiled.edges if edge.target_node_id == node.node_id)
                if old is not None and old.signature == node.signature and old.operator_id == node.operator_id and incoming == previous:
                    self._retained_nodes.add(node.node_id)
        if not self._defer_build:
            self._build_runtime()

    async def reconcile(
        self, compiled: CompiledPipeline, dependencies: PipelineRuntimeDependencies | None = None,
        *, before_activate: ActivationCommit | None = None,
    ) -> None:
        candidate = PipelineRuntime(compiled, self.registry, dependencies or self.dependencies,
                                    self.logger, _reuse_from=self, _defer_build=True)
        try:
            candidate._build_runtime()
            for node, runtime in candidate._runtime_by_node.items():
                if node not in candidate._retained_nodes:
                    await runtime.prepare(candidate._context_by_node[node])
            cancelled = await finish_commit(before_activate()) if before_activate else False
        except BaseException:
            for node, runtime in candidate._runtime_by_node.items():
                if node not in candidate._retained_nodes:
                    try:
                        await runtime.shutdown()
                    except Exception:
                        self.logger.exception("Failed to dispose candidate runtime")
            raise
        if await finish_commit(self._commit_reconciliation(candidate)) or cancelled:
            raise asyncio.CancelledError

    async def _commit_reconciliation(self, candidate: PipelineRuntime) -> None:
        compiled = candidate.compiled
        retained = candidate._retained_nodes
        removed = set(self._runtime_by_node) - retained
        added = set(candidate._runtime_by_node) - retained
        running = bool(self._tasks) and not self._cancel_event.is_set()
        for node in removed:
            context = self._context_by_node[node]
            context.cancel_event.set()
            context.inspect("closed", reason="execution_stopped")
            if node in self._task_by_node:
                self._task_by_node[node].cancel()
        for channel in self.channel_map.values():
            if channel not in candidate.channel_map.values():
                channel.revoke()
        await asyncio.gather(*(self._task_by_node[node] for node in removed if node in self._task_by_node), return_exceptions=True)
        for node in removed:
            try:
                await self._runtime_by_node[node].shutdown()
            except Exception:
                self.logger.exception("Failed to shutdown removed runtime")
        for node in retained:
            context = self._context_by_node[node]
            prepared = candidate._context_by_node[node]
            context.inputs, context.outputs = prepared.inputs, prepared.outputs
            context.downstream_max_packet_age_ms = prepared.downstream_max_packet_age_ms
            context.downstream_requirements = prepared.downstream_requirements
            context.stats_node_occurrences = prepared.stats_node_occurrences
            context.stats_count_outputs_on_read = prepared.stats_count_outputs_on_read
            context.stats_count_terminal_outputs_on_emit = prepared.stats_count_terminal_outputs_on_emit
            context.inspection_revisions = prepared.inspection_revisions
            context.inspection_occurrences = prepared.inspection_occurrences
            context.inspection_channels = prepared.inspection_channels
            context.pipeline_graph_limits_by_pipeline = prepared.pipeline_graph_limits_by_pipeline
            candidate._context_by_node[node] = context
        self.compiled, self.dependencies = compiled, candidate.dependencies
        self.channel_map, self.node_metrics = candidate.channel_map, candidate.node_metrics
        self._runtime_by_node, self._context_by_node = candidate._runtime_by_node, candidate._context_by_node
        self._runtimes = candidate._runtimes
        self._task_by_node = {node: task for node, task in self._task_by_node.items() if node in retained}
        if running:
            for node in compiled.topological_order:
                if node in added:
                    self._task_by_node[node] = asyncio.create_task(self._run_node(self._runtime_by_node[node], self._context_by_node[node]), name=f"pipeline[{compiled.name}].{node}")
        self._tasks = list(self._task_by_node.values())
        self.last_reconciliation = {
            "retained": sorted(retained), "started": sorted(added), "stopped": sorted(removed),
            "discontinuities": sorted(removed) if removed and added else [],
        }

    async def start(self, *, before_activate: ActivationCommit | None = None) -> None:
        if self._tasks:
            return
        try:
            for node_id in self.compiled.topological_order:
                await self._runtime_by_node[node_id].prepare(self._context_by_node[node_id])
            cancelled = await finish_commit(before_activate()) if before_activate else False
        except BaseException:
            await self.stop()
            raise
        for node_id in self.compiled.topological_order:
            runtime = self._runtime_by_node[node_id]
            context = self._context_by_node[node_id]
            task = asyncio.create_task(self._run_node(runtime, context), name=f"pipeline[{self.compiled.name}].{node_id}")
            self._tasks.append(task)
            self._task_by_node[node_id] = task
        if cancelled:
            raise asyncio.CancelledError

    async def stop(self) -> None:
        self._cancel_event.set()
        for context in self._context_by_node.values():
            context.cancel_event.set()
            context.inspect("closed", reason="execution_stopped")
        for runtime in self._runtimes:
            try:
                await runtime.shutdown()
            except Exception:
                self.logger.exception("Failed to shutdown runtime")

        if self._tasks:
            done, pending = await asyncio.wait(self._tasks, timeout=2.0)
            for task in pending:
                task.cancel()
            await asyncio.gather(*pending, return_exceptions=True)
            await asyncio.gather(*done, return_exceptions=True)
        self._tasks.clear()
        self._task_by_node.clear()
        for channel in self.channel_map.values():
            try:
                channel.clear()
            except Exception:
                continue

    async def invalidate_occurrence(self, identifier: str) -> None:
        def belongs(item):
            return isinstance(item, Packet) and packet_occurrence_id(item) == identifier
        for channel in self.channel_map.values():
            channel.discard(belongs)
        if self.dependencies.demand_registry is not None:
            self.dependencies.demand_registry.invalidate_occurrence(identifier)
        if self.dependencies.inspection_store is not None:
            self.dependencies.inspection_store.invalidate_occurrence(identifier)
        results = await asyncio.gather(*(runtime.invalidate_occurrence(identifier) for runtime in self._runtimes), return_exceptions=True)
        # A canceled worker may have been awaiting an emit when invalidation began.
        for channel in self.channel_map.values():
            channel.discard(belongs)
        for result in results:
            if isinstance(result, BaseException):
                raise result

    async def run_for(self, duration_s: float) -> dict[str, Any]:
        await self.start()
        await asyncio.sleep(max(0.0, float(duration_s)))
        await self.stop()
        return self.snapshot()

    def snapshot(self) -> dict[str, Any]:
        channels = {name: _snapshot_to_dict(channel.metrics_snapshot()) for name, channel in self.channel_map.items()}
        nodes = {node_id: metrics.snapshot() for node_id, metrics in self.node_metrics.items()}
        graph_info = self.graph_runtime_info()
        return {
            "pipeline_name": self.compiled.name,
            "channels": channels,
            "nodes": nodes,
            "graph_info": graph_info,
            "artifact_memory": {
                "pipeline": self._artifact_pipeline_counter.snapshot(),
                "global": (
                    self.dependencies.artifact_global_counter.snapshot()
                    if self.dependencies.artifact_global_counter is not None
                    else None
                ),
            },
        }

    def graph_runtime_info(self, *, graph_id: str | None = None) -> dict[str, Any]:
        channels = {name: channel.metrics_snapshot() for name, channel in self.channel_map.items()}
        info = build_graph_runtime_info(
            compiled=self.compiled,
            registry=self.registry,
            node_metrics=self.node_metrics,
            channel_metrics=channels,
            task_states={
                node_id: _task_state(task)
                for node_id, task in self._task_by_node.items()
            },
            running=bool(self._tasks and not self._cancel_event.is_set()),
            graph_id=graph_id,
        )
        return info.to_dict()

    async def _run_node(self, runtime: BaseOperatorRuntime, context: NodeExecutionContext) -> None:
        try:
            await runtime.run(context)
        except asyncio.CancelledError:
            raise
        except Exception as exc:
            context.metrics.record_error(exc)
            context.inspect("error", reason="operator_error")
            self.logger.exception("Node '%s' runtime crashed", context.node_id)
            raise

    def _build_runtime(self) -> None:
        for node in self.compiled.nodes:
            registered = self.registry.get(node.operator_id)
            if registered is None or registered.runtime_factory is None:
                raise PipelineExecutionError(f"Operator '{node.operator_id}' requires an executable consumer binding")
            if self.dependencies.pipeline_telemetry_store is not None:
                for metric in registered.definition.telemetry_metrics:
                    self.dependencies.pipeline_telemetry_store.register_metric(
                        NumericMetricSpec(metric_id=metric.id, histogram_min=metric.minimum,
                                          histogram_max=metric.maximum), if_missing=True,
                    )
        self._runtime_by_node = {}
        self._context_by_node = {}

        indegree: dict[str, int] = {node.node_id: 0 for node in self.compiled.nodes}
        outdegree: dict[str, int] = {node.node_id: 0 for node in self.compiled.nodes}

        outputs_by_node_port: dict[tuple[str, str], list[BoundedChannel[Packet] | KeyedBoundedChannel[Packet]]] = {}
        inputs_by_node_port: dict[tuple[str, str], BoundedChannel[Packet] | KeyedBoundedChannel[Packet]] = {}

        node_by_id = {node.node_id: node for node in self.compiled.nodes}
        split_nodes = {
            node.node_id for node in self.compiled.nodes
            if (registered := self.registry.get(node.operator_id)) is not None
            and registered.splits_stream(node.normalized_config)
        }
        reachable_after_split: set[str] = set()
        if split_nodes:
            adjacency: dict[str, set[str]] = {}
            for edge in self.compiled.edges:
                adjacency.setdefault(edge.source_node_id, set()).add(edge.target_node_id)
            queue = deque(split_nodes)
            while queue:
                cur = queue.popleft()
                if cur in reachable_after_split:
                    continue
                reachable_after_split.add(cur)
                for nxt in sorted(adjacency.get(cur, set())):
                    if nxt not in reachable_after_split:
                        queue.append(nxt)

        for edge in self.compiled.edges:
            indegree[edge.target_node_id] = int(indegree.get(edge.target_node_id, 0)) + 1
            outdegree[edge.source_node_id] = int(outdegree.get(edge.source_node_id, 0)) + 1
            channel_name = f"{edge.source_node_id}.{edge.source_port}->{edge.target_node_id}.{edge.target_port}"
            if edge.source_node_id in reachable_after_split:
                channel = KeyedBoundedChannel[Packet](
                    name=channel_name,
                    maxsize=edge.channel_maxsize,
                    drop_policy=edge.channel_drop_policy,
                    key_fn=lambda packet: packet.stream_id,
                    artifact_max_bytes_per_packet=self.dependencies.artifact_max_bytes_per_packet,
                    pipeline_artifact_counter=self._artifact_pipeline_counter,
                    global_artifact_counter=self.dependencies.artifact_global_counter,
                )
            else:
                channel = BoundedChannel[Packet](
                    name=channel_name,
                    maxsize=edge.channel_maxsize,
                    drop_policy=edge.channel_drop_policy,
                    artifact_max_bytes_per_packet=self.dependencies.artifact_max_bytes_per_packet,
                    pipeline_artifact_counter=self._artifact_pipeline_counter,
                    global_artifact_counter=self.dependencies.artifact_global_counter,
                )
            if self._reuse_from and edge.source_node_id in self._retained_nodes and edge.target_node_id in self._retained_nodes:
                channel = self._reuse_from.channel_map[channel_name]
            elif node_by_id[edge.target_node_id].operator_id == "core.demand_consumer":
                from .demands import ConsumerChannel
                identifier = node_by_id[edge.target_node_id].normalized_config["demand_id"]
                if self.dependencies.demand_registry is None:
                    raise PipelineExecutionError("Demand registry unavailable")
                channel = ConsumerChannel(channel, self.dependencies.demand_registry, identifier)
            self.channel_map[channel_name] = channel
            outputs_by_node_port.setdefault((edge.source_node_id, edge.source_port), []).append(channel)
            inputs_by_node_port[(edge.target_node_id, edge.target_port)] = channel

        for node_id in self.compiled.topological_order:
            node = node_by_id[node_id]
            registered = self.registry.get(node.operator_id)
            if registered is None:
                raise PipelineExecutionError(f"Unknown operator in runtime: {node.operator_id}")
            runtime_factory = getattr(registered, "runtime_factory", None)
            if runtime_factory is None:
                raise PipelineExecutionError(f"Operator has no runtime factory: {node.operator_id}")

            runtime = (self._reuse_from._runtime_by_node[node_id]
                       if node_id in self._retained_nodes
                       else runtime_factory(node.normalized_config, self.dependencies))
            if not isinstance(runtime, BaseOperatorRuntime):
                raise PipelineExecutionError(
                    f"Runtime factory for '{node.operator_id}' must return BaseOperatorRuntime",
                )
            self._runtimes.append(runtime)
            self._runtime_by_node[node_id] = runtime

            node_inputs: dict[str, BoundedChannel[Packet] | KeyedBoundedChannel[Packet]] = {}
            node_outputs: dict[str, list[BoundedChannel[Packet] | KeyedBoundedChannel[Packet]]] = {}
            for (target_node_id, target_port), channel in inputs_by_node_port.items():
                if target_node_id == node_id:
                    node_inputs[target_port] = channel
            for (source_node_id, source_port), channels in outputs_by_node_port.items():
                if source_node_id == node_id:
                    node_outputs[source_port] = channels

            metrics = self._reuse_from.node_metrics[node_id] if node_id in self._retained_nodes else NodeRuntimeMetrics()
            flow_limiter = (self._reuse_from._context_by_node[node_id].flow_limiter
                            if node_id in self._retained_nodes
                            else FlowLimiter.for_operator(registered.definition, node.normalized_config))
            if flow_limiter is not None:
                metrics.flow_limiter = flow_limiter.metrics
            self.node_metrics[node_id] = metrics
            context = NodeExecutionContext(
                node_id=node_id,
                operator_id=node.operator_id,
                execution_mode=str(registered.definition.execution_mode),
                max_concurrency=registered.definition.max_concurrency,
                scheduler=self.dependencies.execution_scheduler,
                pipeline_name=self.compiled.name,
                inputs=node_inputs,
                outputs=node_outputs,
                cancel_event=asyncio.Event(),
                metrics=metrics,
                logger=self.logger,
                stats_store=self.dependencies.pipeline_stats_store,
                telemetry_store=self.dependencies.pipeline_telemetry_store,
                observability_sink=self.dependencies.pipeline_observability_sink,
                storage_manager=self.dependencies.pipeline_storage_manager,
                pipeline_graph_limits_by_pipeline=(
                    dict(self.dependencies.pipeline_graph_limits_by_pipeline)
                    if self.dependencies.pipeline_graph_limits_by_pipeline is not None
                    else {self.compiled.name: dict(self.compiled.limits)}
                ),
                flow_limiter=flow_limiter,
                inspection_store=self.dependencies.inspection_store,
                inspection_revisions=self.dependencies.inspection_revisions,
                inspection_occurrences=(self.dependencies.inspection_node_occurrences or {}).get(node_id, ()),
                inspection_epoch=(self._reuse_from._context_by_node[node_id].inspection_epoch
                                  if node_id in self._retained_nodes else uuid.uuid4().hex),
            )
            occurrences_map = self.dependencies.pipeline_stats_node_occurrences
            if occurrences_map is not None:
                occurrences = occurrences_map.get(node_id)
                if occurrences is None:
                    occurrences = ((self.compiled.name, node_id),)
                context.stats_node_occurrences = tuple((str(pipeline), str(nid)) for pipeline, nid in occurrences)
            elif (
                self.dependencies.pipeline_stats_store is not None
                or self.dependencies.pipeline_observability_sink is not None
            ):
                context.stats_node_occurrences = ((self.compiled.name, node_id),)

            if (
                self.dependencies.pipeline_stats_store is not None
                or self.dependencies.pipeline_observability_sink is not None
            ):
                context.stats_count_outputs_on_read = int(outdegree.get(node_id, 0)) == 0 and bool(node_inputs)
                context.stats_count_terminal_outputs_on_emit = int(outdegree.get(node_id, 0)) == 0 and not bool(node_inputs)
            self._context_by_node[node_id] = context

        incoming: dict[str, list[str]] = {}
        for edge in self.compiled.edges:
            name = f"{edge.source_node_id}.{edge.source_port}->{edge.target_node_id}.{edge.target_port}"
            source = self._context_by_node[edge.source_node_id]
            projection = InspectionChannel(hashlib.sha256(name.encode()).hexdigest(), source.inspection_epoch,
                (self.dependencies.inspection_edge_occurrences or {}).get(name,
                    ((self.compiled.name, edge.source_node_id, edge.source_port, edge.target_node_id, edge.target_port),)),
                source.node_id)
            source.inspection_channels[name] = projection
            self._context_by_node[edge.target_node_id].inspection_channels[name] = projection
            if edge.target_port != "in" or edge.source_port != "out":
                continue
            incoming.setdefault(edge.target_node_id, []).append(edge.source_node_id)
            requirement = self._runtime_by_node[edge.target_node_id].input_requirement
            if requirement is not None:
                producer = self.registry.get(source.operator_id)
                consumer = self.registry.get(node_by_id[edge.target_node_id].operator_id)
                if producer and consumer and producer.owner and producer.owner == consumer.owner:
                    source.downstream_requirements += (requirement,)

        # Propagate packet deadlines once when wiring the graph. A new stream
        # or a new output contract starts its own clock.
        for node_id in reversed(self.compiled.topological_order):
            context = self._context_by_node[node_id]
            limiter = context.flow_limiter
            bound = limiter.profile.max_packet_age_ms if limiter else None
            downstream = context.downstream_max_packet_age_ms
            if downstream is not None and node_id not in split_nodes:
                registered = self.registry.get(context.operator_id)
                if registered and any(
                    port.name == "out" and port.preserves_input_contract
                    for port in registered.definition.outputs
                ):
                    bound = min(bound or downstream, downstream)
            if bound is not None:
                for parent in incoming.get(node_id, ()):
                    upstream = self._context_by_node[parent]
                    upstream.downstream_max_packet_age_ms = min(
                        upstream.downstream_max_packet_age_ms or bound, bound
                    )


def _snapshot_to_dict(snapshot: ChannelMetricsSnapshot) -> dict[str, Any]:
    payload = asdict(snapshot)
    payload["dropped_total"] = snapshot.dropped_total
    payload["utilization"] = snapshot.utilization
    return payload


def _task_state(task: asyncio.Task[Any]) -> str:
    if task.cancelled():
        return "canceled"
    if not task.done():
        return "running"
    try:
        exc = task.exception()
    except asyncio.CancelledError:
        return "canceled"
    return "failed" if exc is not None else "completed"


def _elapsed_ms(started_ns: int) -> float:
    return max(0.0, (float(time.monotonic_ns()) - float(started_ns)) / 1_000_000.0)


def _percentile(values: list[float], pct: float) -> float:
    if not values:
        return 0.0
    sorted_values = sorted(values)
    idx = int(math.ceil((pct / 100.0) * len(sorted_values))) - 1
    idx = max(0, min(len(sorted_values) - 1, idx))
    return float(sorted_values[idx])
