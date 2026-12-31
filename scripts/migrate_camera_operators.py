"""Offline migration for camera operators. See docs/migracao-operadores-camera.md."""

from __future__ import annotations

import argparse
import json
import os
import re
import sys
import tempfile
from copy import deepcopy
from pathlib import Path
from typing import Any, Literal

from pydantic import BaseModel, ConfigDict, Field, ValidationError, model_validator
from toposync_ext_cameras.area_events import register_area_occurrence_operator
from toposync_ext_cameras.audio_pipeline import register_audio_operator
from toposync_ext_cameras.event_context import register_recent_onvif_event_operator
from toposync_ext_cameras.passage_exposure import register_passage_exposure
from toposync_ext_cameras.pipelines import register_camera_pipeline_operators
from toposync_ext_cameras.pipelines.event_gate import register_event_gate_operator
from toposync_ext_cameras.pipelines.frame_occurrence import register_frame_occurrence_operator
from toposync_ext_cameras.pipelines.recording_reference import register_recording_reference_operator
from toposync_ext_cameras.pipelines.tracked_objects import register_tracked_objects_operator
from toposync_ext_cameras.unusual_passage import register_unusual_passage
from toposync_ext_home_assistant.camera_signals import CameraEventBinding
from toposync_ext_home_assistant.pipelines import register_home_assistant_pipeline_operators
from toposync_ext_streaming.pipelines.operators import register_streaming_pipeline_operators
from toposync_ext_vision.entity_activity import register_entity_activity_operator

from scripts.camera_migration.python_source import MigrationError, operator, rewrite_python
from toposync.runtime.config_store import Pipeline
from toposync.runtime.pipelines import (
    OperatorRegistry,
    PipelineGraphCompiler,
    PipelineGraphV2Spec,
    register_builtin_operators,
)
from toposync.runtime.pipelines.templates import (
    CAMERAS_EXTENSION_ID,
    camera_default_source_ids_by_id,
)

FRIGATE = "com.toposync.frigate"
HOME_ASSISTANT = "com.toposync.home_assistant"
SENSOR_GATES = {
    "frigate.tapo_motion_gate": (["motion"], 5),
    "frigate.tapo_subject_gate": (["person", "pet"], 3),
}
OLD_REFERENCE = re.compile(
    r"""\b(?:payload|metadata)\s*(?:\.\s*|\[\s*['"])(?:frigate|tapo|subject_gate_open)\b"""
)
SYNTHETIC_SIGNAL = re.compile(
    r"""\b(?:payload|metadata)\s*(?:\.\s*|\[\s*['"])(?:onvif|onvif_gate_open)\b"""
)


class SegmentAssignment(BaseModel):
    model_config = ConfigDict(extra="forbid")
    camera_id: str = Field(min_length=1)
    source_id: str = Field(min_length=1)
    segment_policy: dict[str, Any]


class Inventory(BaseModel):
    model_config = ConfigDict(extra="forbid")
    motion_profile: Literal["original", "residential"] | None = None
    segment_policies: list[SegmentAssignment] = Field(default_factory=list)
    camera_event_bindings: list[CameraEventBinding] = Field(default_factory=list)

    @model_validator(mode="after")
    def _check_inventory(self):
        if len({binding.id for binding in self.camera_event_bindings}) != len(
            self.camera_event_bindings
        ):
            raise ValueError("duplicate binding identifier")
        if self.segment_policies and self.motion_profile != "residential":
            raise ValueError("segment policies require the residential profile")
        return self


def build_registry() -> OperatorRegistry:
    registry = OperatorRegistry()
    register_builtin_operators(registry)
    register_camera_pipeline_operators(registry)
    register_event_gate_operator(registry)
    register_recording_reference_operator(registry)
    register_tracked_objects_operator(registry)
    register_audio_operator(registry)
    register_unusual_passage(registry)
    register_passage_exposure(registry)
    register_recent_onvif_event_operator(registry)
    register_area_occurrence_operator(registry)
    register_frame_occurrence_operator(registry)
    register_entity_activity_operator(registry)
    register_home_assistant_pipeline_operators(registry)
    register_streaming_pipeline_operators(registry)
    return registry


