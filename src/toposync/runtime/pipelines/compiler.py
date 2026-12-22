from __future__ import annotations

import hashlib
import json
from collections import defaultdict, deque
from copy import deepcopy
from dataclasses import dataclass, field
from functools import partial
from typing import Any, Callable

from pydantic import ValidationError

from toposync.runtime.config_store import Pipeline

from .graph_schema_v2 import PipelineGraphV2Spec
from .operator_registry import OperatorDefinition, OperatorRegistry
from .runtime import DropPolicy


class GraphCompileError(ValueError):
    def __init__(self, message: str, *, validation_errors: list[dict[str, Any]] | None = None):
        super().__init__(message)
        self.validation_errors = validation_errors or []


CancelCheck = Callable[[], None]


def _check_cancelled(cancel_check: CancelCheck | None) -> None:
    if cancel_check is not None:
        cancel_check()


@dataclass(frozen=True, slots=True)
class _CompileNode:
    uid: str
    node_id: str
    operator_id: str
    config: dict[str, Any]
    resource_scope: dict[str, str] = field(default_factory=dict)
    origins: tuple[tuple[str, str], ...] = ()


@dataclass(frozen=True, slots=True)
class _CompileEdge:
    uid: str
    source_node: str
    source_port: str
    target_node: str
    target_port: str
    channel_maxsize: int
    channel_drop_policy: DropPolicy
    traffic_modality: str = "data.record"
    traffic_semantic_class: str = "data"
    traffic_continuous: bool = False
    traffic_loss_tolerance: str = "lossy_updates_only"
    queue_max_artifact_bytes: int | None = None
    queue_max_age_ms: int | None = None
    queue_key_policy: str = "none"
    queue_key_path: str = ""
    backpressure_mode: str = "pause_upstream"
    backpressure_warn_at_utilization: float = 0.7
    backpressure_critical_at_utilization: float = 0.9
    backpressure_propagate_pressure: bool = True
    preserve_open: bool = True
    preserve_close: bool = True
    compact_updates: bool = True
    debug_sample_headers: bool = True
    debug_retain_last: int = 10
    debug_retain_artifact_refs: bool = True
    debug_retain_artifact_data: bool = False


@dataclass(frozen=True, slots=True)
class _CompileGraph:
    schema_version: int
    nodes: tuple[_CompileNode, ...]
    edges: tuple[_CompileEdge, ...]
    limits: dict[str, Any]


@dataclass(frozen=True, slots=True)
class CompiledNode:
    uid: str
    node_id: str
    operator_id: str
    normalized_config: dict[str, Any]
    signature: str
    shareable: bool
    origins: tuple[tuple[str, str], ...] = ()
    has_external_effect: bool = False


