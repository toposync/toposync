from __future__ import annotations

import asyncio
from functools import partial
import json
import logging
import time
from collections.abc import Callable
from dataclasses import dataclass, field
from typing import Any, Literal

from toposync.runtime.automatic import (
    VISIT_CONSUMERS, restored_visit_consumer, result_producers, suspended_graph, tracks_visits,
)
from toposync.runtime.commit import finish_commit
from toposync.runtime.config_store import (
    EXTENSION_MANAGEMENT_KEY,
    PROCESSING_SERVERS_KEY,
    AppConfig,
    AppSettings,
    Composition,
    ConfigStore,
    Pipeline,
    PipelineValidationError,
    ProcessingServer,
)
from toposync.runtime.notifications import NotificationsRuntime

from ..compiler import (
    CompilationReport,
    GraphCompileError,
    PipelineGraphCompiler,
)
from ..execution_scheduler import ExecutionScheduler
from ..execution import PipelineRuntime, PipelineRuntimeDependencies
from ..inspection import pipeline_inspection_revision
from ..operator_registry import OperatorRegistry
from ..observability import (
    OBSERVABILITY_BATCH_EVENT_TYPE,
    PROJECTED_PACKET_EVENT_TYPE,
    apply_observability_batch,
)
from ..recommendations import PipelineActivationError
from ..runtime import BoundedChannel, DropPolicy
from ..shared_runtime import PipelineBundleRuntime, SharedRuntimeBuildError
from .plan import build_distributed_graphs, required_operator_configs, required_transport_capabilities
from .transport import (
    PREPARED_CONFIGURATION, PROCESSING_READY_EVENT_TYPE, HttpProcessingTransport, ProcessingActivationRejected,
)
from .stream_contract import PRIVATE_INBOX_MAX_ITEMS, ProcessingContinuityError


logger = logging.getLogger("toposync.pipelines.orchestrator")
MANAGED_EXTENSION_SETTINGS_CAPABILITY = "managed_extension_settings_v1"


@dataclass(slots=True)
class _PipelineHandle:
    pipeline: Pipeline
    runtime: PipelineRuntime
    started_at: float
    mode: str


@dataclass(slots=True)
class _BundleHandle:
    pipelines: list[Pipeline]
    runtime: PipelineBundleRuntime
    started_at: float


@dataclass(slots=True)
class _ServerHandle:
    server: ProcessingServer
    transport: HttpProcessingTransport
    pump_task: asyncio.Task[None]
    config_payload: dict[str, Any] = field(default_factory=dict)
    last_event_id: int = 0
    event_epoch: str = ""
    continuity_error: str | None = None
    configuration_issue: Literal["upgrade_required", "unconfirmed", "activation_failed"] | None = None
    affected_pipelines: list[str] = field(default_factory=list)
    applied_revision: str | None = None
    confirmed: bool = False
    superseded: bool = False
    update_lock: asyncio.Lock = field(default_factory=asyncio.Lock)
    started_at: float = field(default_factory=time.time)
    observability_applied_records: int = 0
    observability_skipped_records: int = 0

    def clear_issue(self) -> None:
        self.configuration_issue = None
        self.affected_pipelines.clear()

    def record_failure(self, error: Exception, requested: dict[str, Any]) -> None:
        self.clear_issue()
        if not isinstance(error, ProcessingActivationRejected):
            self.configuration_issue = "unconfirmed"
            return
        self.configuration_issue = "activation_failed"
        # Scope the error only when the server explicitly confirms which
        # previously applied revision survived the rejected addition.
        if (self.confirmed and self.applied_revision and self.applied_revision == error.applied_revision
                and requested.get("settings") == self.config_payload.get("settings")):
            self.affected_pipelines = sorted(
                item["name"] for item in requested["pipelines"] if item not in self.config_payload["pipelines"]
            )

    @property
    def configuration_error(self) -> str | None:
        if self.configuration_issue == "upgrade_required":
            return "Upgrade the processing server before changing its configuration."
        if self.configuration_issue == "activation_failed":
            return f"Processing server {self.server.id} could not activate the requested configuration."
        if self.configuration_issue:
            return f"Processing server {self.server.id}: configuration update not confirmed."
        return None


def _processing_settings_payload(
    settings: AppSettings,
    *,
    can_share_settings: Callable[[str], bool] | None = None,
    shareable_extension_ids: Callable[[], set[str]] | None = None,
) -> dict[str, Any]:
    """Only the origin's ready public extensions can authorize a remote update or removal."""
    candidates = shareable_extension_ids() if shareable_extension_ids else settings.extensions.keys()
    managed = sorted(identifier for identifier in candidates if can_share_settings and can_share_settings(identifier))
    timezone = settings.core.get("timezone")
    if not managed and timezone is None:
        return {}
    projected = AppSettings(
        core={"timezone": timezone} if timezone is not None else {},
        extensions={key: settings.extensions[key] for key in managed if key in settings.extensions},
    )
    return {**projected.model_dump(mode="json"), "managed_extension_ids": managed}


def _remote_config_payload(
    pipelines: list[Pipeline],
    *,
    settings_payload: dict[str, Any],
    registry: OperatorRegistry | None = None,
) -> dict[str, Any]:
    contracts = required_operator_configs(pipelines, registry) if registry else {}
    required = required_transport_capabilities(pipelines, registry) if registry else set()
    if "managed_extension_ids" in settings_payload:
        required.add(MANAGED_EXTENSION_SETTINGS_CAPABILITY)
    return {
        **({"required_operator_configs": contracts} if contracts else {}),
        "required_capabilities": sorted(required),
        "pipelines": [p.model_dump(mode="json") for p in pipelines],
        **({"settings": settings_payload} if settings_payload else {}),
    }


