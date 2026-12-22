from __future__ import annotations

import time
from copy import deepcopy
from dataclasses import dataclass, replace
from datetime import date, datetime, time as dt_time, timedelta
from typing import Any, Literal

from pydantic import BaseModel, ConfigDict, Field, field_validator

from .execution import SourceOperatorRuntime, TransformOperatorRuntime
from .operator_registry import OperatorRegistry
from .runtime import Lifecycle, Packet
from .safe_expression import SafeExpression
from .subject_lifecycle import ClosedSubjectLedger

try:
    from zoneinfo import ZoneInfo
except Exception:  # pragma: no cover - zoneinfo is stdlib, but keep a safe fallback
    ZoneInfo = None  # type: ignore[assignment]


_WEEKDAY_ALIASES: dict[str, int] = {
    "mon": 0,
    "monday": 0,
    "tue": 1,
    "tuesday": 1,
    "wed": 2,
    "wednesday": 2,
    "thu": 3,
    "thursday": 3,
    "fri": 4,
    "friday": 4,
    "sat": 5,
    "saturday": 5,
    "sun": 6,
    "sunday": 6,
}


def _local_tz() -> Any:
    return datetime.now().astimezone().tzinfo


def _resolve_tz(timezone: str) -> Any:
    tz_raw = str(timezone or "").strip()
    if not tz_raw:
        tz = _local_tz()
        if tz is None:
            raise ValueError("Could not resolve local timezone")
        return tz
    if ZoneInfo is None:
        raise ValueError("zoneinfo is not available; remove timezone or install tzdata")
    try:
        return ZoneInfo(tz_raw)
    except Exception as exc:  # noqa: BLE001
        raise ValueError(f"Invalid timezone: {tz_raw}") from exc


def _normalize_weekdays(values: list[str]) -> list[int]:
    out: list[int] = []
    seen: set[int] = set()
    for raw in values:
        token = str(raw or "").strip().lower()
        if not token:
            continue
        idx = _WEEKDAY_ALIASES.get(token)
        if idx is None:
            raise ValueError(f"Invalid weekday: {raw!r}")
        if idx in seen:
            continue
        out.append(idx)
        seen.add(idx)
    return out


def _resolve_packet_category(packet: Packet) -> str:
    subject = packet.payload.get("subject")
    if isinstance(subject, dict):
        value = str(subject.get("category") or "").strip().lower()
        if value:
            return value
    vision = packet.payload.get("vision")
    if isinstance(vision, dict):
        for key in ("tracks", "detections", "segmentations"):
            raw_items = vision.get(key)
            if not isinstance(raw_items, list):
                continue
            for raw_item in raw_items:
                if not isinstance(raw_item, dict):
                    continue
                value = str(raw_item.get("label") or "").strip().lower()
                if value:
                    return value
    return ""


def _record_filtered(context, packet: Packet, reason="reason_uninstrumented") -> None:  # noqa: ANN001
    metrics = getattr(context, "metrics", None)
    if metrics is not None:
        metrics.dropped_packets += 1
    inspect = getattr(context, "inspect", None)
    if callable(inspect):
        inspect("filtered", packet, reason=reason)


def _deep_get(value: Any, path: str) -> tuple[bool, Any]:
    current = value
    for raw_part in path.split("."):
        part = str(raw_part or "").strip()
        if not part:
            return False, None
        if isinstance(current, dict):
            if part not in current:
                return False, None
            current = current[part]
            continue
        if isinstance(current, list) and part.isdigit():
            index = int(part)
            if index >= len(current):
                return False, None
            current = current[index]
            continue
        return False, None
    return True, current


def _resolve_gate_field(packet: Packet, path: str) -> tuple[bool, Any]:
    field_path = str(path or "").strip()
    if not field_path:
        return False, None
    if field_path == "lifecycle":
        return True, packet.lifecycle.value
    if field_path == "stream_id":
        return True, packet.stream_id
    if field_path.startswith("payload."):
        return _deep_get(packet.payload, field_path[len("payload.") :])
    if field_path.startswith("metadata."):
        return _deep_get(packet.metadata, field_path[len("metadata.") :])
    return False, None