@dataclass(frozen=True, slots=True)
class CompiledEdge:
    uid: str
    source_node_id: str
    source_port: str
    target_node_id: str
    target_port: str
    channel_maxsize: int
    channel_drop_policy: DropPolicy
    traffic_modality: str = "data.record"
    traffic_semantic_class: str = "data"
    traffic_continuous: bool = False
    traffic_loss_tolerance: str = "lossy_updates_only"
    queue_max_artifact_bytes: int | None = None
    queue_max_age_ms: int | None = None
    queue_key_policy: str = "none"
    queue_key_path: str = ""
    backpressure_mode: str = "pause_upstream"
    backpressure_warn_at_utilization: float = 0.7
    backpressure_critical_at_utilization: float = 0.9
    backpressure_propagate_pressure: bool = True
    preserve_open: bool = True
    preserve_close: bool = True
    compact_updates: bool = True
    debug_sample_headers: bool = True
    debug_retain_last: int = 10
    debug_retain_artifact_refs: bool = True
    debug_retain_artifact_data: bool = False

    def as_contract_dict(self) -> dict[str, Any]:
        return {
            "traffic": {
                "modality": self.traffic_modality,
                "semantic_class": self.traffic_semantic_class,
                "continuous": self.traffic_continuous,
                "loss_tolerance": self.traffic_loss_tolerance,
            },
            "queue": {
                "max_items": self.channel_maxsize,
                "max_artifact_bytes": self.queue_max_artifact_bytes,
                "max_age_ms": self.queue_max_age_ms,
                "drop_policy": self.channel_drop_policy.value,
                "key_policy": self.queue_key_policy,
                "key_path": self.queue_key_path,
            },
            "backpressure": {
                "mode": self.backpressure_mode,
                "warn_at_utilization": self.backpressure_warn_at_utilization,
                "critical_at_utilization": self.backpressure_critical_at_utilization,
                "propagate_pressure": self.backpressure_propagate_pressure,
            },
            "lifecycle": {
                "preserve_open": self.preserve_open,
                "preserve_close": self.preserve_close,
                "compact_updates": self.compact_updates,
            },
            "debug": {
                "sample_headers": self.debug_sample_headers,
                "retain_last": self.debug_retain_last,
                "retain_artifact_refs": self.debug_retain_artifact_refs,
                "retain_artifact_data": self.debug_retain_artifact_data,
            },
        }


@dataclass(frozen=True, slots=True)
class CompiledPipeline:
    name: str
    schema_version: int
    nodes: tuple[CompiledNode, ...]
    edges: tuple[CompiledEdge, ...]
    topological_order: tuple[str, ...]
    limits: dict[str, Any]


@dataclass(frozen=True, slots=True)
class SharedNodeOccurrence:
    pipeline_name: str
    node_id: str
    signature: str


@dataclass(frozen=True, slots=True)
class CompilationReport:
    pipelines: tuple[CompiledPipeline, ...]
    shared_signatures: dict[str, tuple[SharedNodeOccurrence, ...]]


