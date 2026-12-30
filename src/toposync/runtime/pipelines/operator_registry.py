from __future__ import annotations

import hashlib
import json
import math
import re
from copy import deepcopy
from dataclasses import dataclass, replace
from typing import Any, Callable, Literal, get_args, get_origin

from pydantic import BaseModel, ConfigDict, Field, ValidationError, create_model, field_validator, model_validator

from ..registrations import RegistrationTable


OPERATOR_ID_RE = re.compile(r"^[a-z][a-z0-9_.-]{1,127}$")
PORT_NAME_RE = re.compile(r"^[a-z][a-z0-9_]{0,63}$")
CAPABILITY_NAME_RE = re.compile(r"^[a-z][a-z0-9_.-]{0,63}$")
CONTRACT_ITEM_RE = re.compile(r"^[a-z][a-z0-9_]{0,127}$")
EXPRESSION_HINT_PATH_RE = re.compile(r"^(payload|metadata)(?:\.[a-z][a-z0-9_]{0,127}|\[[0-9]+\])*$")
EXECUTION_MODE = Literal["in_event_loop", "thread_pool", "process_pool", "external"]
OPERATOR_DIAGNOSTIC_SEVERITY = Literal["error", "warning", "info"]
PIPELINE_OPERATOR_UI_LEVEL = Literal["basic", "advanced"]
OPERATOR_STATE_KIND = Literal[
    "stateless",
    "stateful_per_stream",
    "stateful_per_subject",
    "stateful_per_camera",
    "stateful_global",
    "external_side_effect",
    "runtime_resource",
]
OPERATOR_ORDERING = Literal["strict", "per_key", "none"]
OPERATOR_RESOURCE_KIND = Literal[
    "none",
    "camera",
    "vision_model",
    "stream_writer",
    "network_service",
    "storage",
    "home_assistant",
]
OPERATOR_PRESSURE_BEHAVIOR = Literal[
    "ignore",
    "skip_before_compute",
    "pause_source",
    "reduce_source_rate",
    "block",
    "fail_fast",
]


class OperatorRegistrationError(ValueError):
    pass


class OperatorConfigValidationError(ValueError):
    pass


class OperatorDiagnostic(BaseModel):
    severity: OPERATOR_DIAGNOSTIC_SEVERITY = "warning"
    code: str
    message: str
    suggestion: str = ""
    details: dict[str, Any] = Field(default_factory=dict)

    @field_validator("code", "message", "suggestion")
    @classmethod
    def _normalize_text(cls, value: str) -> str:
        return str(value or "").strip()


class OperatorUiMetadata(BaseModel):
    pipeline_group: str | None = None
    pipeline_level: PIPELINE_OPERATOR_UI_LEVEL | None = None
    pipeline_order: float | None = None
    aliases: list[str] = Field(default_factory=list)

    @field_validator("pipeline_group", mode="before")
    @classmethod
    def _normalize_pipeline_group(cls, value: Any) -> str | None:
        group = str(value or "").strip().lower()
        return group or None

    @field_validator("pipeline_level", mode="before")
    @classmethod
    def _normalize_pipeline_level(cls, value: Any) -> str | None:
        level = str(value or "").strip().lower()
        return level if level in {"basic", "advanced"} else None

    @field_validator("pipeline_order", mode="before")
    @classmethod
    def _normalize_pipeline_order(cls, value: Any) -> float | None:
        if value is None:
            return None
        try:
            order = float(value)
        except (TypeError, ValueError):
            return None
        return order if math.isfinite(order) else None

    @field_validator("aliases", mode="before")
    @classmethod
    def _normalize_aliases(cls, value: Any) -> list[str]:
        if value is None:
            return []
        if not isinstance(value, list):
            value = [value]
        out: list[str] = []
        seen: set[str] = set()
        for item in value:
            alias = str(item or "").strip()
            if not alias:
                continue
            key = alias.casefold()
            if key in seen:
                continue
            out.append(alias)
            seen.add(key)
        return out


