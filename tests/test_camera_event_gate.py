from __future__ import annotations

import asyncio
from types import SimpleNamespace

import pytest
from pydantic import ValidationError

from toposync.runtime.camera_providers import register_camera_provider
from toposync.runtime.pipelines import Lifecycle, OperatorRegistry, Packet, PipelineRuntimeDependencies
from toposync.runtime.pipelines.operators_gates import CoreFilterRuntime
from toposync.runtime.services import ServiceRegistry
from toposync_ext_cameras.pipelines import event_gate, operators
from toposync_ext_vision.pipelines import VisionDetectRuntime

from test_camera_source_cadence import setup_sources
from test_vision_detect_runtime import _build_registry, _Context


def _runtime(monkeypatch, **options):
    clock = SimpleNamespace(now=1000.0)
    monkeypatch.setattr(event_gate, "time", SimpleNamespace(
        time=lambda: clock.now, monotonic=lambda: clock.now,
    ))
    services = ServiceRegistry()
    state = SimpleNamespace(generation=1, values={"motion": False}, changed_at=950.0, error=None)

    async def read_signal(**kwargs):
        assert kwargs == {"camera_id": "cadence", "source_id": "wide", "binding_id": "fixture"}
        if state.error is not None:
            raise state.error
        return {"generation": state.generation, "signals": [
            {"kind": key, "value": value, "changed_at": state.changed_at, "private": "hidden"}
            for key, value in state.values.items()
        ]}

    register_camera_provider(services, provider_id="org.test.signals", read_signal=read_signal)
    config = {"provider_id": "org.test.signals", "camera_id": "cadence", "source_id": "wide",
              "binding_id": "fixture", **options}
    return clock, state, event_gate.EventGateRuntime(config, PipelineRuntimeDependencies(services=services))


def test_gate_contract_has_no_device_settings():
    registry = OperatorRegistry()
    event_gate.register_event_gate_operator(registry)
    definition = registry.get("camera.event_gate").definition
    assert {"origin_only", "motion"} <= set(definition.capabilities)
    for config in ({"entity_id": "binary_sensor.test"}, {"server_id": "local"}, {"signals": []},
                   {"signals": ["motion", "motion"]}, {"hold_seconds": float("inf")}):
        with pytest.raises(ValidationError):
            event_gate.EventGateConfig.model_validate(config)


@pytest.mark.parametrize(("match", "person", "pet", "expected"), [
    ("any", None, True, True), ("any", False, None, None), ("any", False, False, False),
    ("all", None, True, None), ("all", False, None, False), ("all", True, True, True),
])
@pytest.mark.parametrize("fail_open", [False, True])
def test_three_valued_logic_and_repeated_states(monkeypatch, match, person, pet, expected, fail_open):
    async def scenario():
        _, state, gate = _runtime(monkeypatch, signals=["person", "pet"], match=match, fail_open=fail_open)
        state.values = {"person": person, "pet": pet}
        packet = await gate.produce(None)
        assert packet.payload["gate_open"] is (fail_open if expected is None else expected)
        assert packet.payload["event_gate"]["known"] is (expected is not None)
        assert packet.payload["event_gate"]["value"] is expected
        assert "hidden" not in repr(packet)
        assert await gate.produce(None) is None
    asyncio.run(scenario())


@pytest.mark.parametrize("seconds", [3, 5])
def test_pulses_expire_once_without_replaying_old_observations(monkeypatch, seconds):
    async def scenario():
        clock, state, gate = _runtime(monkeypatch, hold_seconds=seconds)
        state.changed_at = clock.now - 0.1
        assert (await gate.produce(None)).lifecycle == Lifecycle.CLOSE
        clock.now += 1.0
        state.changed_at = clock.now - 0.5
        assert (await gate.produce(None)).lifecycle == Lifecycle.OPEN
        clock.now = state.changed_at + seconds - 0.01
        assert await gate.produce(None) is None
        clock.now += 0.01
        assert (await gate.produce(None)).lifecycle == Lifecycle.CLOSE
        assert await gate.produce(None) is None

        clock.now += 1
        state.changed_at = clock.now
        state.values["motion"] = True
        assert (await gate.produce(None)).lifecycle == Lifecycle.OPEN
        clock.now += 1
        state.changed_at = clock.now
        state.values["motion"] = False
        assert (await gate.produce(None)).lifecycle == Lifecycle.UPDATE
        state.generation += 1
        reset = await gate.produce(None)
        assert reset.lifecycle == Lifecycle.CLOSE
        assert reset.payload["event_gate"]["reset"] is True
        clock.now += 1
        state.values["motion"] = None
        assert not (await gate.produce(None)).payload["event_gate"]["known"]
        clock.now += 1
        state.values["motion"] = False
        state.changed_at = clock.now
        assert not (await gate.produce(None)).payload["gate_open"]
    asyncio.run(scenario())