def _field_bool(packet: Packet, path: str, *, missing: bool) -> bool:
    found, value = _resolve_gate_field(packet, path)
    if not found or value is None:
        return bool(missing)
    if isinstance(value, bool):
        return value
    if isinstance(value, (int, float)):
        return value != 0
    if isinstance(value, str):
        token = value.strip().lower()
        if token in {"", "0", "false", "no", "off", "closed", "close"}:
            return False
        if token in {"1", "true", "yes", "on", "open"}:
            return True
        return True
    return bool(value)


@dataclass(frozen=True, slots=True)
class ScheduleDecision:
    is_open: bool
    next_change_at: datetime | None


def evaluate_schedule_gate(
    *,
    now: datetime,
    weekdays: set[int],
    start_time: dt_time,
    end_time: dt_time,
) -> ScheduleDecision:
    # Deterministic evaluation: for a fixed "now", the decision is stable.
    if now.tzinfo is None:
        raise ValueError("now must be timezone-aware")
    if not weekdays:
        return ScheduleDecision(is_open=False, next_change_at=None)

    today: date = now.date()
    intervals: list[tuple[datetime, datetime]] = []
    for offset in range(-1, 8):
        candidate = today + timedelta(days=offset)
        if candidate.weekday() not in weekdays:
            continue
        start_dt = datetime.combine(candidate, start_time, tzinfo=now.tzinfo)
        end_dt = datetime.combine(candidate, end_time, tzinfo=now.tzinfo)
        if end_dt <= start_dt:
            end_dt = end_dt + timedelta(days=1)
        intervals.append((start_dt, end_dt))

    active = [(start_dt, end_dt) for (start_dt, end_dt) in intervals if start_dt <= now < end_dt]
    if active:
        next_change = min(end_dt for _start, end_dt in active)
        return ScheduleDecision(is_open=True, next_change_at=next_change)

    future_starts = [start_dt for (start_dt, _end_dt) in intervals if start_dt > now]
    return ScheduleDecision(is_open=False, next_change_at=min(future_starts) if future_starts else None)


class ScheduleGateConfig(BaseModel):
    model_config = ConfigDict(extra="forbid")

    enabled: bool = True
    timezone: str = ""
    weekdays: list[str] = Field(
        default_factory=lambda: ["mon", "tue", "wed", "thu", "fri", "sat", "sun"],
        description="Days of week that can open the gate (mon..sun). Empty list keeps gate closed.",
    )
    start_time: dt_time = Field(default=dt_time(0, 0), description="Local start time (HH:MM[:SS]).")
    end_time: dt_time = Field(default=dt_time(0, 0), description="Local end time (HH:MM[:SS]).")
    stream_id: str = Field(default="", description="Optional override stream id for gate packets.")

    @field_validator("timezone", "stream_id")
    @classmethod
    def _trim(cls, value: str) -> str:
        return str(value or "").strip()

    @field_validator("weekdays")
    @classmethod
    def _validate_weekdays(cls, value: list[str]) -> list[str]:
        normalized = [str(item or "").strip().lower() for item in value]
        _normalize_weekdays(normalized)
        # Preserve user order (but normalize casing/trim + remove empties/dupes)
        out: list[str] = []
        seen: set[str] = set()
        for token in normalized:
            if not token:
                continue
            if token in seen:
                continue
            out.append(token)
            seen.add(token)
        return out


class ScheduleGateRuntime(SourceOperatorRuntime):
    def __init__(self, config: dict[str, Any]) -> None:
        parsed = ScheduleGateConfig.model_validate(config)
        self._config = parsed
        self._tz = _resolve_tz(parsed.timezone)
        self._weekday_set = set(_normalize_weekdays(parsed.weekdays))
        self._last_open: bool | None = None
        self._stream_id_override = parsed.stream_id

    async def produce(self, context) -> Packet | None:  # noqa: ANN001
        while not context.is_cancelled():
            now = datetime.now(self._tz)
            if not self._config.enabled:
                decision = ScheduleDecision(is_open=True, next_change_at=None)
            else:
                decision = evaluate_schedule_gate(
                    now=now,
                    weekdays=self._weekday_set,
                    start_time=self._config.start_time,
                    end_time=self._config.end_time,
                )

            if self._last_open is None or decision.is_open != self._last_open:
                self._last_open = decision.is_open
                stream_id = self._stream_id_override or f"gate:{context.pipeline_name}:{context.node_id}"
                payload = {
                    "gate_open": bool(decision.is_open),
                    "evaluated_at_ts": time.time(),
                    "timezone": str(self._config.timezone or ""),
                    "next_change_at_ts": decision.next_change_at.timestamp() if decision.next_change_at else None,
                }
                lifecycle = Lifecycle.OPEN if decision.is_open else Lifecycle.CLOSE
                return Packet.create(stream_id=stream_id, lifecycle=lifecycle, payload=payload)

            if decision.next_change_at is None:
                await context.sleep(5.0)
                continue

            sleep_s = max(0.0, (decision.next_change_at - now).total_seconds())
            await context.sleep(min(sleep_s, 3600.0))
        return None