class OperatorPort(BaseModel):
    name: str
    required: bool = False
    description: str = ""
    preserves_input_contract: bool = True
    payload_keys_allowlist_field: str = ""
    artifact_names_allowlist_field: str = ""

    @field_validator("name")
    @classmethod
    def _validate_name(cls, value: str) -> str:
        name = str(value or "").strip()
        if not PORT_NAME_RE.match(name):
            raise ValueError("Port name must match ^[a-z][a-z0-9_]{0,63}$")
        return name

    @field_validator("payload_keys_allowlist_field", "artifact_names_allowlist_field")
    @classmethod
    def _validate_allowlist_field(cls, value: str) -> str:
        field_name = str(value or "").strip()
        if field_name and not PORT_NAME_RE.match(field_name):
            raise ValueError("Allowlist field name must match ^[a-z][a-z0-9_]{0,63}$")
        return field_name


class ExpressionHint(BaseModel):
    kind: Literal["payload_path", "metadata_path", "artifact_name"]
    path: str | None = None
    value: str | None = None
    type: str = ""
    description: str = ""
    examples: list[str] = Field(default_factory=list)
    enum_values: list[str] = Field(default_factory=list)

    @field_validator("path", "value")
    @classmethod
    def _normalize_optional_text(cls, value: str | None) -> str | None:
        text = str(value or "").strip()
        return text or None

    @field_validator("type", "description")
    @classmethod
    def _normalize_text(cls, value: str) -> str:
        return str(value or "").strip()

    @field_validator("examples", "enum_values")
    @classmethod
    def _normalize_text_list(cls, values: list[str]) -> list[str]:
        out: list[str] = []
        seen: set[str] = set()
        for item in values:
            text = str(item or "").strip()
            if not text or text in seen:
                continue
            out.append(text)
            seen.add(text)
        return out

    @model_validator(mode="after")
    def _validate_shape(self) -> ExpressionHint:
        if self.kind in {"payload_path", "metadata_path"}:
            if not self.path:
                raise ValueError(f"{self.kind} requires a non-empty path")
            if not EXPRESSION_HINT_PATH_RE.match(self.path):
                raise ValueError(
                    "Expression hint path must start with payload or metadata and use dotted identifiers / numeric indexes"
                )
            expected_root = "payload" if self.kind == "payload_path" else "metadata"
            if not self.path.startswith(expected_root):
                raise ValueError(f"{self.kind} path must start with '{expected_root}'")
            if self.value is not None:
                raise ValueError(f"{self.kind} does not accept a value field")
            return self

        if not self.value:
            raise ValueError("artifact_name requires a non-empty value")
        if self.path is not None:
            raise ValueError("artifact_name does not accept a path field")
        return self


def payload_path_hint(
    path: str,
    *,
    value_type: str = "",
    description: str = "",
    examples: list[str] | None = None,
    enum_values: list[str] | None = None,
) -> ExpressionHint:
    return ExpressionHint(
        kind="payload_path",
        path=path,
        type=value_type,
        description=description,
        examples=list(examples or []),
        enum_values=list(enum_values or []),
    )


def metadata_path_hint(
    path: str,
    *,
    value_type: str = "",
    description: str = "",
    examples: list[str] | None = None,
    enum_values: list[str] | None = None,
) -> ExpressionHint:
    return ExpressionHint(
        kind="metadata_path",
        path=path,
        type=value_type,
        description=description,
        examples=list(examples or []),
        enum_values=list(enum_values or []),
    )


def artifact_name_hint(
    value: str,
    *,
    description: str = "",
    examples: list[str] | None = None,
    enum_values: list[str] | None = None,
) -> ExpressionHint:
    return ExpressionHint(
        kind="artifact_name",
        value=value,
        description=description,
        examples=list(examples or []),
        enum_values=list(enum_values or []),
    )


class OperatorTelemetryMetric(BaseModel):
    model_config = ConfigDict(extra="forbid")
    id: str = Field(pattern=r"^[a-z][a-z0-9_.-]{1,127}$")
    label: str = Field(min_length=1, max_length=160)
    labels: dict[str, str] = Field(default_factory=dict)
    unit: str = Field(default="", max_length=32)
    minimum: float = Field(default=0.0, allow_inf_nan=False)
    maximum: float = Field(default=1.0, allow_inf_nan=False)

    @model_validator(mode="after")
    def _validate_range(self) -> "OperatorTelemetryMetric":
        if self.maximum <= self.minimum:
            raise ValueError("Metric maximum must exceed minimum")
        return self