def test_only_transient_failures_can_open_a_gate(monkeypatch):
    async def scenario():
        _, state, gate = _runtime(monkeypatch, fail_open=True)
        state.error = TimeoutError()
        assert (await gate.produce(None)).payload["gate_open"]
        state.error = ValueError("private server diagnostics")
        packet = await gate.produce(None)
        assert not packet.payload["gate_open"]
        assert "private" not in repr(packet)
        state.error = None
        state.values = {"pet": True}
        assert await gate.produce(None) is None
        _, _, missing = _runtime(monkeypatch, provider_id="org.test.absent", fail_open=True)
        assert not (await missing.produce(None)).payload["gate_open"]
    asyncio.run(scenario())


class _Gate:
    packet = None

    async def get(self, **kwargs):
        packet, self.packet = self.packet, None
        return SimpleNamespace(accepted=packet is not None, item=packet)


def test_event_source_filter_and_detector_respect_window_and_schedule(monkeypatch):
    async def scenario():
        clock, capture, _, context = setup_sources(monkeypatch)
        source = operators.CameraSourceRuntime({
            "camera_id": "cadence", "source_id": "wide", "fps": 5,
            "gate_min_observation_seconds": 2, "keep_capture_when_gate_closed": True,
        }, PipelineRuntimeDependencies())
        source._capture_service = capture
        _, state, gate = _runtime(monkeypatch)
        channel = context.inputs["gate"] = _Gate()
        frame_filter = CoreFilterRuntime({"expression":
            "metadata.event_gate_open and 1000 <= (payload.frame_ts % 86400) < 1005"})
        detections = []

        class Backend:
            backend_id = "fake"

            def detect(self, frame, *, categories=None):
                detections.append(clock.now)
                return []

        detector = VisionDetectRuntime({"model_id": "fake.detector", "emit_mode": "annotate"},
                                      PipelineRuntimeDependencies(
                                          detector_backend_factory=lambda manifest: Backend(),
                                          vision_model_registry=_build_registry(),
                                      ))

        async def sample(now, active, expected_open):
            clock.now = now
            state.values["motion"] = active
            channel.packet = await gate.produce(None)
            frame = await source.produce(context)
            assert frame.metadata["event_gate_open"] is expected_open
            assert "onvif_gate_open" not in frame.metadata
            assert "native_observation" not in frame.payload
            for allowed in await frame_filter.process_packet(frame, context):
                await detector.process_packet(allowed, _Context())

        await sample(0, False, False)
        await sample(1, True, True)
        await sample(2, False, True)
        await sample(3, False, False)
        await sample(5, True, True)
        assert detections == [1, 2]
        state.generation += 1
        await sample(6, False, False)
        await sample(7, True, True)
        channel.packet = Packet.create(stream_id="other", payload={
            "gate_open": True, "event_gate": {}, "camera_id": "cadence", "camera_source_id": "other",
        })
        clock.now = 8
        assert (await source.produce(context)).metadata["event_gate_open"] is False
        channel.packet = Packet.create(stream_id="native", payload={"gate_open": True, "onvif": {"known": True}})
        clock.now = 9
        native = await source.produce(context)
        assert native.metadata["event_gate_open"] and native.metadata["onvif_gate_open"]
        context.inputs.clear()
        clock.now = 10
        frame = await source.produce(context)
        assert "event_gate_open" not in frame.metadata
        assert "native_observation" not in frame.payload
        await source.shutdown()
        await detector.shutdown()
    asyncio.run(scenario())


def test_all_does_not_infer_simultaneous_activity_from_disjoint_pulses(monkeypatch):
    async def scenario():
        clock, state, gate = _runtime(monkeypatch, signals=["person", "pet"], match="all", hold_seconds=3)
        state.values = {"person": False, "pet": False}
        assert not (await gate.produce(None)).payload["gate_open"]
        clock.now += 1
        state.changed_at = clock.now
        assert await gate.produce(None) is None
        clock.now += 1
        state.changed_at = clock.now
        state.values = {"person": True, "pet": True}
        assert (await gate.produce(None)).payload["gate_open"]
        clock.now += 1
        state.changed_at = clock.now
        state.values = {"person": False, "pet": False}
        assert (await gate.produce(None)).payload["gate_open"]
        clock.now += 3
        assert not (await gate.produce(None)).payload["gate_open"]
    asyncio.run(scenario())