class PipelinesOrchestrator:
    def __init__(
        self,
        *,
        config_store: ConfigStore,
        operator_registry: OperatorRegistry,
        compiler: PipelineGraphCompiler,
        notifications: NotificationsRuntime,
        files_dir,
        poll_interval_s: float = 1.0,
        runtime_dependencies: PipelineRuntimeDependencies | None = None,
        automatic_controller=None,
        can_share_settings: Callable[[str], bool] | None = None,
        shareable_extension_ids: Callable[[], set[str]] | None = None,
    ) -> None:
        self._config_store = config_store
        self._can_share_settings = can_share_settings
        self._shareable_extension_ids = shareable_extension_ids
        self._automatic = automatic_controller
        self._registry = operator_registry
        self._compiler = compiler
        self._notifications = notifications
        self._files_dir = files_dir
        self._poll_interval_s = float(poll_interval_s)
        self._runtime_deps_base = runtime_dependencies or PipelineRuntimeDependencies()
        if self._runtime_deps_base.execution_scheduler is None:
            self._runtime_deps_base.execution_scheduler = ExecutionScheduler()

        self._stop = asyncio.Event()
        self._reload = asyncio.Event()
        self._task: asyncio.Task[None] | None = None

        self._pipelines: dict[str, _PipelineHandle] = {}
        self._local_bundle: _BundleHandle | None = None
        self._inboxes: dict[str, BoundedChannel[dict[str, Any]]] = {}
        self._servers: dict[str, _ServerHandle] = {}
        self._restored_visit_sinks: dict[tuple[str, str], set[str]] | None = None
        self._last_sig: str = ""
        self._failed_local_plan: tuple[str, str] | None = None
        self._last_settings_sig: str = ""
        self._last_shared_settings: dict[str, Any] | None = None
        self._last_remote_sig: str = ""
        self._remote_snapshot: AppConfig | None = None
        self._last_error: str | None = None
        self._activation_errors: dict[str, str] = {}
        self._activation_issues: dict[str, list[dict[str, str]]] = {}
        self._activation_retry_requested = False
        self._last_activation_compositions: list[Composition] = []
        self._reconcile_lock = asyncio.Lock()
        self._notifications.invalidate_occurrence_runtime = self.invalidate_occurrence
        if self._runtime_deps_base.demand_registry is not None:
            self._runtime_deps_base.demand_registry.changed = self.trigger_reload

    def start(self) -> None:
        if self._task is not None:
            return
        self._task = asyncio.create_task(self._run(), name="toposync.pipelines.orchestrator")

    async def stop(self) -> None:
        self._stop.set()
        if self._task is not None:
            self._task.cancel()
            try:
                await self._task
            except asyncio.CancelledError:
                pass
            self._task = None
        await self._stop_all()
        demands = self._runtime_deps_base.demand_registry
        if demands is not None:
            for identifier in list(demands.flow_leases.values()):
                demands.release(identifier, "manual_flow_host_stopped")
            demands.flow_leases.clear()
        await self._runtime_deps_base.execution_scheduler.shutdown()

    async def invalidate_occurrence(self, identifier: str) -> None:
        async with self._reconcile_lock:
            demands = self._runtime_deps_base.demand_registry
            if demands is not None:
                demands.invalidate_occurrence(identifier)
            if self._runtime_deps_base.inspection_store is not None:
                self._runtime_deps_base.inspection_store.invalidate_occurrence(identifier)
            runtimes = [handle.runtime for handle in self._pipelines.values()]
            if self._local_bundle is not None:
                runtimes.append(self._local_bundle.runtime)
            results = await asyncio.gather(*(runtime.invalidate_occurrence(identifier) for runtime in runtimes), return_exceptions=True)
            for result in results:
                if isinstance(result, BaseException):
                    raise result

    def trigger_reload(self) -> None:
        self._failed_local_plan = None
        self._activation_retry_requested = bool(self._activation_errors)
        self._reload.set()

    def status(self) -> dict[str, Any]:
        pipelines: list[dict[str, Any]] = []
        local_bundle: dict[str, Any] | None = None
        graph_info = self.graph_runtime_info()

        if self._local_bundle is not None:
            try:
                local_bundle = self._local_bundle.runtime.snapshot()
            except Exception as exc:  # noqa: BLE001
                local_bundle = {"error": str(exc)}
            for pipeline in self._local_bundle.pipelines:
                pipelines.append(
                    {
                        "name": pipeline.name,
                        "mode": "bundle",
                        "reason": "consumer_demand" if pipeline.name.startswith("demand_") else "pipeline_enabled",
                        "processing_server_id": "local",
                        "started_at": self._local_bundle.started_at,
                        "bundle_name": getattr(
                            self._local_bundle.runtime, "bundle_name", "local_bundle"
                        ),
                    },
                )

        pipelines.extend(
            [
                {
                    "name": name,
                    "mode": handle.mode,
                    "processing_server_id": getattr(
                        handle.pipeline, "processing_server_id", "local"
                    ),
                    "started_at": handle.started_at,
                    "snapshot": handle.runtime.snapshot(),
                }
                for name, handle in sorted(self._pipelines.items(), key=lambda item: item[0])
            ],
        )
        servers = [
            {
                "id": sid,
                "kind": handle.server.kind,
                "url": handle.server.url,
                "started_at": handle.started_at,
                "last_event_id": handle.last_event_id,
                "event_epoch": handle.event_epoch,
                "continuity_error": handle.continuity_error,
                "configuration_issue": handle.configuration_issue,
                "affected_pipelines": list(handle.affected_pipelines),
                "applied_revision": handle.applied_revision,
                "observability_applied_records": handle.observability_applied_records,
                "observability_skipped_records": handle.observability_skipped_records,
            }
            for sid, handle in sorted(self._servers.items(), key=lambda item: item[0])
        ]
        return {
            "running": self._task is not None and not self._stop.is_set(),
            "local_bundle": local_bundle,
            "pipelines": pipelines,
            "servers": servers,
            "graph_info": {"graphs": graph_info},
            "last_error": self._last_error or next(
                (item.configuration_error for item in self._servers.values() if item.configuration_error), None
            ),
            "activation_errors": dict(self._activation_errors),
        }

    def graph_runtime_info(self) -> list[dict[str, Any]]:
        graphs: list[dict[str, Any]] = []
        if self._local_bundle is not None:
            try:
                info = self._local_bundle.runtime.graph_runtime_info()
                info["mode"] = "bundle"
                info["processing_server_id"] = "local"
                info["started_at"] = self._local_bundle.started_at
                graphs.append(info)
            except Exception as exc:  # noqa: BLE001
                graphs.append({"graph_id": "local_bundle", "error": str(exc)})
        for name, handle in sorted(self._pipelines.items(), key=lambda item: item[0]):
            try:
                info = handle.runtime.graph_runtime_info(graph_id=name)
                info["mode"] = handle.mode
                info["processing_server_id"] = getattr(
                    handle.pipeline, "processing_server_id", "local"
                )
                info["started_at"] = handle.started_at
                graphs.append(info)
            except Exception as exc:  # noqa: BLE001
                graphs.append({"graph_id": name, "error": str(exc)})
        return graphs

    async def _run(self) -> None:
        while not self._stop.is_set():
            self._reload.clear()
            try:
                await self._reconcile()
            except Exception as exc:  # noqa: BLE001
                self._last_error = str(exc)
                logger.warning("pipelines reconcile failed: %s", exc)
            try:
                await asyncio.wait_for(
                    self._reload.wait(),
                    timeout=self._poll_interval_s,
                )
            except TimeoutError:
                pass
            except asyncio.CancelledError:
                raise

    async def _reconcile(self) -> None:
        async with self._reconcile_lock:
            await self._reconcile_plan()

    async def _reconcile_plan(self, *, reviewed_activities: set[str] | None = None) -> None:
        # An edit may overtake an in-flight POST. Resolve one newer snapshot
        # immediately; continuous edits yield to the normal reload loop.
        for _ in range(2):
            await self._reconcile_snapshot(reviewed_activities=reviewed_activities)
            if not any(handle.superseded for handle in self._servers.values()):
                return
            self._last_sig = self._last_remote_sig = ""

    def _bind_restored_visits(self, saved: list[Pipeline], desired: list[Pipeline]) -> list[Pipeline]:
        # Automatic consumers bind their activation on individual leases. Direct
        # recipes need the same policy, but only if already enabled at startup.
        previous = self._restored_visit_sinks
        if previous == {}:
            return desired
        restored = {}
        for item in saved:
            key = item.name, item.graph.get("uid")
            if not item.enabled or not isinstance(key[1], str) or (previous is not None and key not in previous):
                continue
            if tracks_visits(item.graph):
                consumers = {
                    node["uid"] for node in item.graph["nodes"]
                    if isinstance(node, dict) and isinstance(node.get("uid"), str)
                    and node.get("operator") in VISIT_CONSUMERS
                }
                if previous is not None:
                    consumers.intersection_update(previous[key])
                if consumers:
                    restored[key] = consumers
        self._restored_visit_sinks = restored
        bound = []
        for pipeline in desired:
            graph = pipeline.graph
            consumers = restored.get((pipeline.name, graph.get("uid")))
            if consumers:
                nodes = [restored_visit_consumer(node) if node.get("uid") in consumers else node
                         for node in graph["nodes"]]
                pipeline = pipeline.model_copy(update={"graph": {**graph, "nodes": nodes}})
            bound.append(pipeline)
        return bound

    async def _reconcile_snapshot(self, *, reviewed_activities: set[str] | None) -> None:
        config = await self._config_store.get_config()
        if self._automatic is not None:
            await self._automatic.prepare_config(config)
        pipelines = [*config.pipelines, *self._automatic.managed_pipelines] if self._automatic else config.pipelines
        servers = await self._config_store.list_processing_servers()
        settings = config.settings
        settings_payload = self._shared_settings(settings)
        # Local activation can depend on private settings. Only the shared projection
        # controls updates to running processing servers.
        local_settings = settings.model_dump(
            mode="json", exclude={"core": {PROCESSING_SERVERS_KEY, EXTENSION_MANAGEMENT_KEY, "automatic"}},
        )
        settings_sig = json.dumps(local_settings, sort_keys=True, separators=(",", ":"))

        desired = [p for p in pipelines if getattr(p, "enabled", True) is not False]
        demands = self._runtime_deps_base.demand_registry
        if demands is not None:
            await self._prune_revoked_local_demands()
            demands.bind(pipelines)
            if self._automatic is not None:
                await self._automatic.synchronize(config)
            desired = demands.synchronize_flows(pipelines)
            await self._prune_revoked_local_demands()
            desired = [pipeline for pipeline in desired if not demands.pipeline_blocked(pipeline)]
            desired.extend(demands.pipelines())
        desired = self._bind_restored_visits(config.pipelines, desired)
        services = self._runtime_deps_base.services
        producers = result_producers(pipelines)
        preparation_errors = {
            pipeline.name: "automatic_source_unavailable"
            for pipeline in pipelines if pipeline.enabled and suspended_graph(pipeline.graph, producers)
        }
        desired = [pipeline for pipeline in desired if not suspended_graph(pipeline.graph, producers)]
        if services is not None:
            providers = services.list_ids("pipelines.prepare_remote.")
            if providers:
                prepared = []
                for pipeline in desired:
                    if pipeline.processing_server_id != "local":
                        try:
                            for provider in providers:
                                pipeline = await services.call(provider, pipeline=pipeline, configuration=config)
                        except Exception:
                            preparation_errors[pipeline.name] = "Remote geometry preparation unavailable"
                            continue
                    prepared.append(pipeline)
                desired = prepared
        desired_sig = json.dumps(
            {
                "pipelines": [p.model_dump(mode="json") for p in desired],
                "servers": [s.model_dump(mode="json") for s in servers],
                "preparation_errors": preparation_errors,
            },
            sort_keys=True,
            separators=(",", ":"),
        )

        if self._failed_local_plan == (desired_sig, settings_sig):
            return

        # Retrying a reviewed activity after installing a dependency may leave
        # the compiled graph unchanged. Do not restart other failed activities
        # just because they share that dependency.
        leases = self._automatic.leases if self._automatic is not None else {}
        automatic_demands = {"demand_" + lease: activity for activity, lease in leases.items()}
        retry, deferred = set(), set()
        if reviewed_activities is not None:
            for name in self._activation_issues.keys() & automatic_demands.keys():
                if automatic_demands[name] in reviewed_activities:
                    retry.add(name)
                else:
                    deferred.add(name)
        preflight_required = (
            desired_sig != self._last_sig
            or bool(retry)
            or self._activation_retry_requested
            or (bool(self._activation_errors) and (
                settings_sig != self._last_settings_sig
                or config.compositions != self._last_activation_compositions
            ))
        )
        if preflight_required:
            self._activation_retry_requested = False
            activation_errors: dict[str, str] = dict(preparation_errors)
            activation_issues: dict[str, list[dict[str, str]]] = {}
            for pipeline in desired:
                if pipeline.name in deferred:
                    activation_errors[pipeline.name] = self._activation_errors[pipeline.name]
                    activation_issues[pipeline.name] = self._activation_issues[pipeline.name]
                    continue
                try:
                    await self._config_store.validate_pipeline_activation(pipeline, config=config)
                except Exception as exc:  # noqa: BLE001
                    if isinstance(exc, PipelineActivationError):
                        activation_issues[pipeline.name] = exc.issues
                    if pipeline.name in automatic_demands:
                        message = "Pipeline cannot be enabled"
                        detail = activation_issues.get(pipeline.name) or message
                    else:
                        message = str(exc) if isinstance(exc, PipelineValidationError) else "Activation checks unavailable"
                        detail = message
                    activation_errors[pipeline.name] = message
                    logger.warning("pipeline activation blocked name=%s: %s", pipeline.name, detail)
            if demands is not None:
                for pipeline in pipelines:
                    if pipeline.name in activation_errors and pipeline.graph.get("meta", {}).get("result_consumer"):
                        demands.reject_flow(pipeline, activation_errors[pipeline.name])
            if await self._config_store.get_config() != config:
                # A user may disable or edit a pipeline while remote preflight waits.
                # Reconcile the new snapshot before starting any of its predecessors.
                self._activation_retry_requested = True
                return
            self._activation_errors = activation_errors
            self._activation_issues = activation_issues
            self._last_activation_compositions = [item.model_copy(deep=True) for item in config.compositions]
        # Keep rejected configurations out of both origins and remote config sync.
        # Failed preflight is retried only after a relevant edit or explicit reload.
        desired = [pipeline for pipeline in desired if pipeline.name not in self._activation_errors]
        if demands is not None:
            desired = [pipeline for pipeline in desired if all(
                demands.allowed(node["config"]["demand_id"])
                for node in pipeline.graph.get("nodes", []) if node.get("config", {}).get("demand_id")
            )]

        self._remote_snapshot = config
        servers_by_id = {s.id: s for s in servers}
        local: list[Pipeline] = []
        remote_groups: dict[str, list[Pipeline]] = {}
        for p in desired:
            sid = str(getattr(p, "processing_server_id", "") or "").strip() or "local"
            if sid == "local":
                local.append(p)
            else:
                remote_groups.setdefault(sid, []).append(p)

        if desired_sig == self._last_sig and not preflight_required:
            self._last_settings_sig = settings_sig
            if settings_payload != self._last_shared_settings:
                await self._sync_remote_settings(remote_groups=remote_groups, settings_payload=settings_payload)
            else:
                await self._ensure_remote_configs(
                    remote_groups=remote_groups,
                    settings_payload=settings_payload,
                )
            return

        if local:
            if not await self._start_local_bundle(local, catalog=[*pipelines, *[p for p in desired if p.name not in {item.name for item in pipelines}]]):
                self._failed_local_plan = (desired_sig, settings_sig)
                return
        elif self._local_bundle is not None:
            await self._local_bundle.runtime.stop()
            self._local_bundle = None

        self._failed_local_plan = None
        self._last_settings_sig = settings_sig

        remote_sig = json.dumps({
            "groups": {sid: [pipeline.model_dump(mode="json") for pipeline in group] for sid, group in remote_groups.items()},
            "servers": [server.model_dump(mode="json") for server in servers],
        }, sort_keys=True)
        if remote_sig == self._last_remote_sig:
            self._last_sig = desired_sig
            if settings_payload != self._last_shared_settings:
                await self._sync_remote_settings(remote_groups=remote_groups, settings_payload=settings_payload)
            return
        # A cancelled cutover must not leave an old signature suppressing the next reconciliation.
        self._last_sig = self._last_remote_sig = ""
        # Revoke before any candidate can block on another destination.
        for sid, handle in list(self._servers.items()):
            group = remote_groups.get(sid, [])
            previous = [Pipeline.model_validate(item) for item in handle.config_payload["pipelines"]]
            retained = [item for item in previous if item in group]
            if not retained or servers_by_id.get(sid) != handle.server:
                await self._stop_server(handle)
            elif handle.superseded or len(retained) != len(previous):
                if await finish_commit(self._rebind_retained(handle, retained, settings_payload)):
                    raise asyncio.CancelledError

        existing = {sid: group for sid, group in remote_groups.items() if sid in self._servers}
        if existing:
            await self._ensure_remote_configs(remote_groups=existing, settings_payload=settings_payload)
        for sid, group in remote_groups.items():
            server = servers_by_id.get(sid)
            if server is None:
                logger.warning("unknown processing server id=%s", sid)
                continue
            if sid in existing:
                continue
            started = await self._start_remote_server(server, group, settings_payload=settings_payload)
            if started is not False:
                await self._resume_remote_origins(
                    _remote_config_payload(group, settings_payload=settings_payload, registry=self._registry)
                )
        self._last_sig = desired_sig
        self._last_remote_sig = remote_sig
        self._last_shared_settings = settings_payload

    async def _sync_remote_settings(
        self,
        *,
        remote_groups: dict[str, list[Pipeline]],
        settings_payload: dict[str, Any],
    ) -> None:
        if await self._ensure_remote_configs(remote_groups=remote_groups, settings_payload=settings_payload):
            self._last_shared_settings = settings_payload

    async def _ensure_remote_configs(
        self,
        *,
        remote_groups: dict[str, list[Pipeline]],
        settings_payload: dict[str, Any],
    ) -> bool:
        confirmed = True
        for sid, group in remote_groups.items():
            handle = self._servers.get(sid)
            if handle is None or handle.continuity_error or handle.superseded:
                confirmed = False
                continue
            payload = _remote_config_payload(group, settings_payload=settings_payload, registry=self._registry)
            async with handle.update_lock:
                try:
                    status = await handle.transport.status()
                    names = status.get("pipelines")
                    exact = bool(status.get("active")) and isinstance(names, list) and sorted(names) == sorted(
                        pipeline.name for pipeline in group
                    )
                    prepared = status.get("configuration_protocol") == PREPARED_CONFIGURATION
                    unchanged = handle.confirmed and payload == handle.config_payload
                    if exact and unchanged and (not prepared or (
                        handle.applied_revision and status.get("applied_revision") == handle.applied_revision
                    )):
                        handle.clear_issue()
                        continue
                    if not prepared and status.get("active") and handle.confirmed and not unchanged:
                        handle.clear_issue()
                        handle.configuration_issue = "upgrade_required"
                        confirmed = False
                        continue
                    await self._configure_server(handle, payload)
                    if handle.superseded:
                        confirmed = False
                except Exception as exc:
                    confirmed = False
                    handle.record_failure(exc, payload)
                    logger.warning("processing config not confirmed server=%s error=%s", sid, type(exc).__name__)
        return confirmed

    def _shared_settings(self, settings: AppSettings) -> dict[str, Any]:
        return _processing_settings_payload(
            settings, can_share_settings=self._can_share_settings, shareable_extension_ids=self._shareable_extension_ids,
        )

    async def _still_authorized(
        self, snapshot: AppConfig | None, server: ProcessingServer, payload: dict[str, Any],
    ) -> bool:
        if snapshot is None:
            return True
        current = await self._config_store.get_config()
        if current is snapshot:
            return True
        # Compare saved flows, not their runtime projections, which can carry
        # resolved geometry or an expanded result dependency.
        names = {item["name"] for item in payload["pipelines"]}

        def relevant(config: AppConfig) -> dict[str, Pipeline]:
            return {item.name: item for item in config.pipelines if item.name in names}

        def destination(config: AppConfig) -> dict[str, Any] | None:
            return next((item for item in config.settings.core.get(PROCESSING_SERVERS_KEY, [])
                         if item.get("id") == server.id), None)

        return (
            relevant(current) == relevant(snapshot)
            and destination(current) == destination(snapshot)
            and self._shared_settings(current.settings) == self._shared_settings(snapshot.settings)
        )

    async def _configure_server(self, handle: _ServerHandle, payload: dict[str, Any]) -> None:
        # Prepare consumers off the routing table. A rejected producer must
        # never receive an inbox, even if the first packets race the response.
        snapshot = self._remote_snapshot
        candidates = []
        private = "private_artifacts_v1" in payload.get("required_capabilities", [])
        replacing = private != ("private_artifacts_v1" in handle.config_payload.get("required_capabilities", []))
        transport = self._transport_for(handle.server) if replacing else handle.transport
        accepted = False
        try:
            for item in payload["pipelines"]:
                pipeline = Pipeline.model_validate(item)
                if pipeline.enabled and (replacing or pipeline.name not in self._inboxes):
                    origin = await self._prepare_origin(pipeline, private_stream=private)
                    if origin:
                        candidates.append(origin)
            if not await self._still_authorized(snapshot, handle.server, payload):
                handle.superseded = True
                return
            result = await transport.push_config(payload)
            if not await self._still_authorized(snapshot, handle.server, payload):
                # Track the remote snapshot for revocation without publishing
                # its candidate inboxes, even for an edit with the same name.
                handle.superseded = True
                handle.config_payload = payload
                if handle.pump_task is not asyncio.current_task():
                    await self._stop_pump(handle)
                if replacing:
                    await handle.transport.close()
                    handle.transport = transport
                return
            accepted = True
        finally:
            if handle.superseded:
                handle.confirmed = False
                self._reload.set()
            if not accepted:
                if replacing and transport is not handle.transport:
                    await transport.close()
                for candidate in candidates:
                    await candidate.runtime.stop()

        revision = (result or {}).get("applied_revision")
        if replacing:
            async def switch_stream() -> None:
                await self._stop_server(handle, release=False)
                for candidate in candidates:
                    self._publish_origin(candidate)
                self._attach_stream(handle.server, transport, payload, applied_revision=revision)

            if await finish_commit(switch_stream()):
                raise asyncio.CancelledError
            return

        for candidate in candidates:
            self._publish_origin(candidate)
        handle.config_payload = payload
        handle.applied_revision = revision
        handle.confirmed = True
        handle.clear_issue()

    async def _stop_all(self) -> None:
        await self._stop_remote()
        if self._local_bundle is not None:
            try:
                await self._local_bundle.runtime.stop()
            finally:
                self._local_bundle = None

    async def _rebind_retained(
        self, handle: _ServerHandle, retained: list[Pipeline], settings_payload: dict[str, Any],
    ) -> None:
        # A revoked pipeline invalidates the old stream, not the surviving producers.
        # Confirm the retained subset before any fallible preparation of additions.
        previous_private = "private_artifacts_v1" in handle.config_payload.get("required_capabilities", [])
        retained_private = "private_artifacts_v1" in required_transport_capabilities(retained, self._registry)
        keep = {item.name for item in retained} if previous_private == retained_private else set()
        await self._stop_server(handle, keep_origins=keep, release=False)
        previous_settings = handle.config_payload.get("settings", {})
        await self._start_remote_server(
            handle.server, retained, settings_payload=previous_settings if previous_settings == settings_payload else {},
        )

    @staticmethod
    async def _stop_pump(handle: _ServerHandle) -> None:
        handle.pump_task.cancel()
        try:
            await handle.pump_task
        except asyncio.CancelledError:
            pass

    async def _stop_server(
        self, handle: _ServerHandle, *, keep_origins: set[str] | frozenset[str] = frozenset(), release: bool = True,
    ) -> None:
        await self._stop_pump(handle)
        await self._suspend_remote_origins(handle.server.id, keep=keep_origins)
        try:
            if release:
                await handle.transport.release_config()
        except Exception as exc:
            logger.warning("processing config release failed server=%s: %s", handle.server.id, type(exc).__name__)
        finally:
            self._servers.pop(handle.server.id, None)
            try:
                await handle.transport.close()
            except Exception:
                logger.exception("Processing transport shutdown failed server=%s", handle.server.id)

    async def _stop_remote(self) -> None:
        for handle in list(self._servers.values()):
            await self._stop_server(handle)
        for name in list(self._pipelines):
            await self._retire_origin(name)
        self._inboxes.clear()

    def _build_runtime_dependencies(
        self,
        *,
        origin_inbox: BoundedChannel[dict[str, Any]] | None,
        pipelines: list[Pipeline],
    ) -> PipelineRuntimeDependencies:
        base = self._runtime_deps_base
        return PipelineRuntimeDependencies(
            config_store=self._config_store,
            services=base.services,
            files_dir=self._files_dir,
            pipeline_snapshot_store=getattr(base, "pipeline_snapshot_store", None),
            notifications_upsert=partial(self._notifications.upsert, live_pipeline=True),
            origin_inbox=origin_inbox,
            classifier_backend_factory=base.classifier_backend_factory,
            detector_backend_factory=base.detector_backend_factory,
            segmenter_backend_factory=base.segmenter_backend_factory,
            pose_backend_factory=base.pose_backend_factory,
            tracker_backend_factory=base.tracker_backend_factory,
            vision_model_registry=base.vision_model_registry,
            processing_emit_projected_event=base.processing_emit_projected_event,
            pipeline_stats_store=base.pipeline_stats_store,
            pipeline_telemetry_store=base.pipeline_telemetry_store,
            pipeline_observability_sink=base.pipeline_observability_sink,
            inspection_store=base.inspection_store,
            inspection_node_occurrences=base.inspection_node_occurrences,
            demand_registry=base.demand_registry,
            inspection_revisions={pipeline.name: pipeline_inspection_revision(pipeline) for pipeline in pipelines},
            pipeline_storage_manager=base.pipeline_storage_manager,
            pipeline_graph_limits_by_pipeline=base.pipeline_graph_limits_by_pipeline,
            execution_scheduler=base.execution_scheduler,
            artifact_max_bytes_per_packet=base.artifact_max_bytes_per_packet,
            artifact_max_total_bytes_per_pipeline=base.artifact_max_total_bytes_per_pipeline,
            artifact_global_counter=base.artifact_global_counter,
            logger=logger,
        )

    async def _prune_revoked_local_demands(self) -> None:
        handle = self._local_bundle
        demands = self._runtime_deps_base.demand_registry
        if handle is None or demands is None:
            return
        configured = {pipeline.name: pipeline for pipeline in handle.pipelines}
        survivors = tuple(pipeline for pipeline in handle.runtime.report.pipelines
            if all(demands.allowed(node.normalized_config["demand_id"])
                   for node in pipeline.nodes if node.operator_id in {"core.demand_sink", "core.demand_consumer"})
            and not demands.pipeline_blocked(configured[pipeline.name]))
        if len(survivors) == len(handle.runtime.report.pipelines):
            return
        if not survivors:
            await handle.runtime.stop()
            self._local_bundle = None
            return
        report = CompilationReport(survivors, {})
        try:
            await handle.runtime.reconcile(report)
        finally:
            if handle.runtime.report is report:
                names = {pipeline.name for pipeline in survivors}
                handle.pipelines = [pipeline for pipeline in handle.pipelines if pipeline.name in names]

    async def _start_local_bundle(self, pipelines: list[Pipeline], *, catalog: list[Pipeline]) -> bool:
        try:
            report = self._compiler.compile_many(pipelines, catalog=catalog)
        except GraphCompileError as exc:
            self._last_error = "Local plan rejected"
            logger.warning("local plan rejected (%s)", type(exc).__name__)
            return False

        deps = self._build_runtime_dependencies(origin_inbox=None, pipelines=[*catalog, *pipelines])
        if self._local_bundle is not None:
            try:
                await self._local_bundle.runtime.reconcile(report, deps)
            except Exception as exc:
                self._last_error = "Local plan preparation failed"
                logger.warning("local plan preparation failed (%s)", type(exc).__name__)
                return False
            finally:
                if self._local_bundle.runtime.report is report:
                    self._local_bundle.pipelines = list(pipelines)
            if self._last_error and self._last_error.startswith("Local plan"):
                self._last_error = None
            return True
        try:
            runtime = PipelineBundleRuntime(
                report=report,
                registry=self._registry,
                dependencies=deps,
                bundle_name="local_bundle",
            )
        except SharedRuntimeBuildError as exc:
            logger.warning("local bundle build failed: %s", exc)
            return False
        except Exception as exc:  # noqa: BLE001
            logger.warning("local bundle init failed: %s", exc)
            return False

        try:
            await runtime.start()
        except Exception as exc:  # noqa: BLE001
            logger.warning("local bundle start failed: %s", exc)
            return False

        self._local_bundle = _BundleHandle(
            pipelines=list(pipelines), runtime=runtime, started_at=time.time()
        )
        return True

    async def _start_local_pipeline(self, pipeline: Pipeline) -> None:
        try:
            compiled = self._compiler.compile_pipeline(pipeline)
        except GraphCompileError as exc:
            logger.warning("pipeline compile failed name=%s: %s", pipeline.name, exc)
            return

        deps = self._build_runtime_dependencies(origin_inbox=None, pipelines=[pipeline])
        runtime = PipelineRuntime(compiled=compiled, registry=self._registry, dependencies=deps)
        await runtime.start()
        self._pipelines[pipeline.name] = _PipelineHandle(
            pipeline=pipeline, runtime=runtime, started_at=time.time(), mode="local"
        )

    async def _start_origin_pipeline_for_remote(self, pipeline: Pipeline, *, private_stream: bool | None = None) -> None:
        origin = await self._prepare_origin(pipeline, private_stream=private_stream)
        if origin:
            self._publish_origin(origin)

    def _publish_origin(self, origin: _PipelineHandle) -> None:
        inbox = origin.runtime.dependencies.origin_inbox
        assert inbox is not None
        self._inboxes[origin.pipeline.name] = inbox
        self._pipelines[origin.pipeline.name] = origin

    async def _prepare_origin(self, pipeline: Pipeline, *, private_stream: bool | None) -> _PipelineHandle | None:
        graphs = build_distributed_graphs(pipeline, self._registry)
        if graphs.origin_graph is None:
            logger.warning("pipeline has no origin graph name=%s (skipping)", pipeline.name)
            return

        private = private_stream if private_stream is not None else "private_artifacts_v1" in required_transport_capabilities([pipeline], self._registry)
        inbox = BoundedChannel[dict[str, Any]](
            name=f"origin_inbox[{pipeline.name}]",
            maxsize=PRIVATE_INBOX_MAX_ITEMS if private else 64,
            drop_policy=DropPolicy.BLOCK if private else DropPolicy.DROP_OLDEST,
        )
        origin_pipeline = Pipeline(name=pipeline.name, graph=graphs.origin_graph)
        compiled = self._compiler.compile_pipeline(origin_pipeline)

        deps = self._build_runtime_dependencies(origin_inbox=inbox, pipelines=[pipeline])
        runtime = PipelineRuntime(compiled=compiled, registry=self._registry, dependencies=deps)
        await runtime.start()
        return _PipelineHandle(pipeline=pipeline, runtime=runtime, started_at=time.time(), mode="origin")

    async def _retire_origin(self, name: str) -> None:
        inbox = self._inboxes.pop(name, None)
        if inbox is not None:
            inbox.revoke()
        handle = self._pipelines.get(name)
        if handle is not None:
            await handle.runtime.stop()
            if self._pipelines.get(name) is handle:
                self._pipelines.pop(name, None)

    async def _suspend_remote_origins(
        self, server_id: str, *, keep: set[str] | frozenset[str] = frozenset(),
    ) -> None:
        for name, handle in list(self._pipelines.items()):
            if name not in keep and handle.mode == "origin" and handle.pipeline.processing_server_id == server_id:
                await self._retire_origin(name)

    async def _resume_remote_origins(self, config_payload: dict[str, Any]) -> None:
        private = "private_artifacts_v1" in config_payload.get("required_capabilities", [])
        for item in config_payload.get("pipelines", []):
            if self._stop.is_set():
                return
            pipeline = Pipeline.model_validate(item)
            if pipeline.enabled and pipeline.name not in self._inboxes:
                await self._start_origin_pipeline_for_remote(pipeline, private_stream=private)

    async def _start_remote_server(
        self,
        server: ProcessingServer,
        pipelines: list[Pipeline],
        *,
        settings_payload: dict[str, Any],
    ) -> bool:
        if server.kind != "http":
            logger.warning(
                "processing server kind=%s not supported yet (id=%s)", server.kind, server.id
            )
            return False
        transport = self._transport_for(server)
        payload = _remote_config_payload(
            pipelines, settings_payload=settings_payload, registry=self._registry
        )

        first_config_attempt = asyncio.get_running_loop().create_future()

        handle = self._attach_stream(server, transport, payload, first_config_attempt=first_config_attempt)
        await asyncio.wait((first_config_attempt, handle.pump_task), return_when=asyncio.FIRST_COMPLETED)
        return first_config_attempt.done() and first_config_attempt.result()

    @staticmethod
    def _transport_for(server: ProcessingServer) -> HttpProcessingTransport:
        return HttpProcessingTransport(
            base_url=server.url,
            username=getattr(server, "username", ""),
            password=getattr(server, "password", ""),
        )

    def _attach_stream(
        self, server: ProcessingServer, transport: HttpProcessingTransport, payload: dict[str, Any],
        *, first_config_attempt: asyncio.Future[bool] | None = None, applied_revision: str | None = None,
    ) -> _ServerHandle:
        # A negotiated replacement already has its first confirmation. Only
        # fresh connections and subsequent reconnects must send configuration.
        async def pump() -> None:
            last_event_id = 0
            event_epoch = ""
            backoff_s = 0.5
            needs_configuration = first_config_attempt is not None
            private = "private_artifacts_v1" in payload.get("required_capabilities", [])

            async def acknowledge() -> None:
                handle = self._servers.get(server.id)
                if handle is not None:
                    handle.last_event_id = last_event_id
                    handle.event_epoch = event_epoch
                try:
                    if event_epoch:
                        await transport.ack(last_event_id, event_epoch=event_epoch)
                    else:
                        await transport.ack(last_event_id)
                except ProcessingContinuityError:
                    raise
                except Exception as exc:  # noqa: BLE001
                    # An ACK failure does not prove the data stream failed. Its
                    # accepted inbox packets must remain available to consumers.
                    logger.warning("processing acknowledgment failed server=%s: %s", server.id, exc)

            try:
                while True:
                    try:
                        handle = self._servers[server.id]
                        if needs_configuration and not handle.superseded:
                            try:
                                async with handle.update_lock:
                                    await self._configure_server(handle, handle.config_payload)
                            except Exception as exc:
                                handle.record_failure(exc, handle.config_payload)
                                raise
                            finally:
                                if first_config_attempt is not None and not first_config_attempt.done():
                                    first_config_attempt.set_result(handle.confirmed)
                        if handle.superseded:
                            return
                        needs_configuration = True
                        async for event in transport.stream_events(
                            last_event_id=last_event_id, event_epoch=event_epoch,
                        ):
                            backoff_s = 0.5
                            try:
                                eid = int(event.get("event_id") or 0)
                            except Exception:
                                eid = 0
                            event_type = str(event.get("event_type") or "").strip()
                            incoming_epoch = str(event.get("event_epoch") or "").strip()
                            if not private and event_type == PROCESSING_READY_EVENT_TYPE:
                                if incoming_epoch and incoming_epoch != event_epoch:
                                    if event_epoch:
                                        async with handle.update_lock:
                                            await self._suspend_remote_origins(server.id)
                                            await self._resume_remote_origins(handle.config_payload)
                                    event_epoch = incoming_epoch
                                    last_event_id = 0
                                continue
                            if not private and incoming_epoch != event_epoch:
                                continue
                            if not private and event_epoch and eid > 0 and eid <= last_event_id:
                                await acknowledge()
                                continue
                            if event_type == OBSERVABILITY_BATCH_EVENT_TYPE:
                                self._apply_processing_observability_event(server.id, event)
                                if eid:
                                    last_event_id = max(last_event_id, eid)
                                    await acknowledge()
                                continue
                            if event_type and event_type != PROJECTED_PACKET_EVENT_TYPE:
                                if private:
                                    raise ProcessingContinuityError("unsupported_private_event_type")
                                if eid:
                                    last_event_id = max(last_event_id, eid)
                                    await acknowledge()
                                continue
                            name = str(event.get("pipeline_name") or "").strip()
                            if handle.superseded:
                                return
                            if name not in self._inboxes and handle.update_lock.locked():
                                # New producer packets can race the HTTP confirmation.
                                async with handle.update_lock:
                                    if handle.superseded:
                                        return
                            origin = self._pipelines.get(name)
                            inbox = self._inboxes.get(name)
                            if origin and origin.pipeline.processing_server_id != server.id:
                                inbox = None
                            if inbox is None:
                                if private:
                                    raise ProcessingContinuityError("private_origin_inbox_missing")
                                if eid:
                                    last_event_id = max(last_event_id, eid)
                                    await acknowledge()
                                continue
                            put_result = await inbox.put(
                                event, timeout_s=None if private else 0.05, cancel_event=self._stop,
                            )
                            if private and not put_result.accepted:
                                raise ProcessingContinuityError("private_origin_inbox_rejected")
                            if eid and put_result.accepted:
                                last_event_id = max(last_event_id, eid)
                                await acknowledge()
                    except asyncio.CancelledError:
                        raise
                    except ProcessingContinuityError as exc:
                        handle = self._servers.get(server.id)
                        if handle is not None:
                            handle.continuity_error = str(exc)
                        self._last_error = f"Processing server {server.id}: {exc}; delivery suspended"
                        logger.error("processing continuity lost server=%s reason=%s", server.id, exc)
                        return
                    except Exception as exc:  # noqa: BLE001
                        logger.warning("processing pump failed server=%s: %s", server.id, exc)
                    if not private:
                        async with handle.update_lock:
                            await self._suspend_remote_origins(server.id)
                    await asyncio.sleep(backoff_s)
                    backoff_s = min(10.0, backoff_s * 1.5)
            except asyncio.CancelledError:
                raise
            finally:
                handle = self._servers.get(server.id)
                if handle is not None:
                    handle.last_event_id = last_event_id
                    handle.event_epoch = event_epoch

        pump_task = asyncio.create_task(pump(), name=f"processing_pump[{server.id}]")
        handle = _ServerHandle(
            server=server,
            transport=transport,
            pump_task=pump_task,
            config_payload=payload,
            applied_revision=applied_revision,
            confirmed=first_config_attempt is None,
        )

        self._servers[server.id] = handle
        return handle

    def _apply_processing_observability_event(
        self,
        server_id: str,
        event: dict[str, Any],
    ) -> None:
        handle = self._servers.get(server_id)
        try:
            result = apply_observability_batch(
                event,
                stats_store=self._runtime_deps_base.pipeline_stats_store,
                telemetry_store=self._runtime_deps_base.pipeline_telemetry_store,
                apply_image_markers=False,
            )
        except Exception as exc:  # noqa: BLE001
            logger.warning("processing observability apply failed server=%s: %s", server_id, exc)
            if handle is not None:
                handle.observability_skipped_records += len(event.get("records") or [])
            return
        if handle is not None:
            handle.observability_applied_records += int(result.get("applied") or 0)
            handle.observability_skipped_records += int(result.get("skipped") or 0)