class OperatorDefinition(BaseModel):
    id: str
    description: str = ""
    inputs: list[OperatorPort] = Field(default_factory=list)
    outputs: list[OperatorPort] = Field(default_factory=lambda: [OperatorPort(name="out")])
    capabilities: list[str] = Field(default_factory=list)
    defaults: dict[str, Any] = Field(default_factory=dict)
    config_schema: dict[str, Any] = Field(default_factory=dict)
    share_strategy: Literal["by_signature", "never"] = "by_signature"
    execution_mode: EXECUTION_MODE = "in_event_loop"
    max_concurrency: int | None = Field(default=None, ge=1, le=1024)
    state_kind: OPERATOR_STATE_KIND = "stateless"
    ordering: OPERATOR_ORDERING = "strict"
    resource_kind: OPERATOR_RESOURCE_KIND = "none"
    pressure_behavior: OPERATOR_PRESSURE_BEHAVIOR = "ignore"
    default_key_path: str | None = None
    default_input_policy: dict[str, Any] = Field(default_factory=dict)
    default_output_policy: dict[str, Any] = Field(default_factory=dict)
    idempotency_key_hint: str | None = None
    preserves_lifecycle: bool = True
    can_drop_updates: bool = True
    requires_payload_keys: list[str] = Field(default_factory=list)
    requires_artifacts: list[str] = Field(default_factory=list)
    requires_source_fields: list[str] = Field(default_factory=list)
    requires_media_fields: list[str] = Field(default_factory=list)
    produces_payload_keys: list[str] = Field(default_factory=list)
    produces_artifacts: list[str] = Field(default_factory=list)
    produces_source_fields: list[str] = Field(default_factory=list)
    produces_media_fields: list[str] = Field(default_factory=list)
    input_modalities: list[str] = Field(default_factory=list)
    output_modalities: list[str] = Field(default_factory=list)
    expression_hints: list[ExpressionHint] = Field(default_factory=list)
    telemetry_metrics: list[OperatorTelemetryMetric] = Field(default_factory=list)
    ui: OperatorUiMetadata | None = None

    @field_validator("id")
    @classmethod
    def _validate_operator_id(cls, value: str) -> str:
        operator_id = str(value or "").strip()
        if not OPERATOR_ID_RE.match(operator_id):
            raise ValueError("Operator id must match ^[a-z][a-z0-9_.-]{1,127}$")
        return operator_id

    @property
    def has_external_effect(self) -> bool:
        return self.state_kind == "external_side_effect" or "side_effect" in self.capabilities

    @property
    def requires_state_scope(self) -> bool:
        return self.state_kind.startswith("stateful")

    def can_share(self, scope: dict[str, str]) -> bool:
        if self.has_external_effect:
            return False
        if self.requires_state_scope:
            # A scoped result opts in to one common state even for otherwise isolated nodes.
            return all(scope.get(key, "").strip() for key in ("resource_owner", "resource_partition"))
        return self.share_strategy == "by_signature"

    def _resolve_sharing(self, *, explicit_strategy: bool, conditional: bool) -> None:
        # Validate the normalized declarations before deriving any public capabilities.
        if self.has_external_effect or conditional:
            if "pure" in self.capabilities or (explicit_strategy and self.share_strategy == "by_signature"):
                raise OperatorRegistrationError(
                    f"Operator {self.id} declares a side effect and cannot use pure or by_signature"
                )
            self.share_strategy = "never"
            if self.has_external_effect and "side_effect" not in self.capabilities:
                self.capabilities.append("side_effect")
        elif self.share_strategy == "by_signature" and self.state_kind == "stateless" and "pure" not in self.capabilities:
            self.capabilities.append("pure")

    @field_validator("capabilities")
    @classmethod
    def _validate_capabilities(cls, values: list[str]) -> list[str]:
        out: list[str] = []
        seen: set[str] = set()
        for item in values:
            name = str(item or "").strip().lower()
            if not name:
                continue
            if not CAPABILITY_NAME_RE.match(name):
                raise ValueError(f"Invalid capability name: {name}")
            if name in seen:
                continue
            out.append(name)
            seen.add(name)
        return out

    @field_validator("default_key_path", "idempotency_key_hint")
    @classmethod
    def _normalize_optional_text(cls, value: str | None) -> str | None:
        text = str(value or "").strip()
        return text or None

    @field_validator("inputs", "outputs")
    @classmethod
    def _validate_unique_ports(cls, ports: list[OperatorPort]) -> list[OperatorPort]:
        names: set[str] = set()
        for port in ports:
            if port.name in names:
                raise ValueError(f"Duplicate port name: {port.name}")
            names.add(port.name)
        return ports

    @field_validator("expression_hints")
    @classmethod
    def _dedupe_expression_hints(cls, values: list[ExpressionHint]) -> list[ExpressionHint]:
        out: list[ExpressionHint] = []
        seen: set[tuple[str, str, str]] = set()
        for item in values:
            key = (item.kind, str(item.path or ""), str(item.value or ""))
            if key in seen:
                continue
            out.append(item)
            seen.add(key)
        return out

    @field_validator("telemetry_metrics")
    @classmethod
    def _validate_metric_ids(cls, values: list[OperatorTelemetryMetric]) -> list[OperatorTelemetryMetric]:
        if len({item.id for item in values}) != len(values):
            raise ValueError("Duplicate telemetry metric id")
        return values

    @field_validator(
        "requires_payload_keys",
        "requires_artifacts",
        "requires_source_fields",
        "requires_media_fields",
        "produces_payload_keys",
        "produces_artifacts",
        "produces_source_fields",
        "produces_media_fields",
        "input_modalities",
        "output_modalities",
    )
    @classmethod
    def _validate_contract_items(cls, values: list[str]) -> list[str]:
        out: list[str] = []
        seen: set[str] = set()
        for item in values:
            name = str(item or "").strip()
            if not name:
                continue
            if not CONTRACT_ITEM_RE.match(name):
                raise ValueError(f"Invalid contract item: {name}")
            if name in seen:
                continue
            out.append(name)
            seen.add(name)
        return out


