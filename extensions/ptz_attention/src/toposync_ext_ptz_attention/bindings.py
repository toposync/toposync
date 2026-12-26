from __future__ import annotations

from dataclasses import dataclass
from typing import Any, Literal

from toposync.runtime.pipelines.inspection import pipeline_inspection_revision

from .constants import OPERATOR_ID_REQUEST
from .models import AttentionIntent, AttentionProfile, effective_mode, operator_profile_id


ObserverBindingIssue = Literal[
    "observer_binding_not_effective",
    "observer_camera_indeterminate",
    "event_focus_path_unavailable",
    "optical_observer_mismatch",
    "same_head_observer_acknowledgement_required",
]


@dataclass(frozen=True, slots=True)
class AttentionBinding:
    pipeline_name: str
    node_id: str
    profile_id: str
    event_type: str
    event_type_field: str
    enabled: bool
    observer_camera_ids: tuple[str, ...]
    observer_determined: bool
    focus_source_id: str = ""
    focus_revision: str = ""

    @property
    def observer_camera_id(self) -> str | None:
        if not self.observer_determined:
            return None
        return self.observer_camera_ids[0]

    def public_payload(self) -> dict[str, Any]:
        return {
            "pipeline_name": self.pipeline_name,
            "node_id": self.node_id,
            "profile_id": self.profile_id,
            "event_type": self.event_type,
            "event_type_field": self.event_type_field,
            "enabled": self.enabled,
            "observer_camera_id": self.observer_camera_id,
        }


def _focus_branch(pipeline, nodes) -> tuple[str, str]:
    """Only Cameras can certify the source-to-occurrence path it will execute."""
    if not any(node.get("operator") == "camera.parking_activity" for node in nodes.values()):
        return "", ""
    try:
        from toposync_ext_cameras.panorama_optical_bindings import event_focus_path
    except ImportError as error:
        # Only the optional contract itself may be absent during a rolling upgrade.
        if error.name != "toposync_ext_cameras.panorama_optical_bindings":
            raise
        return "", ""
    sources = [node.get("config") for node in nodes.values() if node.get("operator") == "camera.source"]
    if len(sources) != 1 or not isinstance(sources[0], dict):
        return "", ""
    source_id = sources[0].get("source_id")
    try:
        path = event_focus_path(pipeline, sources[0].get("camera_id"), source_id)
    except (AttributeError, KeyError, TypeError, ValueError):
        return "", ""
    return (source_id, path["pipeline_revision"]) if path else ("", "")


def attention_bindings(pipelines: list[Any]) -> list[AttentionBinding]:
    result: list[AttentionBinding] = []
    for pipeline in pipelines:
        graph = getattr(pipeline, "graph", None)
        if not isinstance(graph, dict) or graph.get("schema_version") != 2:
            continue
        raw_nodes = graph.get("nodes")
        raw_nodes = raw_nodes if isinstance(raw_nodes, list) else []
        nodes = {
            node_id: raw_node
            for raw_node in raw_nodes
            if isinstance(raw_node, dict)
            and (node_id := str(raw_node.get("id") or raw_node.get("uid") or "").strip())
        }
        incoming = _incoming_nodes(graph.get("edges"), known_node_ids=set(nodes))
        focus_source, focus_revision = _focus_branch(pipeline, nodes)
        for node_id, raw_node in nodes.items():
            if str(raw_node.get("operator") or "").strip() != OPERATOR_ID_REQUEST:
                continue
            config = raw_node.get("config")
            config = config if isinstance(config, dict) else {}
            observer_camera_ids, observer_determined = _upstream_observer_cameras(
                node_id,
                nodes=nodes,
                incoming=incoming,
            )
            camera_id = str(config.get("camera_id") or "").strip()
            source_id = str(config.get("source_id") or "").strip()
            composition_id = str(config.get("composition_id") or "").strip()
            profile_id = (
                operator_profile_id(camera_id)
                if camera_id and source_id and composition_id
                else str(config.get("profile_id") or "").strip()
            )
            result.append(
                AttentionBinding(
                    pipeline_name=str(getattr(pipeline, "name", "") or "").strip(),
                    node_id=node_id,
                    profile_id=profile_id,
                    event_type=str(config.get("event_type") or "").strip(),
                    event_type_field=str(config.get("event_type_field") or "").strip(),
                    enabled=bool(getattr(pipeline, "enabled", True)),
                    observer_camera_ids=observer_camera_ids,
                    observer_determined=observer_determined,
                    focus_source_id=focus_source,
                    focus_revision=focus_revision,
                )
            )
    result.sort(key=lambda item: (item.pipeline_name, item.node_id))
    return result