class PipelineGraphCompiler:
    def __init__(self, registry: OperatorRegistry) -> None:
        self._registry = registry

    def compile_pipeline(
        self,
        pipeline: Pipeline,
        *,
        cancel_check: CancelCheck | None = None,
    ) -> CompiledPipeline:
        _check_cancelled(cancel_check)
        try:
            graph = _parse_graph(pipeline.graph)
        except Exception as exc:  # noqa: BLE001
            raise GraphCompileError(f"Invalid graph schema: {exc}") from exc

        node_map: dict[str, _CompileNode] = {}
        node_uid_seen: set[str] = set()
        for node in graph.nodes:
            _check_cancelled(cancel_check)
            if node.node_id in node_map:
                raise GraphCompileError(f"Duplicate node id: {node.node_id}")
            if node.uid in node_uid_seen:
                raise GraphCompileError(f"Duplicate node uid: {node.uid}")
            node_uid_seen.add(node.uid)
            node_map[node.node_id] = node

        edge_list = list(graph.edges)
        adjacency: dict[str, set[str]] = defaultdict(set)
        indegree: dict[str, int] = {node_id: 0 for node_id in node_map}
        incoming_edges: dict[str, list[_CompileEdge]] = defaultdict(list)
        target_port_seen: set[tuple[str, str]] = set()
        edge_uid_seen: set[str] = set()

        for edge in edge_list:
            _check_cancelled(cancel_check)
            if edge.uid in edge_uid_seen:
                raise GraphCompileError(f"Duplicate edge uid: {edge.uid}")
            edge_uid_seen.add(edge.uid)
            if not edge.preserve_open or not edge.preserve_close:
                raise GraphCompileError(
                    f"Edge '{edge.uid}' must preserve OPEN and CLOSE lifecycle packets",
                )
            src = edge.source_node
            dst = edge.target_node
            if src not in node_map:
                raise GraphCompileError(f"Edge source node not found: {src}")
            if dst not in node_map:
                raise GraphCompileError(f"Edge target node not found: {dst}")
            if dst not in adjacency[src]:
                adjacency[src].add(dst)
                indegree[dst] += 1
            incoming_edges[dst].append(edge)
            target_port_key = (dst, edge.target_port)
            if target_port_key in target_port_seen:
                raise GraphCompileError(
                    f"Node '{dst}' has multiple incoming edges for input port '{edge.target_port}'",
                )
            target_port_seen.add(target_port_key)

        topology_checks = []
        normalized_config_by_node: dict[str, dict[str, Any]] = {}
        definition_by_node: dict[str, OperatorDefinition] = {}
        input_ports_by_node: dict[str, set[str]] = {}
        output_ports_by_node: dict[str, set[str]] = {}
        input_modalities_by_node: dict[str, set[str]] = {}
        output_modalities_by_node: dict[str, set[str]] = {}

        for node in graph.nodes:
            _check_cancelled(cancel_check)
            operator = self._registry.get(node.operator_id)
            if operator is None:
                raise GraphCompileError(f"Unknown operator id: {node.operator_id}")

            try:
                normalized_config_by_node[node.node_id] = self._registry.normalize_config(
                    node.operator_id, node.config
                )
                definition_by_node[node.node_id] = operator.definition_for(normalized_config_by_node[node.node_id])
            except Exception as exc:  # noqa: BLE001
                cause = exc if isinstance(exc, ValidationError) else exc.__cause__
                errors = cause.errors(include_input=False, include_context=False, include_url=False) if isinstance(cause, ValidationError) else []
                raise GraphCompileError(
                    f"Invalid config for operator '{node.operator_id}' in node '{node.node_id}': {exc}",
                    validation_errors=[{"node_id": node.node_id, "operator_id": node.operator_id, **error} for error in errors],
                ) from exc
            if operator.validate_topology is not None:
                topology_checks.append((node, operator.validate_topology))
            input_ports_by_node[node.node_id] = {port.name for port in operator.definition.inputs}
            output_ports_by_node[node.node_id] = {port.name for port in operator.definition.outputs}
            input_modalities_by_node[node.node_id] = {
                str(item or "").strip()
                for item in operator.definition.input_modalities
                if str(item or "").strip()
            }
            output_modalities_by_node[node.node_id] = {
                str(item or "").strip()
                for item in operator.definition.output_modalities
                if str(item or "").strip()
            }

            required_input_ports = {
                port.name for port in operator.definition.inputs if port.required
            }
            available_inputs = {edge.target_port for edge in incoming_edges.get(node.node_id, [])}
            missing_required = sorted(required_input_ports - available_inputs)
            if missing_required:
                raise GraphCompileError(
                    f"Node '{node.node_id}' is missing required inputs: {', '.join(missing_required)}",
                )

        for edge in edge_list:
            _check_cancelled(cancel_check)
            src_ports = output_ports_by_node[edge.source_node]
            if edge.source_port not in src_ports:
                raise GraphCompileError(
                    f"Node '{edge.source_node}' has no output port '{edge.source_port}'",
                )
            dst_ports = input_ports_by_node[edge.target_node]
            if edge.target_port not in dst_ports:
                raise GraphCompileError(
                    f"Node '{edge.target_node}' has no input port '{edge.target_port}'",
                )
            if edge.traffic_modality:
                _validate_edge_modality(
                    edge=edge,
                    source_modalities=output_modalities_by_node[edge.source_node],
                    target_modalities=input_modalities_by_node[edge.target_node],
                )

        def _has_downstream_operator(start_node_id: str, operator_id: str) -> bool:
            seen: set[str] = set()
            q: deque[str] = deque(adjacency.get(start_node_id, ()))
            while q:
                _check_cancelled(cancel_check)
                node_id = q.popleft()
                if node_id in seen:
                    continue
                seen.add(node_id)
                node = node_map.get(node_id)
                if node is not None and node.operator_id == operator_id:
                    return True
                q.extend(adjacency.get(node_id, ()))
            return False

        for node, validate in topology_checks:
            _check_cancelled(cancel_check)
            config = deepcopy(normalized_config_by_node[node.node_id])
            try:
                reason = validate(config, partial(_has_downstream_operator, node.node_id))
            except Exception as exc:
                _check_cancelled(cancel_check)
                raise GraphCompileError(
                    f"Topology validation failed for '{node.operator_id}' in node '{node.node_id}'"
                ) from exc
            if reason is not None:
                if not isinstance(reason, str) or not reason.strip():
                    raise GraphCompileError(f"Invalid topology response for '{node.operator_id}'")
                raise GraphCompileError(reason)

        topological_order = _topological_sort(
            node_map=node_map,
            adjacency=adjacency,
            indegree=indegree,
            cancel_check=cancel_check,
        )
        signature_by_node: dict[str, str] = {}
        compiled_nodes: list[CompiledNode] = []
        compiled_edges: list[CompiledEdge] = []

        for node_id in topological_order:
            _check_cancelled(cancel_check)
            node = node_map[node_id]
            incoming = incoming_edges.get(node_id, [])
            upstream = sorted(
                [
                    {
                        "target_port": edge.target_port,
                        "source_port": edge.source_port,
                        "source_signature": signature_by_node.get(edge.source_node, ""),
                    }
                    for edge in incoming
                ],
                key=lambda item: (
                    item["target_port"],
                    item["source_port"],
                    item["source_signature"],
                ),
            )

            signature_payload = {
                "operator_id": node.operator_id,
                "config": normalized_config_by_node[node_id],
                "upstream": upstream,
            }
            shareable = definition_by_node[node_id].can_share(node.resource_scope)
            if node.resource_scope:
                signature_payload["resource_scope"] = node.resource_scope
            if not shareable:
                signature_payload["node_uid"] = node.uid
                signature_payload["pipeline_name"] = pipeline.name
            signature = _signature(signature_payload)
            signature_by_node[node_id] = signature
            compiled_nodes.append(
                CompiledNode(
                    uid=node.uid,
                    node_id=node_id,
                    operator_id=node.operator_id,
                    normalized_config=normalized_config_by_node[node_id],
                    signature=signature,
                    shareable=shareable,
                    has_external_effect=definition_by_node[node_id].has_external_effect,
                    origins=node.origins,
                ),
            )

        for edge in edge_list:
            _check_cancelled(cancel_check)
            compiled_edges.append(
                CompiledEdge(
                    uid=edge.uid,
                    source_node_id=edge.source_node,
                    source_port=edge.source_port,
                    target_node_id=edge.target_node,
                    target_port=edge.target_port,
                    channel_maxsize=int(edge.channel_maxsize),
                    channel_drop_policy=edge.channel_drop_policy,
                    traffic_modality=edge.traffic_modality,
                    traffic_semantic_class=edge.traffic_semantic_class,
                    traffic_continuous=edge.traffic_continuous,
                    traffic_loss_tolerance=edge.traffic_loss_tolerance,
                    queue_max_artifact_bytes=edge.queue_max_artifact_bytes,
                    queue_max_age_ms=edge.queue_max_age_ms,
                    queue_key_policy=edge.queue_key_policy,
                    queue_key_path=edge.queue_key_path,
                    backpressure_mode=edge.backpressure_mode,
                    backpressure_warn_at_utilization=edge.backpressure_warn_at_utilization,
                    backpressure_critical_at_utilization=(
                        edge.backpressure_critical_at_utilization
                    ),
                    backpressure_propagate_pressure=edge.backpressure_propagate_pressure,
                    preserve_open=edge.preserve_open,
                    preserve_close=edge.preserve_close,
                    compact_updates=edge.compact_updates,
                    debug_sample_headers=edge.debug_sample_headers,
                    debug_retain_last=edge.debug_retain_last,
                    debug_retain_artifact_refs=edge.debug_retain_artifact_refs,
                    debug_retain_artifact_data=edge.debug_retain_artifact_data,
                ),
            )
        compiled_edges = sorted(
            compiled_edges,
            key=lambda item: (
                item.source_node_id,
                item.source_port,
                item.target_node_id,
                item.target_port,
                item.uid,
            ),
        )

        return CompiledPipeline(
            name=pipeline.name,
            schema_version=graph.schema_version,
            nodes=tuple(compiled_nodes),
            edges=tuple(compiled_edges),
            topological_order=tuple(topological_order),
            limits=dict(graph.limits),
        )

    def compile_many(
        self,
        pipelines: list[Pipeline],
        *,
        cancel_check: CancelCheck | None = None,
        catalog: list[Pipeline] | None = None,
    ) -> CompilationReport:
        from .result_references import expand_result_references

        try:
            pipelines = expand_result_references(pipelines, catalog if catalog is not None else pipelines, self._registry)
        except ValueError as exc:
            raise GraphCompileError(str(exc)) from exc
        compiled = [
            self.compile_pipeline(pipeline, cancel_check=cancel_check) for pipeline in pipelines
        ]
        grouped: dict[str, list[SharedNodeOccurrence]] = defaultdict(list)
        for pipeline in compiled:
            _check_cancelled(cancel_check)
            for node in pipeline.nodes:
                _check_cancelled(cancel_check)
                if not node.shareable:
                    continue
                grouped[node.signature].append(
                    SharedNodeOccurrence(
                        pipeline_name=pipeline.name,
                        node_id=node.node_id,
                        signature=node.signature,
                    ),
                )
        shared = {
            signature: tuple(occurrences)
            for signature, occurrences in grouped.items()
            if len(occurrences) > 1
        }
        return CompilationReport(
            pipelines=tuple(compiled),
            shared_signatures=shared,
        )