class _LooseConfigModel(BaseModel):
    model_config = ConfigDict(extra="allow")


# Return a blocking reason or None. The compiler owns traversal and cancellation.
TopologyValidator = Callable[[dict[str, Any], Callable[[str], bool]], str | None]
# Config fields selecting outputs of the same computation, used only for diagnostics.
OutputSelection = Callable[[dict[str, Any]], dict[str, Any]]


@dataclass(frozen=True, slots=True)
class RegisteredOperator:
    definition: OperatorDefinition
    config_model: type[BaseModel]
    config_signature: str
    owner: str | None
    runtime_factory: Callable[[dict[str, Any], Any], Any] | None = None
    diagnostics_factory: Callable[[dict[str, Any], dict[str, Any]], list[OperatorDiagnostic | dict[str, Any]]] | None = None
    split_stream_when: Callable[[dict[str, Any]], bool] | None = None
    side_effect_when: Callable[[dict[str, Any]], bool] | None = None
    validate_topology: TopologyValidator | None = None
    effective_output: OutputSelection | None = None
    # Names still available on this output, but not necessarily on every update.
    intermittent_artifacts: Callable[[dict[str, Any]], set[str]] | None = None
    merge_defaults: bool = True
    # Return a recursive configuration patch; affected pipeline copies start disabled.
    duplicate_config: Callable[[dict[str, Any]], dict[str, Any]] | None = None

    def definition_for(self, normalized_config: dict[str, Any]) -> OperatorDefinition:
        """Resolve conditional effects without mutating the published definition."""
        if self.side_effect_when is None or self.definition.has_external_effect:
            return self.definition
        try:
            active = self.side_effect_when(deepcopy(normalized_config))
        except Exception as exc:
            raise OperatorConfigValidationError(
                f"Cannot determine side effects for {self.definition.id}"
            ) from exc
        if not isinstance(active, bool):
            raise OperatorConfigValidationError(f"Expected a boolean from side_effect_when for {self.definition.id}")
        if not active:
            return self.definition
        return self.definition.model_copy(update={"capabilities": [*self.definition.capabilities, "side_effect"]})

    def splits_stream(self, config: dict[str, Any]) -> bool:
        """Resolve configured fan-out without changing static access/placement capabilities.

        Extensions may narrow their split_stream declaration with split_stream_when.
        Callers supply normalized node configuration; omitted values use defaults.
        """
        if "split_stream" not in self.definition.capabilities:
            return False
        if self.split_stream_when is None:
            return True
        return self.split_stream_when({**self.definition.defaults, **config})


