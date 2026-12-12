"""Bind remote crossing graphs to the origin's saved geometry and physical view."""

from __future__ import annotations

from toposync.runtime.config_store import AppConfig, Composition, Pipeline
from toposync.runtime.services import ServiceRegistry

from .line_barriers import resolve_barriers
from .pipelines.postprocess import (
    PreparedCompositionMapping,
    _parse_mapping_control_point_sets_from_props,
)
from .processing.composition_revision import composition_revision


def _pick(data: dict, keys: str) -> dict:
    return {key: data[key] for key in keys.split() if key in data}


async def _panorama_snapshot(services, camera_id, composition_id, reference):
    source_id = reference.get("source_id") if isinstance(reference, dict) else None
    if not source_id:
        return {"applies": True, "reason": "panorama_reference_invalid"}
    try:
        active = await services.call(
            "cameras.panorama.get_active",
            camera_id=camera_id,
            source_id=source_id,
            composition_id=composition_id,
        )
    except Exception:
        active = None
    job = active.get("job") if isinstance(active, dict) and active.get("applies") is True else None
    if not isinstance(job, dict):
        reason = active.get("reason") if isinstance(active, dict) else None
        return {"applies": True, "reason": reason or "panorama_unavailable"}
    if (reference.get("job_id"), reference.get("revision"), source_id) != (
        job.get("id"),
        job.get("revision"),
        job.get("source_id"),
    ):
        return {"applies": True, "reason": "panorama_revision_mismatch"}
    result = _pick(job, "id revision source_id camera_id composition_id")
    solution = job.get("solution") or {}
    result["solution"] = _pick(solution, "type matrix inverse_matrix support_polygon")
    result["solution"]["quality"] = _pick(
        solution.get("quality") or {},
        "status reasons number_of_fit_points median_fit_error_uv p95_fit_error_uv image_threshold_uv "
        "median_fit_error_radians p95_fit_error_radians angular_threshold_radians",
    )
    profile = job.get("profile") or {}
    result["profile"] = _pick(profile, "lens position_tolerance zoom pan_axis tilt_axis")
    binding = job.get("source_panorama")
    if isinstance(binding, dict):
        # The visual localizer verifies this exact artifact and frame on the processing
        # server. A missing reference never falls back to the last known camera pose.
        result["source_panorama"] = {
            "id": binding.get("id"),
            "geometry": _pick(
                binding.get("geometry") or {}, "projection source_size framing model_digest"
            ),
        }
    return {"applies": True, "job": result}


def _connected_values(graph, start, operators, key, *, upstream=False):
    nodes = {node["id"]: node for node in graph.get("nodes", [])}
    links = {}
    for edge in graph.get("edges", []):
        source, target = edge["from"]["node"], edge["to"]["node"]
        if upstream:
            source, target = target, source
        links.setdefault(source, []).append(target)
    pending, visited, values = [start], set(), set()
    while pending:
        current = pending.pop()
        if current in visited:
            continue
        visited.add(current)
        node = nodes[current]
        if node["operator"] in operators and node.get("config", {}).get(key):
            values.add(node["config"][key])
        pending.extend(links.get(current, ()))
    return values