def _topological_sort(
    *,
    node_map: dict[str, _CompileNode],
    adjacency: dict[str, set[str]],
    indegree: dict[str, int],
    cancel_check: CancelCheck | None = None,
) -> list[str]:
    queue = deque(sorted([node_id for node_id, degree in indegree.items() if degree == 0]))
    order: list[str] = []
    local_indegree = dict(indegree)

    while queue:
        _check_cancelled(cancel_check)
        current = queue.popleft()
        order.append(current)
        for nxt in sorted(adjacency.get(current, set())):
            _check_cancelled(cancel_check)
            local_indegree[nxt] -= 1
            if local_indegree[nxt] == 0:
                queue.append(nxt)

    if len(order) != len(node_map):
        cycle_nodes = sorted([node_id for node_id, degree in local_indegree.items() if degree > 0])
        raise GraphCompileError(
            f"Graph must be a DAG (cycle detected in nodes: {', '.join(cycle_nodes)})"
        )

    return order


def _signature(payload: dict[str, Any]) -> str:
    encoded = json.dumps(payload, sort_keys=True, ensure_ascii=True, separators=(",", ":"))
    return hashlib.sha256(encoded.encode("utf-8")).hexdigest()


def _parse_graph(raw_graph: dict[str, Any]) -> _CompileGraph:
    if not isinstance(raw_graph, dict):
        raise ValueError("Pipeline graph must be a JSON object with schema_version=2")
    raw_version = raw_graph.get("schema_version")
    try:
        schema_version = int(raw_version)
    except (TypeError, ValueError):
        raise ValueError(
            "Pipeline graph schema_version=2 is required; graph v1 is no longer supported"
        ) from None
    if schema_version != 2:
        raise ValueError(
            "Pipeline graph schema_version=2 is required; graph v1 is no longer supported"
        )
    return _parse_graph_v2(raw_graph)