def _exactly_one(rows, description):
    if len(rows) != 1:
        raise MigrationError(f"{description} ausente ou ambíguo")
    return rows[0]


def _segment_policy(value):
    try:
        from toposync_ext_frigate.segments import SegmentPolicy
    except ImportError:
        raise MigrationError("instale o conector atualizado para validar segment_policy") from None
    return SegmentPolicy.model_validate(value)


def _bind_motion(inventory, extensions, camera_id, source_id):
    if inventory.motion_profile is None:
        raise MigrationError("declare motion_profile no inventário")
    policy = None
    if inventory.motion_profile == "residential":
        assignment = _exactly_one(
            [
                row
                for row in inventory.segment_policies
                if (row.camera_id, row.source_id) == (camera_id, source_id)
            ],
            "perfil de segmentos",
        )
        policy = _segment_policy(assignment.segment_policy)
    if extensions is None:
        return
    settings = extensions.get(FRIGATE, {})
    binding = _exactly_one(
        [
            row
            for row in settings.get("bindings", [])
            if (row.get("camera_id"), row.get("source_id")) == (camera_id, source_id)
        ],
        "vínculo de movimento",
    )
    connection = _exactly_one(
        [
            item
            for item in settings.get("connections", [])
            if item["id"] == binding["connection_id"]
        ],
        "servidor de movimento",
    )
    if (
        not binding.get("frigate_camera_id")
        or not connection.get("mqtt_enabled", True)
        or not connection.get("mqtt_host")
    ):
        raise MigrationError("canal ou mensageria de movimento indisponível")
    if binding.get("segment_policy") is not None:
        if policy is None or _segment_policy(binding["segment_policy"]) != policy:
            raise MigrationError("política de segmentos divergente")
    elif policy is not None:
        binding["segment_policy"] = policy.model_dump(mode="json")


def _bind_sensors(inventory, extensions, camera_id, source_id, signals):
    binding = _exactly_one(
        [
            item
            for item in inventory.camera_event_bindings
            if item.camera_id == camera_id
            and item.source_id == source_id
            and set(signals).issubset({sensor.kind for sensor in item.sensors})
        ],
        "vínculo de sensores",
    )
    if extensions is not None:
        settings = extensions.get(HOME_ASSISTANT)
        if settings is None:
            raise MigrationError("configure o servidor de sensores antes de migrar")
        if settings.get("servers"):
            _exactly_one(
                [row for row in settings["servers"] if row["id"] == binding.server_id],
                "servidor de sensores",
            )
        bindings = settings.setdefault("camera_event_bindings", [])
        current = [
            CameraEventBinding.model_validate(row) for row in bindings if row["id"] == binding.id
        ]
        if current and current != [binding]:
            raise MigrationError("identificador de vínculo já utilizado")
        if not current:
            bindings.append(binding.model_dump(mode="json"))
    return binding.id


def _check_video_source(extensions, camera_id, source_id):
    cameras = extensions.get(CAMERAS_EXTENSION_ID, {}).get("devices", [])
    camera = _exactly_one([row for row in cameras if row["id"] == camera_id], "cadastro da câmera")
    source = _exactly_one(
        [row for row in camera.get("sources", []) if row["id"] == source_id], "cadastro da fonte"
    )
    if (
        not camera.get("enabled", True)
        or not source.get("enabled", True)
        or source.get("kind", "video") != "video"
    ):
        raise MigrationError("câmera ou fonte de vídeo indisponível")