def _check_metrics(existing: dict[str, RegisteredOperator], proposed: dict[str, RegisteredOperator]) -> None:
    for operator in proposed.values():
        for metric in operator.definition.telemetry_metrics:
            for installed in existing.values():
                for previous in installed.definition.telemetry_metrics:
                    if previous.id == metric.id and (
                        previous.minimum, previous.maximum, previous.unit
                    ) != (metric.minimum, metric.maximum, metric.unit):
                        raise OperatorRegistrationError(f"Conflicting telemetry metric definition: {metric.id}")


class OperatorRegistry:
    def __init__(self) -> None:
        self._operators = RegistrationTable[RegisteredOperator](_check_metrics)

    @property
    def revision(self) -> int:
        return self._operators.revision

    @property
    def _items(self) -> dict[str, RegisteredOperator]:
        return self._operators.visible

    def register_operator(
        self,
        *,
        operator_id: str,
        config_model: type[BaseModel] | None = None,
        inputs: list[OperatorPort | dict[str, Any]] | None = None,
        outputs: list[OperatorPort | dict[str, Any]] | None = None,
        capabilities: list[str] | None = None,
        defaults: dict[str, Any] | None = None,
        description: str = "",
        share_strategy: Literal["by_signature", "never"] | None = None,
        execution_mode: EXECUTION_MODE = "in_event_loop",
        max_concurrency: int | None = None,
        state_kind: OPERATOR_STATE_KIND = "stateless",
        ordering: OPERATOR_ORDERING = "strict",
        resource_kind: OPERATOR_RESOURCE_KIND = "none",
        pressure_behavior: OPERATOR_PRESSURE_BEHAVIOR = "ignore",
        default_key_path: str | None = None,
        default_input_policy: dict[str, Any] | None = None,
        default_output_policy: dict[str, Any] | None = None,
        idempotency_key_hint: str | None = None,
        preserves_lifecycle: bool = True,
        can_drop_updates: bool = True,
        requires_payload_keys: list[str] | None = None,
        requires_artifacts: list[str] | None = None,
        requires_source_fields: list[str] | None = None,
        requires_media_fields: list[str] | None = None,
        produces_payload_keys: list[str] | None = None,
        produces_artifacts: list[str] | None = None,
        produces_source_fields: list[str] | None = None,
        produces_media_fields: list[str] | None = None,
        input_modalities: list[str] | None = None,
        output_modalities: list[str] | None = None,
        expression_hints: list[ExpressionHint | dict[str, Any]] | None = None,
        telemetry_metrics: list[OperatorTelemetryMetric | dict[str, Any]] | None = None,
        ui: OperatorUiMetadata | dict[str, Any] | None = None,
        owner: str | None = None,
        runtime_factory: Callable[[dict[str, Any], Any], Any] | None = None,
        diagnostics_factory: Callable[[dict[str, Any], dict[str, Any]], list[OperatorDiagnostic | dict[str, Any]]] | None = None,
        split_stream_when: Callable[[dict[str, Any]], bool] | None = None,
        side_effect_when: Callable[[dict[str, Any]], bool] | None = None,
        validate_topology: TopologyValidator | None = None,
        effective_output: OutputSelection | None = None,
        intermittent_artifacts: Callable[[dict[str, Any]], set[str]] | None = None,
        merge_defaults: bool = True,
        duplicate_config: Callable[[dict[str, Any]], dict[str, Any]] | None = None,
    ) -> OperatorDefinition:
        normalized_operator_id = str(operator_id or "").strip()
        if normalized_operator_id in self._items:
            raise OperatorRegistrationError(f"Operator id already registered: {normalized_operator_id}")

        cfg_model = _ensure_config_model(config_model)
        parsed_inputs = [i if isinstance(i, OperatorPort) else OperatorPort.model_validate(i) for i in (inputs or [])]
        parsed_outputs = [o if isinstance(o, OperatorPort) else OperatorPort.model_validate(o) for o in outputs] if outputs is not None else []
        parsed_expression_hints = [
            item if isinstance(item, ExpressionHint) else ExpressionHint.model_validate(item)
            for item in (expression_hints or [])
        ]
        parsed_ui = (
            ui
            if isinstance(ui, OperatorUiMetadata)
            else OperatorUiMetadata.model_validate(ui)
            if ui
            else None
        )
        if outputs is None and not parsed_outputs:
            parsed_outputs = [OperatorPort(name="out")]

        for input_port in parsed_inputs:
            if (
                not input_port.preserves_input_contract
                or input_port.payload_keys_allowlist_field
                or input_port.artifact_names_allowlist_field
            ):
                raise OperatorRegistrationError(
                    f"Input port {input_port.name!r} cannot declare output contract behavior"
                )

        for output_port in parsed_outputs:
            allowlist_fields = (
                output_port.payload_keys_allowlist_field,
                output_port.artifact_names_allowlist_field,
            )
            if not output_port.preserves_input_contract and any(allowlist_fields):
                raise OperatorRegistrationError(
                    f"Output port {output_port.name!r} cannot combine allowlist fields "
                    "with preserves_input_contract=False"
                )
            for field_name in allowlist_fields:
                if not field_name:
                    continue
                config_field = cfg_model.model_fields.get(field_name)
                if config_field is None:
                    raise OperatorRegistrationError(
                        f"Output port {output_port.name!r} references unknown config field "
                        f"{field_name!r}"
                    )
                if get_origin(config_field.annotation) is not list or get_args(
                    config_field.annotation
                ) != (str,):
                    raise OperatorRegistrationError(
                        f"Output port {output_port.name!r} allowlist field {field_name!r} "
                        "must be a list of strings"
                    )

        default_values = dict(defaults or {})
        normalized_defaults = _validate_with_model(cfg_model, default_values)
        config_schema = cfg_model.model_json_schema()
        config_signature = _hash_payload(config_schema)

        definition = OperatorDefinition(
            id=normalized_operator_id,
            description=str(description or "").strip(),
            inputs=parsed_inputs,
            outputs=parsed_outputs,
            capabilities=list(capabilities or []),
            defaults=normalized_defaults,
            config_schema=config_schema,
            share_strategy="by_signature" if share_strategy is None else share_strategy,
            execution_mode=execution_mode,
            max_concurrency=max_concurrency,
            state_kind=state_kind,
            ordering=ordering,
            resource_kind=resource_kind,
            pressure_behavior=pressure_behavior,
            default_key_path=default_key_path,
            default_input_policy=dict(default_input_policy or {}),
            default_output_policy=dict(default_output_policy or {}),
            idempotency_key_hint=idempotency_key_hint,
            preserves_lifecycle=bool(preserves_lifecycle),
            can_drop_updates=bool(can_drop_updates),
            requires_payload_keys=list(requires_payload_keys or []),
            requires_artifacts=list(requires_artifacts or []),
            requires_source_fields=list(requires_source_fields or []),
            requires_media_fields=list(requires_media_fields or []),
            produces_payload_keys=list(produces_payload_keys or []),
            produces_artifacts=list(produces_artifacts or []),
            produces_source_fields=list(produces_source_fields or []),
            produces_media_fields=list(produces_media_fields or []),
            input_modalities=list(input_modalities or []),
            output_modalities=list(output_modalities or []),
            expression_hints=parsed_expression_hints,
            telemetry_metrics=list(telemetry_metrics or []),
            ui=parsed_ui,
        )

        definition._resolve_sharing(
            explicit_strategy=share_strategy is not None, conditional=side_effect_when is not None
        )

        registered = RegisteredOperator(
            definition=definition,
            config_model=cfg_model,
            config_signature=config_signature,
            owner=str(owner or "").strip() or None,
            runtime_factory=runtime_factory,
            diagnostics_factory=diagnostics_factory,
            split_stream_when=split_stream_when,
            side_effect_when=side_effect_when,
            validate_topology=validate_topology,
            effective_output=effective_output,
            intermittent_artifacts=intermittent_artifacts,
            merge_defaults=merge_defaults,
            duplicate_config=duplicate_config,
        )
        _check_metrics(self._items, {definition.id: registered})
        self._operators.register(definition.id, registered)
        return definition

    def get(self, operator_id: str) -> RegisteredOperator | None:
        return self._items.get(operator_id)

    def copy_with_runtime_factory(
        self, operator_id: str, runtime_factory: Callable[[dict[str, Any], Any], Any],
    ) -> OperatorRegistry:
        snapshot = dict(self._items)
        snapshot[operator_id] = replace(snapshot[operator_id], runtime_factory=runtime_factory)
        registry = OperatorRegistry()
        registry._operators.committed.update(snapshot)
        registry._operators.revision = self.revision
        return registry

    def remote_config_signatures(self) -> dict[str, str]:
        return {
            identifier: operator.config_signature
            for identifier, operator in self._items.items()
            if "versioned_remote_config" in operator.definition.capabilities
        }

    def list_operators(self) -> list[OperatorDefinition]:
        return [item.definition for _, item in sorted(self._items.items(), key=lambda pair: pair[0])]

    def normalize_config(self, operator_id: str, raw_config: dict[str, Any] | None) -> dict[str, Any]:
        registered = self._items.get(operator_id)
        if registered is None:
            raise OperatorConfigValidationError(f"Unknown operator: {operator_id}")
        # A profile-dependent schema must resolve its defaults after reading the chosen profile.
        merged = dict(registered.definition.defaults) if registered.merge_defaults else {}
        merged.update(dict(raw_config or {}))
        return _validate_with_model(registered.config_model, merged)

    def collect_diagnostics(
        self,
        operator_id: str,
        config: dict[str, Any] | None,
        context: dict[str, Any] | None = None,
    ) -> list[OperatorDiagnostic]:
        registered = self._items.get(operator_id)
        if registered is None:
            return []
        if (
            context and context.get("processing_server_id", "local") != "local"
            and "versioned_remote_config" in registered.definition.capabilities
        ):
            remote = context.get("processing_server_status") or {}
            contracts = remote.get("operator_config_signatures") or {}
            if not isinstance(contracts, dict) or contracts.get(operator_id) != registered.config_signature:
                return [OperatorDiagnostic(
                    severity="error",
                    code="processing_operator_incompatible",
                    message=f"The processing server does not advertise a compatible {operator_id} operator.",
                    suggestion="Update the processing server and its extensions, or select local processing.",
                )]
        if registered.diagnostics_factory is None:
            return []
        try:
            raw_items = registered.diagnostics_factory(dict(config or {}), context if context is not None else {})
        except Exception as exc:  # noqa: BLE001
            return [
                OperatorDiagnostic(
                    severity="warning",
                    code="operator_diagnostics_failed",
                    message=f"Could not check operator diagnostics: {exc}",
                    details={"error": str(exc)},
                )
            ]

        diagnostics: list[OperatorDiagnostic] = []
        for item in raw_items or []:
            try:
                diagnostic = item if isinstance(item, OperatorDiagnostic) else OperatorDiagnostic.model_validate(item)
            except Exception:
                continue
            if not diagnostic.code or not diagnostic.message:
                continue
            diagnostics.append(diagnostic)
        return diagnostics


def _ensure_config_model(model_type: type[BaseModel] | None) -> type[BaseModel]:
    if model_type is None:
        return _LooseConfigModel
    if isinstance(model_type, type) and issubclass(model_type, BaseModel):
        return model_type
    raise TypeError("config_model must be a pydantic BaseModel class")


def _validate_with_model(model_type: type[BaseModel], payload: dict[str, Any]) -> dict[str, Any]:
    try:
        model = model_type.model_validate(payload)
    except ValidationError as exc:
        raise OperatorConfigValidationError(str(exc)) from exc
    return model.model_dump(mode="json")


def _hash_payload(payload: dict[str, Any]) -> str:
    raw = json.dumps(payload, ensure_ascii=True, sort_keys=True, separators=(",", ":"))
    return hashlib.sha256(raw.encode("utf-8")).hexdigest()


def create_config_model(
    *,
    name: str,
    fields: dict[str, tuple[type[Any], Any]],
    extra: Literal["allow", "ignore", "forbid"] = "forbid",
) -> type[BaseModel]:
    model = create_model(name, **fields)  # type: ignore[arg-type]
    model.model_config = ConfigDict(extra=extra)
    return model