class CategoryGateConfig(BaseModel):
    model_config = ConfigDict(extra="forbid")
    mode: Literal["include", "exclude"] = "include"
    categories: list[str] = Field(default_factory=list)

    @field_validator("mode")
    @classmethod
    def _normalize_mode(cls, value: str) -> str:
        mode = str(value or "").strip().lower()
        if mode not in {"include", "exclude"}:
            raise ValueError("mode must be 'include' or 'exclude'")
        return mode

    @field_validator("categories")
    @classmethod
    def _normalize_categories(cls, value: list[str]) -> list[str]:
        out: list[str] = []
        seen: set[str] = set()
        for raw in value:
            category = str(raw or "").strip().lower()
            if not category or category in seen:
                continue
            out.append(category)
            seen.add(category)
        return out


class CategoryGateRuntime(TransformOperatorRuntime):
    def __init__(self, config: dict[str, Any]) -> None:
        parsed = CategoryGateConfig.model_validate(config)
        self._mode = parsed.mode
        self._categories = set(parsed.categories)
        self._last_accepted: dict[tuple[str, str, str], Packet] = {}
        self._closed_subjects = ClosedSubjectLedger()

    def _matches(self, packet: Packet) -> bool:
        if not self._categories:
            return True
        category = _resolve_packet_category(packet)
        if not category:
            return self._mode == "exclude"
        if self._mode == "exclude":
            return category not in self._categories
        return category in self._categories

    async def process_packet(self, packet: Packet, context) -> list[Packet]:  # noqa: ANN001
        subject = packet.payload.get("subject")
        subject = subject if isinstance(subject, dict) else {}
        key = (str(packet.payload.get("source_stream_id") or packet.stream_id),
               str(packet.payload.get("camera_id") or ""), str(subject.get("id") or packet.stream_id))
        if self._closed_subjects.observe(key, subject, retain=False):
            _record_filtered(context, packet)
            return []
        previous = self._last_accepted.get(key)
        allowed = self._matches(packet)
        if packet.lifecycle == Lifecycle.CLOSE or (previous is not None and not allowed):
            self._closed_subjects.close(key, subject)
            self._last_accepted.pop(key, None)
            if previous is not None:
                closed = self._with_lifecycle(previous, Lifecycle.CLOSE)
                # Keep the admitted sample. Only a matching capture can explain why it ended.
                origin = previous.payload.get("capture_evidence") or {}
                end = packet.payload.get("capture_evidence") or {}
                if (isinstance(origin, dict) and isinstance(end, dict) and origin.get("capture_instance")
                        and all(origin.get(name) == end.get(name) for name in ("capture_instance", "generation"))):
                    cause = packet.metadata.get("vision_track_end_reason")
                    if cause in ("idle_timeout", "capture_changed", "source_closed", "pause_timeout",
                                 "source_reset", "category_changed"):
                        closed.metadata["vision_track_end_reason"] = cause
                if not allowed:
                    closed.metadata["category_gate_end_reason"] = "category_rejected"
                    logger = getattr(context, "logger", None)
                    if logger is not None:
                        logger.info("Category rejected: source=%s subject=%s previous=%s current=%s",
                                    key[0], key[2], _resolve_packet_category(previous),
                                    _resolve_packet_category(packet))
                return [closed]
            _record_filtered(context, packet)
            return []
        if not allowed:
            _record_filtered(context, packet, "category_rejected")
            return []
        if self._closed_subjects.capacity_reached or (
            previous is None and len(self._last_accepted) >= self._closed_subjects.capacity
        ):
            raise RuntimeError("Category gate subject capacity reached; restart the pipeline to resume new subjects")
        if self._closed_subjects.observe(key, subject):
            _record_filtered(context, packet)
            return []
        lifecycle = Lifecycle.OPEN if previous is None else Lifecycle.UPDATE
        output = self._with_lifecycle(packet, lifecycle) if packet.lifecycle != lifecycle else packet
        # Terminal packets retain observation data, never image buffers or later evidence.
        self._last_accepted[key] = replace(output, payload=deepcopy(output.payload),
                                           metadata=deepcopy(output.metadata), artifacts={})
        return [output]

    @staticmethod
    def _with_lifecycle(packet: Packet, lifecycle: Lifecycle) -> Packet:
        payload = deepcopy(packet.payload)
        if isinstance(payload.get("subject"), dict):
            payload["subject"]["lifecycle"] = lifecycle.value
        metadata = {**packet.metadata, "subject_lifecycle": lifecycle.value}
        return Packet.create(stream_id=packet.stream_id, lifecycle=lifecycle, payload=payload,
                             artifacts=packet.artifacts, metadata=metadata, parent_packet_id=packet.packet_id)