def _gate(node, graph, inventory, extensions):
    legacy = operator(node)
    config = node.get("config", {})
    allowed = {"camera_id", "source_id"} if legacy == "frigate.motion_gate" else {"camera_id"}
    if config.keys() - allowed:
        raise MigrationError("parâmetro de controle desconhecido")
    targets = [edge.target for edge in graph.edges if edge.source.node == node["id"]]
    sources = {item.id: item for item in graph.nodes if item.operator_id == "camera.source"}
    if not targets or any(item.port != "gate" or item.node not in sources for item in targets):
        raise MigrationError("conecte o controle diretamente à entrada gate de camera.source")
    defaults = camera_default_source_ids_by_id(extensions or {})
    pairs = set()
    for target in targets:
        source = sources[target.node].config
        camera_id = source.get("camera_id")
        source_id = source.get("source_id") or defaults.get(camera_id)
        if not camera_id or not source_id or source.get("rtsp_url"):
            raise MigrationError("declare a câmera e a fonte de vídeo sem endereço alternativo")
        if config.get("camera_id") != camera_id or config.get("source_id", source_id) != source_id:
            raise MigrationError("câmera ou fonte divergente do controle")
        pairs.add((camera_id, source_id))
    camera_id, source_id = _exactly_one(list(pairs), "destino do controle")
    if extensions is not None:
        _check_video_source(extensions, camera_id, source_id)
    for target in targets:
        sources[target.node].config["source_id"] = source_id
    common = {"camera_id": camera_id, "source_id": source_id, "match": "any"}
    if legacy == "frigate.motion_gate":
        _bind_motion(inventory, extensions, camera_id, source_id)
        return {
            **common,
            "provider_id": FRIGATE,
            "binding_id": "",
            "signals": ["motion"],
            "hold_seconds": 0,
            "poll_interval_ms": 250,
            "fail_open": inventory.motion_profile == "original",
        }
    signals, hold = SENSOR_GATES[legacy]
    return {
        **common,
        "provider_id": HOME_ASSISTANT,
        "binding_id": _bind_sensors(inventory, extensions, camera_id, source_id, signals),
        "signals": signals,
        "hold_seconds": hold,
        "poll_interval_ms": 1000,
        "fail_open": False,
    }


def _check_references(value, where, has_sensor):
    if isinstance(value, str) and (
        OLD_REFERENCE.search(value) or (has_sensor and SYNTHETIC_SIGNAL.search(value))
    ):
        raise MigrationError(f"{where}: expressão depende de campos de um operador antigo")
    if isinstance(value, (dict, list)):
        for index, item in enumerate(value.values() if isinstance(value, dict) else value):
            _check_references(item, f"{where}[{index}]", has_sensor)


def _convert_pipeline(pipeline, inventory, extensions, registry):
    graph = pipeline["graph"]
    parsed = PipelineGraphV2Spec.model_validate({"uid": "graph", **graph})
    originals = {node["id"]: deepcopy(node) for node in graph["nodes"]}
    if len(originals) != len(parsed.nodes):
        raise MigrationError("identificador de nó duplicado")
    has_sensor = any(node.operator_id in SENSOR_GATES for node in parsed.nodes)
    count = 0
    for index, node in enumerate(graph["nodes"]):
        legacy = operator(node)
        _check_references(node.get("config", {}), f"nodes[{index}].config", has_sensor)
        if not legacy.startswith("frigate."):
            continue
        if parsed.meta.get("automatic"):
            raise MigrationError("regenere o fluxo gerenciado pela intenção automática")
        try:
            config = node.get("config", {})
            if legacy == "frigate.filter_size":
                replacement = "vision.filter_size"
                registry.normalize_config(replacement, config)
            elif legacy == "frigate.recording_reference":
                if config:
                    raise MigrationError("referência de gravação contém parâmetros desconhecidos")
                replacement = "camera.recording_reference"
                config = {"provider_id": FRIGATE, "binding_id": ""}
            elif legacy == "frigate.motion_gate" or legacy in SENSOR_GATES:
                if pipeline.get("processing_server_id", "local") not in ("", "local", None):
                    raise MigrationError("controle de eventos exige execução local")
                replacement = "camera.event_gate"
                config = _gate(node, parsed, inventory, extensions)
            else:
                raise MigrationError("operador antigo desconhecido")
            node.pop("operator_id", None)
            node["operator"] = replacement
            node["config"] = config
            count += 1
        except MigrationError as error:
            raise MigrationError(f"nodes[{index}]: {error}") from None
        except (KeyError, TypeError, ValueError):
            raise MigrationError(f"nodes[{index}]: configuração ou vínculo inválido") from None
    if count:
        for node, normalized in zip(graph["nodes"], parsed.nodes, strict=True):
            if normalized.operator_id == "camera.source" and normalized.config != node.get(
                "config", {}
            ):
                node["config"] = normalized.config
    source = pipeline.get("python_source", "")
    if source and (count or "frigate" in source):
        pipeline["python_source"] = rewrite_python(pipeline, originals, registry)
    elif count and pipeline.get("editor_mode") == "python":
        raise MigrationError("fluxo Python sem código-fonte")
    return count


