"""A recovered track can only use the cursor of its connected recorder."""
from __future__ import annotations

from collections import defaultdict

from toposync.runtime.config_store import PipelineValidationError
from toposync.runtime.notifications.occurrences import Scope
from toposync.runtime.pipelines.compiler import CompiledNode, CompiledPipeline


def _identity(node: CompiledNode) -> tuple[str, str, Scope]:
    config = node.normalized_config
    if not all(config.get(key) for key in ("objective_id", "kind", "scope")):
        raise PipelineValidationError("Select an objective and camera scope for the tracked activity")
    return config["objective_id"], config["kind"], Scope.model_validate(config["scope"])


def validate_tracked_object_scope(*, compiled: CompiledPipeline, processing_server_id: str) -> None:
    activities = [node for node in compiled.nodes if node.operator_id == "vision.tracked_object_activity"]
    if not activities:
        return
    children = defaultdict(list)
    for edge in compiled.edges:
        children[edge.source_node_id].append(edge.target_node_id)
    nodes = {node.node_id: node for node in compiled.nodes}
    for activity in activities:
        expected = _identity(activity)
        pending = [activity.node_id]
        visited = set()
        found = False
        while pending:
            current = pending.pop()
            if current in visited:
                continue
            visited.add(current)
            node = nodes[current]
            if node.operator_id == "core.record_occurrence":
                if _identity(node) != expected:
                    raise PipelineValidationError("Tracked activity and recorder must share their objective and scope")
                found = True
            else:
                pending.extend(children[current])
        if not found:
            raise PipelineValidationError("Connect the tracked activity to an occurrence recorder")