async def prepare_crossing_pipeline(
    *, services: ServiceRegistry, pipeline: Pipeline, configuration: AppConfig
):
    nodes = pipeline.graph.get("nodes", [])
    barrier_operators = {"camera.line_crossing", "camera.passage_exposure"}
    crossing_nodes = [node for node in nodes if node.get("operator") in barrier_operators]
    if not crossing_nodes and not any(
        node.get("operator") == "camera.camera_mapping"
        and "prepared_composition_mapping" in node.get("config", {})
        for node in nodes
    ):
        return pipeline
    compositions = {item.id: item for item in configuration.compositions}
    updated_nodes = []
    for node in nodes:
        config = node.get("config", {})
        operator = node.get("operator")
        if operator in barrier_operators:
            composition = compositions.get(config.get("composition_id"))
            barriers, _missing = resolve_barriers(composition, config.get("element_ids", ()))
            config = {
                **config,
                "prepared_barriers": [item.model_dump(mode="json") for item in barriers],
            }
            if operator == "camera.passage_exposure":
                config["prepared_map_revision"] = (
                    composition_revision(composition) if composition else None
                )
        elif operator == "camera.camera_mapping":
            # Always strip execution-only values from an editable graph.
            if "prepared_composition_mapping" in config:
                config = {
                    key: value
                    for key, value in config.items()
                    if key != "prepared_composition_mapping"
                }
            composition_id = config.get("composition_id")
            scope_ids = _connected_values(
                pipeline.graph, node["id"], barrier_operators, "composition_id"
            )
            if not composition_id:
                if len(scope_ids) == 1:
                    (composition_id,) = scope_ids
                elif scope_ids:
                    raise ValueError(
                        "A camera mapping feeding multiple compositions needs an explicit reference"
                    )
            if composition_id not in scope_ids:
                updated_nodes.append({**node, "config": config})
                continue
            composition = compositions.get(composition_id)
            camera_id = config.get("camera_id")
            camera_ids = _connected_values(
                pipeline.graph, node["id"], {"camera.source"}, "camera_id", upstream=True
            )
            if not camera_id and len(camera_ids) == 1:
                (camera_id,) = camera_ids
            sources = _connected_values(
                pipeline.graph, node["id"], {"camera.source"}, "source_id", upstream=True
            )
            elements = (
                [
                    element
                    for element in composition.elements
                    if element.props.get("camera_id") == camera_id
                ]
                if composition and camera_id
                else []
            )
            calibrated_sets = []
            panorama = None
            if len(elements) == 1:
                props = elements[0].props
                calibrated_sets = [
                    item
                    for item in _parse_mapping_control_point_sets_from_props(props)
                    if len(item.control_points) >= 4
                    and (
                        not sources
                        or not item.compatible_source_ids
                        or sources.intersection(item.compatible_source_ids)
                    )
                ]
                if props.get("panorama_mapping") is not None:
                    panorama = await _panorama_snapshot(
                        services, camera_id, composition.id, props["panorama_mapping"]
                    )
            if (
                not calibrated_sets
                and panorama is None
                and not (config.get("calibrated_views") or config.get("control_point_sets"))
            ):
                panorama = {"applies": True, "reason": "composition_camera_reference_unavailable"}
            # Replace any transported or user-supplied preparation with the origin's snapshot.
            if composition is None:
                raise ValueError("No origin composition for the selected camera mapping")
            prepared = PreparedCompositionMapping(
                revision=composition_revision(composition),
                control_point_sets=tuple(calibrated_sets),
                panorama=panorama,
            )
            config = {
                **config,
                "composition_id": composition_id,
                "camera_id": camera_id or "",
                "prepared_composition_mapping": prepared.model_dump(mode="json"),
            }
        updated_nodes.append(
            {**node, "config": config} if config is not node.get("config") else node
        )
    return pipeline.model_copy(update={"graph": {**pipeline.graph, "nodes": updated_nodes}})


def register_crossing_preparation(services: ServiceRegistry, app):
    prepared_graphs = {}
    prepared_configuration: AppConfig | None = None

    async def prepare(*, pipeline, configuration):
        nonlocal prepared_configuration
        if configuration is not prepared_configuration:
            prepared_graphs.clear()
            prepared_configuration = configuration
        previous = prepared_graphs.get(pipeline.name)
        if previous is not None and previous[0] == pipeline:
            return previous[1]
        result = await prepare_crossing_pipeline(
            services=services, pipeline=pipeline, configuration=configuration
        )
        # Store successful, bound geometry only. A temporarily unavailable
        # panorama must be checked again even if the composition wasn't edited.
        if result is not pipeline and not any(
            (node.get("config", {}).get("prepared_composition_mapping") or {}).get("panorama")
            for node in result.graph["nodes"]
        ):
            if len(prepared_graphs) >= 256:
                prepared_graphs.clear()
            prepared_graphs[pipeline.name] = (pipeline, result)
        return result

    services.register("pipelines.prepare_remote.cameras_crossings", prepare)
    snapshot: AppConfig | None = None
    revisions = {}
    barriers = {}

    async def validate(*, evidence):
        nonlocal snapshot
        configuration = await app.state.config_store.get_config()
        if snapshot is not configuration:
            snapshot = configuration
            revisions.clear()
            barriers.clear()
        identifier = evidence.get("composition_id")
        element_id = evidence.get("element_id")
        if not isinstance(identifier, str) or not isinstance(element_id, str):
            return False
        composition: Composition | None = next(
            (item for item in configuration.compositions if item.id == identifier), None
        )
        if composition is None:
            return False
        if identifier not in barriers:
            elements = [element.id for element in composition.elements]
            all_barriers, _ = resolve_barriers(composition, elements) if elements else ([], [])
            automatic = {
                element.id
                for element in composition.elements
                if element.props.get("crossing_automatic", True) is True
            }
            barriers[identifier] = {
                item.id: (item.revision, item.id in automatic) for item in all_barriers
            }
        current = barriers[identifier].get(element_id)
        if not current or current[0] != evidence.get("revision"):
            return False
        if evidence.get("automatic_barriers") and not current[1]:
            return False
        if evidence.get("map_revision") is not None:
            if identifier not in revisions:
                revisions[identifier] = composition_revision(composition)
            if revisions[identifier] != evidence["map_revision"]:
                return False
        if evidence.get("panorama_revision") is not None:
            pointers = [
                element.props.get("panorama_mapping")
                for element in composition.elements
                if element.props.get("camera_id") == evidence.get("camera_id")
                and element.props.get("panorama_mapping") is not None
            ]
            if len(pointers) != 1 or not isinstance(pointers[0], dict):
                return False
            return (
                pointers[0].get("status") == "ready"
                and pointers[0].get("source_id") == evidence.get("source_id")
                and pointers[0].get("job_id") == evidence.get("calibrated_view_id")
                and pointers[0].get("revision") == evidence["panorama_revision"]
            )
        return True

    services.register("composition_evidence.validate.cameras_line_crossing", validate)