class CoreFilterConfig(BaseModel):
    model_config = ConfigDict(extra="forbid")

    enabled: bool = True
    expression: str = Field(
        default="",
        description="Boolean expression evaluated against payload/metadata. Empty means pass-through.",
    )
    preset_id: Literal[
        "",
        "object_category_in",
        "object_category_not_in",
        "lifecycle_is",
        "has_artifact",
    ] = ""

    categories: list[str] = Field(default_factory=list, description="Used by object_category_* presets.")
    lifecycles: list[Literal["open", "update", "close"]] = Field(default_factory=list, description="Used by lifecycle_is preset.")
    artifact_names: list[str] = Field(default_factory=list, description="Used by has_artifact preset.")

    invert: bool = Field(default=False, description="Inverts the predicate result.")

    @field_validator("expression")
    @classmethod
    def _trim_expression(cls, value: str) -> str:
        return str(value or "").strip()

    @field_validator("categories")
    @classmethod
    def _normalize_categories(cls, value: list[str]) -> list[str]:
        out: list[str] = []
        seen: set[str] = set()
        for raw in value:
            category = str(raw or "").strip().lower()
            if not category or category in seen:
                continue
            out.append(category)
            seen.add(category)
        return out

    @field_validator("artifact_names")
    @classmethod
    def _normalize_artifacts(cls, value: list[str]) -> list[str]:
        out: list[str] = []
        seen: set[str] = set()
        for raw in value:
            name = str(raw or "").strip()
            if not name or name in seen:
                continue
            out.append(name)
            seen.add(name)
        return out

    @field_validator("lifecycles")
    @classmethod
    def _normalize_lifecycles(cls, value: list[str]) -> list[str]:
        out: list[str] = []
        seen: set[str] = set()
        for raw in value:
            token = str(raw or "").strip().lower()
            if token not in {"open", "update", "close"}:
                raise ValueError("lifecycles must contain only: open, update, close")
            if token in seen:
                continue
            out.append(token)
            seen.add(token)
        return out

    @field_validator("expression")
    @classmethod
    def _validate_expression_is_safe(cls, value: str) -> str:
        # Only validate when preset is not used, or when expression is explicitly provided.
        if not value:
            return value
        SafeExpression.compile(value)
        return value