def live_observer_binding_issue(
    profile: AttentionProfile,
    bindings: list[AttentionBinding],
    *,
    pipeline_name: str = "",
    node_id: str = "",
    require_effective_binding: bool = False,
) -> ObserverBindingIssue | None:
    if not profile.event_focus and effective_mode(profile) not in {"live_preset", "live_panorama"}:
        return None
    matches = [
        binding
        for binding in bindings
        if binding.enabled
        and binding.profile_id == profile.id
        and (not pipeline_name or binding.pipeline_name == pipeline_name)
        and (not node_id or binding.node_id == node_id)
    ]
    if not matches:
        return "observer_binding_not_effective" if require_effective_binding or profile.event_focus else None
    if any(not binding.observer_determined for binding in matches):
        return "observer_camera_indeterminate"
    if profile.optical_point and any(binding.observer_camera_id != profile.camera_id for binding in matches):
        return "optical_observer_mismatch"
    if profile.event_focus and any(
        binding.focus_source_id != profile.source_id or not binding.focus_revision for binding in matches
    ):
        return "event_focus_path_unavailable"
    if not profile.same_head_observer_acknowledged and any(
        binding.observer_camera_id == profile.camera_id for binding in matches
    ):
        return "same_head_observer_acknowledgement_required"
    return None


async def check_observer_binding(config_store, profile: AttentionProfile, *, pipeline_name: str,
                                 node_id: str, inspection_revisions=None) -> tuple[str | None, str]:
    """Check the actual runtime origin. Another enabled branch cannot attest this one."""
    if not profile.event_focus and effective_mode(profile) not in {"live_preset", "live_panorama"}:
        return None, ""
    if not pipeline_name or not node_id:
        return "observer_binding_not_effective", ""
    try:
        config = await config_store.get_config()
    except Exception:
        return "observer_binding_check_unavailable", ""
    pipelines = [item for item in getattr(config, "pipelines", ()) if item.name == pipeline_name]
    if len(pipelines) != 1:
        return "observer_binding_not_effective", ""
    bindings = attention_bindings(pipelines)
    issue = live_observer_binding_issue(profile, bindings, pipeline_name=pipeline_name,
                                        node_id=node_id, require_effective_binding=True)
    if issue or not profile.event_focus:
        return issue, ""
    if inspection_revisions and inspection_revisions.get(pipeline_name) != pipeline_inspection_revision(pipelines[0]):
        return "event_focus_pipeline_changed", ""
    return None, next(binding.focus_revision for binding in bindings if binding.node_id == node_id)


def event_focus_binding(intent: AttentionIntent) -> dict:
    return dict(pipeline_id=intent.pipeline_name, node_id=intent.node_id, profile_id=intent.profile_id,
                pipeline_revision=intent.event_evidence.get("pipeline_revision"))


async def event_focus_binding_issue(config_store, profile: AttentionProfile, intent: AttentionIntent) -> str | None:
    """Repeat the check for internal submissions and immediately before departure."""
    if not profile.event_focus:
        return None
    if (intent.profile_id != profile.id or intent.ptz_device_id != profile.ptz_device_id
            or intent.key != f"{profile.ptz_device_id}:{intent.pipeline_name}:{intent.node_id}:{intent.event_id}"):
        return "observer_binding_not_effective"
    issue, revision = await check_observer_binding(config_store, profile, pipeline_name=intent.pipeline_name,
                                                    node_id=intent.node_id)
    if issue:
        return issue
    if revision != intent.event_evidence.get("pipeline_revision"):
        return "event_focus_pipeline_changed"
    return None


def _incoming_nodes(raw_edges: Any, *, known_node_ids: set[str]) -> dict[str, set[str]]:
    incoming: dict[str, set[str]] = {}
    if not isinstance(raw_edges, list):
        return incoming
    for raw_edge in raw_edges:
        if not isinstance(raw_edge, dict):
            continue
        source = raw_edge.get("from")
        target = raw_edge.get("to")
        if not isinstance(source, dict) or not isinstance(target, dict):
            continue
        source_id = str(source.get("node") or "").strip()
        target_id = str(target.get("node") or "").strip()
        if source_id not in known_node_ids or target_id not in known_node_ids:
            continue
        incoming.setdefault(target_id, set()).add(source_id)
    return incoming


def _upstream_observer_cameras(
    node_id: str,
    *,
    nodes: dict[str, dict[str, Any]],
    incoming: dict[str, set[str]],
) -> tuple[tuple[str, ...], bool]:
    pending = list(incoming.get(node_id, ()))
    visited: set[str] = set()
    source_count = 0
    source_with_camera_count = 0
    camera_ids: set[str] = set()
    while pending:
        upstream_id = pending.pop()
        if upstream_id in visited:
            continue
        visited.add(upstream_id)
        raw_node = nodes.get(upstream_id, {})
        if str(raw_node.get("operator") or "").strip() == "camera.source":
            source_count += 1
            config = raw_node.get("config")
            config = config if isinstance(config, dict) else {}
            camera_id = str(config.get("camera_id") or "").strip()
            if camera_id:
                source_with_camera_count += 1
                camera_ids.add(camera_id)
        pending.extend(incoming.get(upstream_id, ()))
    determined = source_count == 1 and source_with_camera_count == 1 and len(camera_ids) == 1
    return tuple(sorted(camera_ids)), determined