def _parse_graph_v2(raw_graph: dict[str, Any]) -> _CompileGraph:
    payload = dict(raw_graph)
    payload.setdefault("uid", "graph")
    graph = PipelineGraphV2Spec.model_validate(payload)
    for node in graph.nodes:
        for key in ("production_scope", "resource_owner", "resource_partition"):
            if key in node.state and (
                not isinstance(node.state[key], str)
                or not node.state[key].strip()
                or len(node.state[key]) > 256
            ):
                raise GraphCompileError(f"Invalid resource scope: {key}")
    return _CompileGraph(
        schema_version=graph.schema_version,
        nodes=tuple(
            _CompileNode(
                uid=node.uid,
                node_id=node.id,
                operator_id=node.operator_id,
                config=dict(node.config),
                resource_scope={key: node.state[key] for key in ("production_scope", "resource_owner", "resource_partition") if node.state.get(key)},
                origins=((str(node.state["result_origin"]["pipeline"]), str(node.state["result_origin"]["node"])),)
                if isinstance(node.state.get("result_origin"), dict) else (),
            )
            for node in graph.nodes
        ),
        edges=tuple(
            _CompileEdge(
                uid=edge.uid,
                source_node=edge.source.node,
                source_port=edge.source.port,
                target_node=edge.target.node,
                target_port=edge.target.port,
                channel_maxsize=int(edge.queue.max_items),
                channel_drop_policy=edge.queue.drop_policy,
                traffic_modality=edge.traffic.modality,
                traffic_semantic_class=edge.traffic.semantic_class,
                traffic_continuous=edge.traffic.continuous,
                traffic_loss_tolerance=edge.traffic.loss_tolerance,
                queue_max_artifact_bytes=edge.queue.max_artifact_bytes,
                queue_max_age_ms=edge.queue.max_age_ms,
                queue_key_policy=edge.queue.key_policy,
                queue_key_path=edge.queue.key_path,
                backpressure_mode=edge.backpressure.mode,
                backpressure_warn_at_utilization=edge.backpressure.warn_at_utilization,
                backpressure_critical_at_utilization=edge.backpressure.critical_at_utilization,
                backpressure_propagate_pressure=edge.backpressure.propagate_pressure,
                preserve_open=edge.lifecycle.preserve_open,
                preserve_close=edge.lifecycle.preserve_close,
                compact_updates=edge.lifecycle.compact_updates,
                debug_sample_headers=edge.debug.sample_headers,
                debug_retain_last=edge.debug.retain_last,
                debug_retain_artifact_refs=edge.debug.retain_artifact_refs,
                debug_retain_artifact_data=edge.debug.retain_artifact_data,
            )
            for edge in graph.edges
        ),
        limits=dict(graph.limits),
    )


def _validate_edge_modality(
    *,
    edge: _CompileEdge,
    source_modalities: set[str],
    target_modalities: set[str],
) -> None:
    modality = str(edge.traffic_modality or "").strip()
    if source_modalities and not any(
        _modality_matches(modality, item) for item in source_modalities
    ):
        raise GraphCompileError(
            f"Edge '{edge.uid}' modality '{modality}' is incompatible with "
            f"source node '{edge.source_node}' output modalities: {', '.join(sorted(source_modalities))}",
        )
    if target_modalities and not any(
        _modality_matches(modality, item) for item in target_modalities
    ):
        raise GraphCompileError(
            f"Edge '{edge.uid}' modality '{modality}' is incompatible with "
            f"target node '{edge.target_node}' input modalities: {', '.join(sorted(target_modalities))}",
        )


def _modality_matches(edge_modality: str, operator_modality: str) -> bool:
    edge_value = str(edge_modality or "").strip()
    operator_value = str(operator_modality or "").strip()
    if not edge_value or not operator_value:
        return False
    return (
        edge_value == operator_value
        or edge_value.startswith(f"{operator_value}.")
        or operator_value.startswith(f"{edge_value}.")
    )