def migrate(document, inventory=None, *, registry=None):
    """Return a validated candidate without modifying either input."""
    try:
        inventory = Inventory.model_validate(inventory if inventory is not None else {})
    except ValidationError:
        raise MigrationError("inventário inválido") from None
    registry = registry or build_registry()
    candidate = deepcopy(document)
    extensions = None
    if isinstance(candidate, list):
        items = candidate
    elif isinstance(candidate, dict) and "pipelines" in candidate:
        items = candidate["pipelines"]
        if "settings" in candidate:
            extensions = candidate["settings"].get("extensions", {})
    else:
        items = [candidate]
    if not isinstance(items, list):
        raise MigrationError("esperada uma lista de fluxos")
    pipelines = []
    count = 0
    for index, item in enumerate(items):
        try:
            pipeline = item if "graph" in item else {"graph": item}
            count += _convert_pipeline(pipeline, inventory, extensions, registry)
            pipelines.append(Pipeline.model_validate({"name": f"pipeline_{index}", **pipeline}))
        except MigrationError as error:
            raise MigrationError(f"pipelines[{index}]: {error}") from None
        except (KeyError, TypeError, ValueError, AttributeError):
            raise MigrationError(f"pipelines[{index}]: fluxo inválido") from None
    if len({pipeline.name for pipeline in pipelines}) != len(pipelines):
        raise MigrationError("nomes de fluxo duplicados")
    compiler = PipelineGraphCompiler(registry)
    for index, pipeline in enumerate(pipelines):
        try:
            compiler.compile_many([pipeline], catalog=pipelines)
        except ValueError:
            raise MigrationError(
                f"pipelines[{index}]: falha na compilação com o catálogo instalado"
            ) from None
    try:
        compiler.compile_many(
            [pipeline for pipeline in pipelines if pipeline.enabled], catalog=pipelines
        )
    except ValueError:
        raise MigrationError("falha ao compilar o conjunto de fluxos habilitados") from None
    return candidate, count


def _read_private(path: Path):
    def exclusive_keys(pairs):
        result = dict(pairs)
        if len(result) != len(pairs):
            raise MigrationError("chave JSON duplicada")
        return result

    def invalid_number(value):
        raise MigrationError("número inválido no JSON")

    return json.loads(
        path.read_text(encoding="utf-8"),
        object_pairs_hook=exclusive_keys,
        parse_constant=invalid_number,
    )


def _write_private(path: Path, candidate) -> None:
    # Link only after a complete write. A pre-existing destination always wins.
    with tempfile.NamedTemporaryFile(mode="w", encoding="utf-8", dir=path.parent) as output:
        json.dump(candidate, output, ensure_ascii=False, allow_nan=False, indent=2)
        output.write("\n")
        output.flush()
        os.fsync(output.fileno())
        os.link(output.name, path)


def main(argv=None) -> int:
    parser = argparse.ArgumentParser(
        description="Migrar uma cópia de fluxos sem iniciar o servidor."
    )
    parser.add_argument("input", type=Path)
    parser.add_argument("--inventory", type=Path)
    parser.add_argument("--output", type=Path, help="arquivo novo (sem esta opção, apenas valida)")
    args = parser.parse_args(argv)
    try:
        source = _read_private(args.input)
        inventory = _read_private(args.inventory) if args.inventory else {}
        candidate, count = migrate(source, inventory)
        if args.output:
            _write_private(args.output, candidate)
    except MigrationError as error:
        print(f"Migração bloqueada. {error}", file=sys.stderr)
        return 1
    except FileExistsError:
        print("O arquivo de destino já existe.", file=sys.stderr)
        return 1
    except (ValueError, TypeError, AttributeError, OSError):
        print("Não foi possível ler ou gravar o JSON privado.", file=sys.stderr)
        return 1
    action = "Conversão concluída." if args.output else "Simulação concluída."
    print(f"{action} {count} alterações de operador.")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