class CoreFilterRuntime(TransformOperatorRuntime):
    def __init__(self, config: dict[str, Any]) -> None:
        parsed = CoreFilterConfig.model_validate(config)
        self._config = parsed
        self._expr: SafeExpression | None = None
        if parsed.preset_id == "":
            if parsed.expression:
                self._expr = SafeExpression.compile(parsed.expression)
        self._allowed_by_stream: dict[str, bool] = {}

        self._category_set = set(parsed.categories)
        self._lifecycle_set = set(parsed.lifecycles)
        self._artifact_set = set(parsed.artifact_names)

    def _preset_match(self, packet: Packet) -> bool:
        preset_id = self._config.preset_id
        if preset_id == "":
            return True

        if preset_id in {"object_category_in", "object_category_not_in"}:
            if not self._category_set:
                return True
            category = _resolve_packet_category(packet)
            if not category:
                return preset_id == "object_category_not_in"
            if preset_id == "object_category_not_in":
                return category not in self._category_set
            return category in self._category_set

        if preset_id == "lifecycle_is":
            if not self._lifecycle_set:
                return True
            return packet.lifecycle.value in self._lifecycle_set

        if preset_id == "has_artifact":
            if not self._artifact_set:
                return True
            return any(name in packet.artifacts for name in self._artifact_set)

        return True

    def _matches(self, packet: Packet) -> bool:
        if not self._config.enabled:
            return True

        ok = self._preset_match(packet)
        if ok and self._expr is not None:
            ok = self._expr.evaluate(
                payload=packet.payload,
                metadata=packet.metadata,
                stream_id=packet.stream_id,
                lifecycle=packet.lifecycle.value,
                artifacts=set(packet.artifacts.keys()),
            )
        if self._config.invert:
            return not ok
        return bool(ok)

    async def process_packet(self, packet: Packet, context) -> list[Packet]:  # noqa: ANN001
        stream_key = packet.stream_id

        if packet.lifecycle == Lifecycle.OPEN:
            allowed = self._matches(packet)
            self._allowed_by_stream[stream_key] = allowed
            if allowed:
                return [packet]
            _record_filtered(context, packet)
            return []

        if packet.lifecycle == Lifecycle.CLOSE:
            allowed = self._allowed_by_stream.pop(stream_key, False)
            if allowed:
                return [packet]
            _record_filtered(context, packet)
            return []

        allowed = self._allowed_by_stream.get(stream_key)
        if allowed is False:
            _record_filtered(context, packet)
            return []

        # For update-only streams (e.g. camera frames), evaluate per packet without caching.
        if allowed is None:
            if self._matches(packet):
                return [packet]
            _record_filtered(context, packet)
            return []

        # Stream is opened downstream; filter UPDATE packets, but always allow CLOSE.
        if self._matches(packet):
            return [packet]
        _record_filtered(context, packet)
        return []


class BooleanGateConfig(BaseModel):
    model_config = ConfigDict(extra="forbid")

    fields: list[str] = Field(default_factory=list)
    missing: bool = False

    @field_validator("fields")
    @classmethod
    def _normalize_fields(cls, value: list[str]) -> list[str]:
        out: list[str] = []
        seen: set[str] = set()
        for raw in value:
            field_path = str(raw or "").strip()
            if not field_path or field_path in seen:
                continue
            out.append(field_path)
            seen.add(field_path)
        return out


class NotGateConfig(BaseModel):
    model_config = ConfigDict(extra="forbid")

    field: str = ""
    missing: bool = False

    @field_validator("field")
    @classmethod
    def _normalize_field(cls, value: str) -> str:
        return str(value or "").strip()


class BooleanGateRuntime(TransformOperatorRuntime):
    def __init__(self, config: dict[str, Any], *, operator: Literal["any", "all", "not"]) -> None:
        self._operator = operator
        self._allowed_by_stream: dict[str, bool] = {}
        if operator == "not":
            parsed = NotGateConfig.model_validate(config)
            self._fields = [parsed.field] if parsed.field else []
            self._missing = bool(parsed.missing)
        else:
            parsed = BooleanGateConfig.model_validate(config)
            self._fields = list(parsed.fields)
            self._missing = bool(parsed.missing)

    def _matches(self, packet: Packet) -> bool:
        if self._operator == "not":
            if not self._fields:
                return True
            return not _field_bool(packet, self._fields[0], missing=self._missing)
        if self._operator == "all":
            return all(_field_bool(packet, field, missing=self._missing) for field in self._fields)
        return any(_field_bool(packet, field, missing=self._missing) for field in self._fields)

    async def process_packet(self, packet: Packet, context) -> list[Packet]:  # noqa: ANN001
        stream_key = packet.stream_id

        if packet.lifecycle == Lifecycle.OPEN:
            allowed = self._matches(packet)
            self._allowed_by_stream[stream_key] = allowed
            if allowed:
                return [packet]
            _record_filtered(context, packet)
            return []

        if packet.lifecycle == Lifecycle.CLOSE:
            allowed = self._allowed_by_stream.pop(stream_key, False)
            if allowed:
                return [packet]
            _record_filtered(context, packet)
            return []

        allowed = self._allowed_by_stream.get(stream_key)
        if allowed is False:
            _record_filtered(context, packet)
            return []
        if allowed is None:
            allowed = self._matches(packet)
        if allowed:
            return [packet]
        _record_filtered(context, packet)
        return []


