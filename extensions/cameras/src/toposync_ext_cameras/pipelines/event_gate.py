"""Control a camera observation window from a provider's bound signals."""
from __future__ import annotations

import asyncio
import time
from dataclasses import dataclass, field
from typing import Annotated, Any, Literal

from pydantic import BaseModel, ConfigDict, Field, field_validator

from toposync.runtime.camera_providers import CameraProviderUnavailable, call_camera_provider
from toposync.runtime.pipelines.execution import PipelineRuntimeDependencies, SourceOperatorRuntime
from toposync.runtime.pipelines.operator_registry import OperatorRegistry
from toposync.runtime.pipelines.runtime import Lifecycle, Packet


SignalKind = Annotated[str, Field(pattern=r"^[a-z][a-z0-9_]{0,63}$")]


class EventGateConfig(BaseModel):
    model_config = ConfigDict(extra="forbid", str_strip_whitespace=True)

    provider_id: str = ""
    camera_id: str = ""
    source_id: str = ""
    binding_id: str = ""
    signals: list[SignalKind] = Field(default_factory=lambda: ["motion"], min_length=1, max_length=32)
    match: Literal["any", "all"] = "any"
    hold_seconds: float = Field(default=0, ge=0, le=300, allow_inf_nan=False)
    poll_interval_ms: int = Field(default=500, ge=100, le=60_000)
    fail_open: bool = False

    @field_validator("signals")
    @classmethod
    def _unique_signals(cls, values: list[str]) -> list[str]:
        if len(set(values)) != len(values):
            raise ValueError("Each signal may be selected only once")
        return values


class _Signal(BaseModel):
    model_config = ConfigDict(strict=True, allow_inf_nan=False)

    kind: SignalKind
    value: bool | None
    changed_at: float | None = None


class _Reading(BaseModel):
    model_config = ConfigDict(strict=True)

    signals: list[_Signal] = Field(min_length=1, max_length=32)
    generation: int


@dataclass(frozen=True)
class _Decision:
    gate_open: bool
    value: bool | None
    reason: str
    generation: int | None
    reset: bool = field(compare=False)


class EventGateRuntime(SourceOperatorRuntime):
    def __init__(self, config: dict[str, Any], dependencies: PipelineRuntimeDependencies) -> None:
        self._config = EventGateConfig.model_validate(config)
        self._services = dependencies.services
        self._generation: int | None = None
        self._last_state: _Decision | None = None
        self._started_at = time.time()
        self._previous: dict[str, _Signal] = {}
        self._hold_until = 0.0

    async def _read(self) -> _Reading:
        config = self._config
        if self._services is None:
            raise CameraProviderUnavailable("Missing service registry")
        if not config.provider_id or not config.camera_id or not config.source_id:
            raise ValueError("Select a provider, camera and source")
        response = await asyncio.wait_for(
            call_camera_provider(
                self._services, config.provider_id, "read_signal",
                camera_id=config.camera_id, source_id=config.source_id, binding_id=config.binding_id,
            ),
            timeout=5.0,
        )
        reading = _Reading.model_validate(response)
        kinds = {signal.kind for signal in reading.signals}
        if len(kinds) != len(reading.signals) or not kinds.issuperset(config.signals):
            raise ValueError("Signal selection is not available in the configured binding")
        return reading

    def _reset(self, generation: int | None) -> None:
        self._generation = generation
        self._started_at = time.time()
        self._previous.clear()
        self._hold_until = 0.0

    def _falling_edge(self, signal: _Signal, now: float) -> float | None:
        previous = self._previous.get(signal.kind)
        self._previous[signal.kind] = signal
        if signal.value is not False or previous is None or previous.value is None:
            return None
        changed = signal.changed_at
        if changed is None:
            return now if previous.value else None
        if not self._started_at < changed <= now:
            return None
        # Two inactive observations can straddle a pulse only if the provider
        # witnessed a new transition between them.
        if previous.value or (previous.changed_at is not None and changed > previous.changed_at):
            return changed
        return None

    def _evaluate(self, reading: _Reading) -> _Decision:
        reset = self._generation is not None and self._generation != reading.generation
        if reset:
            self._reset(reading.generation)
        self._generation = reading.generation
        selected = [signal for signal in reading.signals if signal.kind in self._config.signals]
        values = [signal.value for signal in selected]
        # One active signal decides "any". One inactive signal decides "all".
        decisive = self._config.match == "any"
        value = decisive if decisive in values else None if None in values else not decisive
        now, clock = time.time(), time.monotonic()
        falling_edges = [edge for signal in selected if (edge := self._falling_edge(signal, now)) is not None]
        if value is None:
            self._hold_until = 0.0
            return _Decision(self._config.fail_open, None, "unknown", reading.generation, True)
        if value:
            self._hold_until = 0.0
            return _Decision(True, True, "active", reading.generation, reset)

        # If several signals fell in "all" mode, overlap was only proven by a
        # previous positive reading and ended with the earliest falling edge.
        previously_active = self._last_state is not None and self._last_state.value is True
        if None in values:
            self._hold_until = 0.0
        elif falling_edges and (decisive or values.count(False) == 1 or previously_active):
            ended_at = max(falling_edges) if decisive else min(falling_edges)
            remaining = self._config.hold_seconds - (now - ended_at)
            self._hold_until = max(self._hold_until, clock + remaining)
        held = clock < self._hold_until
        return _Decision(held, False, "held" if held else "inactive", reading.generation, reset)

    async def produce(self, context) -> Packet | None:  # noqa: ANN001
        try:
            state = self._evaluate(await self._read())
        except (CameraProviderUnavailable, ValueError):
            self._reset(None)
            state = _Decision(False, None, "invalid_binding", None, True)
        except (RuntimeError, OSError):
            self._reset(None)
            state = _Decision(self._config.fail_open, None, "unavailable", None, True)

        if state == self._last_state:
            return None
        lifecycle = Lifecycle.OPEN if state.gate_open else Lifecycle.CLOSE
        if self._last_state is not None and self._last_state.gate_open == state.gate_open:
            lifecycle = Lifecycle.UPDATE
        self._last_state = state
        return Packet.create(
            stream_id=f"camera:{self._config.camera_id}:{self._config.source_id}:event_gate",
            lifecycle=lifecycle,
            payload={
                "camera_id": self._config.camera_id,
                "camera_source_id": self._config.source_id,
                "gate_open": state.gate_open,
                "event_gate": {
                    "known": state.value is not None, "value": state.value,
                    "reason": state.reason, "reset": state.reset,
                },
            },
            metadata={"camera_id": self._config.camera_id, "event_gate_open": state.gate_open},
        )

    async def idle_sleep(self, context) -> None:  # noqa: ANN001
        delay = self._config.poll_interval_ms / 1000
        remaining = self._hold_until - time.monotonic()
        await context.sleep(min(delay, remaining) if remaining > 0 else delay)


def register_event_gate_operator(registry: OperatorRegistry) -> None:
    registry.register_operator(
        operator_id="camera.event_gate",
        description="Open a camera observation window using bound event signals.",
        config_model=EventGateConfig,
        inputs=[],
        outputs=[{"name": "out"}],
        capabilities=["camera", "gate_control", "realtime", "motion", "origin_only"],
        defaults=EventGateConfig().model_dump(),
        produces_payload_keys=["camera_id", "camera_source_id", "gate_open", "event_gate"],
        share_strategy="by_signature",
        owner="com.toposync.cameras",
        ui={"pipeline_group": "input", "pipeline_order": 24, "aliases": ["event", "gate", "sensor"]},
        runtime_factory=EventGateRuntime,
    )