def register_gate_operators(registry: OperatorRegistry) -> None:
    registry.register_operator(
        operator_id="core.schedule_gate",
        description="Time/day gate that emits OPEN/CLOSE packets and can be connected to camera.source to pause RTSP reads.",
        config_model=ScheduleGateConfig,
        inputs=[],
        outputs=[{"name": "out"}],
        capabilities=["gate_control", "schedule", "realtime"],
        defaults=ScheduleGateConfig().model_dump(),
        state_kind="stateful_global",
        default_output_policy={
            "traffic": {"modality": "control.gate", "semantic_class": "control", "continuous": False},
            "queue": {"max_items": 1, "drop_policy": "latest_only"},
        },
        share_strategy="by_signature",
        owner="core",
        runtime_factory=lambda config, _deps: ScheduleGateRuntime(config),
    )
    registry.register_operator(
        operator_id="core.category_gate",
        description="Lifecycle-safe gate that includes/excludes packets by object category label.",
        config_model=CategoryGateConfig,
        inputs=[{"name": "in", "required": True}],
        outputs=[{"name": "out"}],
        capabilities=["filter", "category"],
        defaults=CategoryGateConfig().model_dump(),
        pressure_behavior="ignore",
        share_strategy="by_signature",
        owner="core",
        runtime_factory=lambda config, _deps: CategoryGateRuntime(config),
    )
    registry.register_operator(
        operator_id="core.filter",
        description="Deterministic filter operator with a safe expression evaluator (payload/metadata) and presets.",
        config_model=CoreFilterConfig,
        inputs=[{"name": "in", "required": True}],
        outputs=[{"name": "out"}],
        capabilities=["filter", "expression", "origin_compatible"],
        defaults=CoreFilterConfig().model_dump(),
        pressure_behavior="ignore",
        share_strategy="by_signature",
        owner="core",
        runtime_factory=lambda config, _deps: CoreFilterRuntime(config),
    )
    registry.register_operator(
        operator_id="core.any_gate",
        description="Lifecycle-safe gate that passes packets when any configured boolean field is true.",
        config_model=BooleanGateConfig,
        inputs=[{"name": "in", "required": True}],
        outputs=[{"name": "out"}],
        capabilities=["filter", "gate", "boolean"],
        defaults=BooleanGateConfig().model_dump(),
        state_kind="stateful_per_stream",
        pressure_behavior="ignore",
        share_strategy="by_signature",
        owner="core",
        runtime_factory=lambda config, _deps: BooleanGateRuntime(config, operator="any"),
    )
    registry.register_operator(
        operator_id="core.all_gate",
        description="Lifecycle-safe gate that passes packets when all configured boolean fields are true.",
        config_model=BooleanGateConfig,
        inputs=[{"name": "in", "required": True}],
        outputs=[{"name": "out"}],
        capabilities=["filter", "gate", "boolean"],
        defaults=BooleanGateConfig().model_dump(),
        state_kind="stateful_per_stream",
        pressure_behavior="ignore",
        share_strategy="by_signature",
        owner="core",
        runtime_factory=lambda config, _deps: BooleanGateRuntime(config, operator="all"),
    )
    registry.register_operator(
        operator_id="core.not_gate",
        description="Lifecycle-safe gate that passes packets when the configured boolean field is false.",
        config_model=NotGateConfig,
        inputs=[{"name": "in", "required": True}],
        outputs=[{"name": "out"}],
        capabilities=["filter", "gate", "boolean"],
        defaults=NotGateConfig().model_dump(),
        state_kind="stateful_per_stream",
        pressure_behavior="ignore",
        share_strategy="by_signature",
        owner="core",
        runtime_factory=lambda config, _deps: BooleanGateRuntime(config, operator="not"),
    )

    from .operators_routing import register_routing_operators

    register_routing_operators(registry)
