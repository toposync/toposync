from __future__ import annotations

import asyncio
import logging
import time
from typing import Any

import pytest

from fastapi.testclient import TestClient

from toposync.app import create_app
from toposync.runtime.config_store import AppSettings
from toposync.runtime.pipelines.execution import NodeRuntimeMetrics, PipelineRuntimeDependencies
from toposync.runtime.pipelines.operator_registry import OperatorRegistry
from toposync.runtime.pipelines.runtime import Artifact, Lifecycle, Packet
from toposync_ext_ai.catalog import normalize_model_ref
from toposync_ext_ai.constants import EXTENSION_ID
from toposync_ext_ai.pipelines import register_ai_pipeline_operators
from toposync_ext_ai.pipelines.runtime import AiConditionFilterRuntime, AiSmartCropRuntime
from toposync_ext_ai.providers import ConditionEvaluationResult, RegionDetection, RegionDetectionResult
from toposync_ext_ai.router import AiRouter


class _FakeServices:
    def __init__(self, *, region: dict[str, Any] | None = None, condition: dict[str, Any] | None = None) -> None:
        self.region = region or {}
        self.condition = condition or {}
        self.calls: list[tuple[str, dict[str, Any]]] = []

    async def call(self, service_id: str, **kwargs: Any) -> Any:
        self.calls.append((service_id, kwargs))
        if service_id == "ai.infer.locate_region":
            return dict(self.region)
        if service_id == "ai.infer.evaluate_condition":
            return dict(self.condition)
        raise KeyError(service_id)


class _FakeConfigStore:
    def __init__(self, settings: dict[str, Any] | None = None) -> None:
        self.settings = AppSettings(core={}, extensions={EXTENSION_ID: dict(settings or {})})

    async def get_settings(self) -> AppSettings:
        return self.settings

    async def replace_settings(self, settings: AppSettings) -> AppSettings:
        self.settings = settings
        return settings


class _ConditionRunContext:
    def __init__(self) -> None:
        self.node_id = "condition"
        self.metrics = NodeRuntimeMetrics()
        self.logger = logging.getLogger("tests.ai.condition")
        self.emitted: list[Packet] = []
        self._queue: asyncio.Queue[Packet] = asyncio.Queue()
        self._cancelled = False

    async def put(self, packet: Packet) -> None:
        await self._queue.put(packet)

    async def read(self, *, port: str = "in", timeout_s: float = 0.2) -> Packet | None:  # noqa: ARG002
        try:
            packet = await asyncio.wait_for(self._queue.get(), timeout=timeout_s)
        except TimeoutError:
            self.metrics.timeout_count += 1
            return None
        self.metrics.processed_packets += 1
        return packet

    async def emit(self, packet: Packet, *, port: str = "out", timeout_s: float = 0.1) -> int:  # noqa: ARG002
        self.emitted.append(packet)
        self.metrics.emitted_packets += 1
        return 1

    def cancel(self) -> None:
        self._cancelled = True

    def is_cancelled(self) -> bool:
        return self._cancelled


class _TelemetryContext:
    def __init__(self) -> None:
        self.samples: list[tuple[str, float, float | None]] = []

    def observe_telemetry_numeric(
        self,
        metric_id: str,
        value: float,
        *,
        now_s: float | None = None,
    ) -> None:
        self.samples.append((metric_id, value, now_s))


class _BlockingConditionServices:
    def __init__(
        self,
        *,
        settings: dict[str, Any] | None = None,
        primary_profile_id: str = "primary",
        blocked_primary_calls: int = 1,
    ) -> None:
        self.settings = settings or {}
        self.primary_profile_id = primary_profile_id
        self.blocked_primary_calls = blocked_primary_calls
        self.calls: list[tuple[str, dict[str, Any]]] = []
        self.primary_started = asyncio.Event()
        self.fallback_started = asyncio.Event()
        self.release_primary = asyncio.Event()
        self._blocked_count = 0

    async def call(self, service_id: str, **kwargs: Any) -> Any:
        if service_id == "ai.settings.get":
            return dict(self.settings)
        if service_id != "ai.infer.evaluate_condition":
            raise KeyError(service_id)

        self.calls.append((service_id, kwargs))
        profile_id = str(kwargs.get("profile_id") or "")
        if (
            profile_id == self.primary_profile_id
            and self._blocked_count < self.blocked_primary_calls
        ):
            self._blocked_count += 1
            self.primary_started.set()
            await self.release_primary.wait()
        elif profile_id != self.primary_profile_id:
            self.fallback_started.set()

        return {
            "matches": True,
            "confidence": 0.9,
            "reason": "test",
            "profile_id": profile_id,
            "provider_id": f"{profile_id}_provider",
            "model": f"{profile_id}_model",
        }


def _image_packet(stream_id: str = "camera:test") -> Packet:
    import numpy as np

    frame = np.zeros((32, 32, 3), dtype=np.uint8)
    return Packet.create(
        stream_id=stream_id,
        artifacts={
            "main": Artifact(name="main", data=frame, mime_type="image/raw"),
            "aux": Artifact(name="aux", data=frame, mime_type="image/raw"),
        },
    )


async def _wait_until(predicate, *, timeout_s: float = 1.0) -> None:  # noqa: ANN001
    async def poll() -> None:
        while not predicate():
            await asyncio.sleep(0.01)

    await asyncio.wait_for(poll(), timeout=timeout_s)


def test_ai_extension_registers_initial_operators() -> None:
    registry = OperatorRegistry()
    register_ai_pipeline_operators(registry)

    smart_crop = registry.get("ai.smart_crop")
    condition_filter = registry.get("ai.condition_filter")

    assert smart_crop is not None
    assert condition_filter is not None
    assert smart_crop.owner == "com.toposync.ai"
    assert condition_filter.owner == "com.toposync.ai"
    assert smart_crop.definition.defaults["profile_id"] == "local_qwen3_vl_quality"
    assert smart_crop.definition.defaults["missing_policy"] == "drop"
    assert condition_filter.definition.defaults["max_concurrency"] == 1
    assert condition_filter.definition.defaults["concurrency_policy"] == "skip"
    assert "main" in smart_crop.definition.requires_artifacts
    assert "vision" in smart_crop.definition.produces_payload_keys
    assert "ai" in condition_filter.definition.produces_payload_keys


@pytest.mark.parametrize("operator,description_field", [
    ("ai.smart_crop", "target_description"),
    ("ai.condition_filter", "condition_description"),
])
@pytest.mark.parametrize("scenario,expected", [
    ("missing_description", "ai_description_missing"),
    ("missing_context", "ai_settings_unavailable"),
    ("invalid_settings", "ai_settings_unavailable"),
    ("missing_profile", "ai_profile_unavailable"),
    ("disabled_profile", "ai_profile_unavailable"),
    ("disabled_provider", "ai_profile_unavailable"),
    ("images_forbidden", "ai_images_not_allowed"),
    ("profile_fallback", "ai_configuration_checked"),
    ("operator_fallback", "ai_configuration_checked"),
    ("configured", "ai_configuration_checked"),
])
def test_ai_diagnostics_reuse_profile_selection_without_inference_or_secret_disclosure(
    monkeypatch, operator, description_field, scenario, expected
):
    import copy

    def forbid_provider(*_args, **_kwargs):
        pytest.fail("Configuration diagnostics must not construct or contact an AI provider")

    monkeypatch.setattr("toposync_ext_ai.router.build_provider", forbid_provider)
    registry = OperatorRegistry()
    register_ai_pipeline_operators(registry)
    settings = {
        "default_profile_id": "primary",
        "providers": [
            {"id": "cloud", "kind": "openai", "api_key": "secret-never-returned", "allow_image_upload": True},
            {"id": "local", "kind": "ollama"},
        ],
        "profiles": [
            {"id": "primary", "provider_id": "cloud", "model": "example"},
            {"id": "backup", "provider_id": "local", "model": "example"},
        ],
    }
    config = {description_field: "Observe an object", "profile_id": "primary"}
    context = {"extension_settings": {EXTENSION_ID: settings}}
    if scenario == "missing_description":
        config[description_field] = " "
    elif scenario == "missing_context":
        context = {}
    elif scenario == "invalid_settings":
        settings["limits"] = {"max_concurrency": "secret-never-returned"}
    elif scenario == "missing_profile":
        config["profile_id"] = "absent"
    elif scenario == "disabled_profile":
        settings["profiles"][0]["enabled"] = False
    elif scenario == "disabled_provider":
        settings["providers"][0]["enabled"] = False
    elif scenario == "images_forbidden":
        settings["providers"][0]["allow_image_upload"] = False
    elif scenario == "profile_fallback":
        settings["providers"][0]["allow_image_upload"] = False
        settings["profiles"][0]["fallback_profile_ids"] = ["backup"]
    elif scenario == "operator_fallback":
        config["profile_id"] = "absent"
        config["fallback_profile_ids"] = ["backup", "backup"]
    before = copy.deepcopy(settings)
    diagnostics = registry.collect_diagnostics(operator, config, context)
    assert [item.code for item in diagnostics] == [expected]
    assert diagnostics[0].severity == ("info" if expected == "ai_configuration_checked" else "error")
    assert "secret-never-returned" not in str([item.model_dump() for item in diagnostics])
    assert settings == before, "Preflight must not modify image permissions or configuration"


@pytest.mark.parametrize("scenario,expected", [
    ("available", "ai_model_inventory_checked"),
    ("fallback", "ai_model_inventory_checked"),
    ("missing", "ai_model_unavailable"),
    ("provider_error", "ai_provider_unavailable"),
    ("timeout", "ai_provider_unavailable"),
    ("other_provider", "ai_configuration_checked"),
])
def test_ai_inventory_checks_are_bounded_deduplicated_and_do_not_claim_inference(monkeypatch, scenario, expected):
    calls = []

    async def provider_test(_self, **payload):
        calls.append(payload)
        if scenario == "provider_error":
            raise RuntimeError("secret-never-returned")
        await asyncio.sleep(0)
        model = "alternate" if scenario == "fallback" else "chosen"
        return {"ok": True, "models": [] if scenario == "missing" else [{"name": model}]}

    monkeypatch.setattr(AiRouter, "test_provider", provider_test)
    context = {"check_runtime_prerequisites": True, "extension_settings": {EXTENSION_ID: {
        "providers": [{"id": "provider", "kind": "openai" if scenario == "other_provider" else "ollama",
                       "allow_image_upload": True}],
        "profiles": [
            {"id": "main", "provider_id": "provider", "model": "chosen", "fallback_profile_ids": ["backup"]},
            {"id": "backup", "provider_id": "provider", "model": "alternate"},
        ],
    }}}
    if scenario == "timeout":
        context["ai_inventory_deadline"] = time.monotonic() - 1
    registry = OperatorRegistry()
    register_ai_pipeline_operators(registry)
    for operator, field in [("ai.smart_crop", "target_description"), ("ai.condition_filter", "condition_description")]:
        diagnostics = registry.collect_diagnostics(operator, {field: "Observe the doorway", "profile_id": "main"}, context)
        assert [item.code for item in diagnostics] == [expected]
        assert "secret-never-returned" not in str([item.model_dump() for item in diagnostics])
    assert len(calls) == (0 if scenario == "other_provider" else 1), "Alternatives and steps share one provider inventory"


@pytest.mark.parametrize("failure", [False, True])
def test_ai_inventory_uses_selected_processing_server_and_closes_transport(monkeypatch, failure):
    import httpx
    import json

    clients, requests = [], []
    original_client = httpx.AsyncClient

    async def request_handler(request):
        requests.append(request)
        assert request.url == "http://worker.invalid/prefix/api/ai/providers/test"
        assert request.headers.get("authorization", "").startswith("Basic ")
        payload = json.loads(request.content)
        assert payload["provider"]["host"] == "http://127.0.0.1:11434"
        assert payload["model"] == "remote-only"
        return httpx.Response(502, text="secret-never-returned") if failure else httpx.Response(
            200, json={"ok": True, "models": [{"name": "remote-only"}]}
        )

    def client_factory(**kwargs):
        assert kwargs["trust_env"] is False
        client = original_client(**kwargs, transport=httpx.MockTransport(request_handler))
        clients.append(client)
        return client

    async def must_not_probe_local(*_args, **_kwargs):
        pytest.fail("Remote inventory must not be checked from the origin")

    monkeypatch.setattr(httpx, "AsyncClient", client_factory)
    monkeypatch.setattr(AiRouter, "test_provider", must_not_probe_local)
    context = {
        "check_runtime_prerequisites": True, "processing_server_id": "remote",
        "processing_server": {"url": "http://worker.invalid/prefix", "username": "fixture", "password": "secret-never-returned"},
        "extension_settings": {EXTENSION_ID: {
            "providers": [{"id": "provider", "host": "http://127.0.0.1:11434"}],
            "profiles": [{"id": "main", "provider_id": "provider", "model": "remote-only"}],
        }},
    }
    registry = OperatorRegistry()
    register_ai_pipeline_operators(registry)
    diagnostics = registry.collect_diagnostics("ai.smart_crop", {"profile_id": "main", "target_description": "Observe"}, context)
    assert [item.code for item in diagnostics] == ["ai_provider_unavailable" if failure else "ai_model_inventory_checked"]
    assert len(requests) == 1 and all(client.is_closed for client in clients)
    assert "secret-never-returned" not in str([item.model_dump() for item in diagnostics])


def test_ai_result_parsers_accept_common_model_aliases() -> None:
    region = RegionDetectionResult.model_validate(
        {"bbox": [200, 100, 800, 900], "score": 0.7, "category": "pool"}
    )
    assert region.found is True
    assert region.confidence == pytest.approx(0.7)
    assert region.bbox01 == pytest.approx([0.2, 0.1, 0.8, 0.9])
    assert region.label == "pool"
    assert len(region.detections) == 1

    condition = ConditionEvaluationResult.model_validate({"answer": True, "score": 0.62})
    assert condition.matches is True
    assert condition.confidence == pytest.approx(0.62)


@pytest.mark.parametrize("model_type", [RegionDetection, RegionDetectionResult])
@pytest.mark.parametrize("canonical,label", [
    ({"bbox01": None, "confidence": None, "label": None}, "cat"),
    ({"bbox01": [0.1, 0.2, 0.8, 0.9], "confidence": 0, "label": ""}, "cat"),
    ({"bbox01": [0.1, 0.2, 0.8, 0.9], "confidence": False, "label": False}, ""),
])
def test_ai_region_aliases_preserve_precedence_and_empty_values(model_type, canonical, label):
    raw = {**canonical, "bbox": None, "box": [100, 200, 800, 900], "bbox_2d": [0, 0, 1, 1],
           "score": 0, "probability": 0.9, "name": "", "class": False,
           "category": "cat", "description": "other", "found": False}
    result = model_type.model_validate(raw)
    assert result.bbox01 == pytest.approx([0.1, 0.2, 0.8, 0.9])
    assert result.confidence == 0
    assert result.label == label
    assert raw["description"] == "other" and raw["found"] is False


def test_ai_model_ref_normalization_matches_ollama_display_names() -> None:
    expected = normalize_model_ref("qwen3.8:27b-mlx")

    assert normalize_model_ref("Qwen3.8 27B MLX") == expected
    assert normalize_model_ref(" qwen3.8:27B-mlx ") == expected
    assert normalize_model_ref("QWEN3.8_27B_MLX") == expected


def test_ai_region_result_supports_multiple_detections() -> None:
    region = RegionDetectionResult.model_validate(
        {
            "objects": [
                {"bbox": [100, 100, 300, 300], "score": 0.62, "category": "person"},
                {"bbox": [450, 250, 900, 900], "score": 0.91, "category": "person"},
            ],
            "reason": "two people",
        }
    )

    assert region.found is True
    assert len(region.detections) == 2
    assert region.confidence == pytest.approx(0.91)
    assert region.bbox01 == pytest.approx([0.45, 0.25, 0.9, 0.9])


@pytest.mark.parametrize(("runtime_type", "description_field", "service_id"), [
    (AiSmartCropRuntime, "target_description", "ai.infer.locate_region"),
    (AiConditionFilterRuntime, "condition_description", "ai.infer.evaluate_condition"),
])
@pytest.mark.parametrize("selected", ["main", "portrait"])
def test_ai_inference_only_receives_selected_public_pixels(runtime_type, description_field, service_id, selected):
    import numpy as np

    services = _FakeServices()
    config = {description_field: "fixture", "profile_id": "remote-test"}
    if selected != "main":
        config["input_artifact_name"] = selected
    runtime = runtime_type(config, PipelineRuntimeDependencies(services=services))
    public = np.zeros((32, 32, 3), dtype=np.uint8)
    private = np.full_like(public, 233)
    other = "main" if selected == "portrait" else "portrait"

    def process(selected_is_private):
        artifacts = {
            key: Artifact(name=key, private=hidden, data=private if hidden else public)
            for key, hidden in [(selected, selected_is_private), (other, not selected_is_private)]
        }
        packet = Packet.create(stream_id="privacy-check", artifacts=artifacts)
        asyncio.run(runtime.process_packet(packet, None))

    process(True)
    assert services.calls == []
    process(False)
    (called_service, arguments), = services.calls
    assert called_service == service_id
    assert arguments["profile_id"] == "remote-test"
    assert arguments["image"] is public


def test_ai_smart_crop_uses_ai_bbox_and_updates_frame() -> None:
    async def scenario() -> Packet:
        import numpy as np

        frame = np.zeros((100, 200, 3), dtype=np.uint8)
        packet = Packet.create(
            stream_id="camera:test",
            payload={"frame_width": 200, "frame_height": 100},
            artifacts={
                "main": Artifact(name="main", data=frame, mime_type="image/raw"),
                "aux": Artifact(name="aux", data=frame, mime_type="image/raw"),
            },
        )
        services = _FakeServices(
            region={
                "found": True,
                "confidence": 0.82,
                "bbox01": [0.25, 0.2, 0.75, 0.6],
                "label": "sofa",
                "profile_id": "local_qwen3_vl_quality",
                "provider_id": "ollama_local",
                "model": "qwen3.8:27b-mlx",
            }
        )
        runtime = AiSmartCropRuntime(
            {
                "target_description": "sofa",
                "padding_ratio": 0.0,
                "confidence_threshold": 0.5,
                "refresh_on_ptz_idle": False,
            },
            PipelineRuntimeDependencies(services=services),
        )
        out_packets = await runtime.process_packet(packet, None)
        assert len(out_packets) == 1
        return out_packets[0]

    out = asyncio.run(scenario())
    assert "main" in out.artifacts
    assert tuple(getattr(out.artifacts["main"].data, "shape", ())) == (40, 100, 3)
    detections = out.payload["vision"]["detections"]
    assert detections[0]["bbox01"] == pytest.approx([0.25, 0.2, 0.75, 0.6])
    assert detections[0]["score"] == pytest.approx(0.82)
    assert detections[0]["label"] == "sofa"
    assert out.payload["frame_crop"]["bbox01"] == pytest.approx([0.25, 0.2, 0.75, 0.6])
    assert out.payload["ai"]["smart_crop"]["status"] == "found"
    assert out.payload["ai"]["smart_crop"]["model"] == "qwen3.8:27b-mlx"
    assert len(out.payload["ai"]["smart_crop"]["detections"]) == 1


def test_ai_smart_crop_can_union_multiple_detections() -> None:
    async def scenario() -> Packet:
        import numpy as np

        frame = np.zeros((100, 200, 3), dtype=np.uint8)
        packet = Packet.create(
            stream_id="camera:test",
            payload={"frame_width": 200, "frame_height": 100},
            artifacts={
                "main": Artifact(name="main", data=frame, mime_type="image/raw"),
                "aux": Artifact(name="aux", data=frame, mime_type="image/raw"),
            },
        )
        services = _FakeServices(
            region={
                "found": True,
                "detections": [
                    {"confidence": 0.82, "bbox01": [0.1, 0.1, 0.2, 0.3], "label": "cat"},
                    {"confidence": 0.91, "bbox01": [0.6, 0.4, 0.9, 0.9], "label": "cat"},
                ],
                "profile_id": "local_qwen3_vl_quality",
                "provider_id": "ollama_local",
                "model": "qwen3.8:27b-mlx",
            }
        )
        runtime = AiSmartCropRuntime(
            {
                "target_description": "cat",
                "padding_ratio": 0.0,
                "confidence_threshold": 0.5,
                "detection_strategy": "union",
                "refresh_on_ptz_idle": False,
            },
            PipelineRuntimeDependencies(services=services),
        )
        out_packets = await runtime.process_packet(packet, None)
        assert len(out_packets) == 1
        return out_packets[0]

    out = asyncio.run(scenario())
    assert tuple(getattr(out.artifacts["main"].data, "shape", ())) == (80, 160, 3)
    detections = out.payload["vision"]["detections"]
    assert detections[0]["bbox01"] == pytest.approx([0.1, 0.1, 0.2, 0.3])
    assert detections[0]["score"] == pytest.approx(0.82)
    assert out.payload["frame_crop"]["detection_strategy"] == "union"
    assert out.payload["frame_crop"]["selected_detection_index"] is None
    assert len(detections) == 2
    assert len(out.payload["ai"]["smart_crop"]["detections"]) == 2


def test_ai_smart_crop_drops_by_default_when_target_is_missing() -> None:
    async def scenario() -> list[Packet]:
        import numpy as np

        frame = np.zeros((32, 32, 3), dtype=np.uint8)
        packet = Packet.create(
            stream_id="camera:test",
            artifacts={
                "main": Artifact(name="main", data=frame, mime_type="image/raw"),
                "aux": Artifact(name="aux", data=frame, mime_type="image/raw"),
            },
        )
        services = _FakeServices(
            region={
                "found": False,
                "confidence": 0.0,
                "reason": "not_found",
                "profile_id": "local_qwen3_vl_quality",
                "provider_id": "ollama_local",
                "model": "qwen3.8:27b-mlx",
            }
        )
        runtime = AiSmartCropRuntime(
            {
                "target_description": "car",
                "refresh_on_ptz_idle": False,
            },
            PipelineRuntimeDependencies(services=services),
        )
        return await runtime.process_packet(packet, None)

    assert asyncio.run(scenario()) == []


def test_ai_condition_filter_emits_only_matching_packets() -> None:
    async def scenario(matches: bool) -> list[Packet]:
        import numpy as np

        frame = np.zeros((32, 32, 3), dtype=np.uint8)
        packet = Packet.create(
            stream_id="camera:test",
            artifacts={
                "main": Artifact(name="main", data=frame, mime_type="image/raw"),
                "aux": Artifact(name="aux", data=frame, mime_type="image/raw"),
            },
        )
        services = _FakeServices(
            condition={
                "matches": matches,
                "confidence": 0.9,
                "reason": "test",
                "profile_id": "local_qwen3_vl_quality",
                "provider_id": "ollama_local",
                "model": "qwen3.8:27b-mlx",
            }
        )
        runtime = AiConditionFilterRuntime(
            {
                "condition_description": "someone is sitting on the sofa",
                "confidence_threshold": 0.5,
                "evaluation_interval_seconds": 0.0,
                "reuse_last_decision_seconds": 0.0,
            },
            PipelineRuntimeDependencies(services=services),
        )
        return await runtime.process_packet(packet, None)

    assert asyncio.run(scenario(False)) == []
    passed = asyncio.run(scenario(True))
    assert len(passed) == 1
    assert passed[0].payload["ai"]["condition_filter"]["matches"] is True
    assert passed[0].payload["ai"]["condition_filter"]["model"] == "qwen3.8:27b-mlx"


def test_ai_condition_filter_records_confidence_telemetry() -> None:
    async def scenario() -> _TelemetryContext:
        import numpy as np

        frame = np.zeros((32, 32, 3), dtype=np.uint8)
        packet = Packet.create(
            stream_id="camera:test",
            payload={"frame_ts": 1_700_000_123.0},
            artifacts={
                "main": Artifact(name="main", data=frame, mime_type="image/raw"),
                "aux": Artifact(name="aux", data=frame, mime_type="image/raw"),
            },
        )
        services = _FakeServices(
            condition={
                "matches": True,
                "confidence": 0.73,
                "reason": "test",
                "profile_id": "local_qwen3_vl_quality",
            }
        )
        runtime = AiConditionFilterRuntime(
            {
                "condition_description": "someone is sitting on the sofa",
                "confidence_threshold": 0.5,
                "evaluation_interval_seconds": 0.0,
                "reuse_last_decision_seconds": 0.0,
            },
            PipelineRuntimeDependencies(services=services),
        )
        context = _TelemetryContext()
        await runtime.process_packet(packet, context)
        return context

    context = asyncio.run(scenario())
    assert context.samples == [
        ("ai.condition_filter.confidence", pytest.approx(0.73), pytest.approx(1_700_000_123.0))
    ]


def test_ai_condition_filter_skips_when_concurrency_is_full() -> None:
    async def scenario() -> tuple[_ConditionRunContext, _BlockingConditionServices]:
        services = _BlockingConditionServices()
        runtime = AiConditionFilterRuntime(
            {
                "profile_id": "primary",
                "condition_description": "someone is sitting on the sofa",
                "evaluation_interval_seconds": 0.0,
                "reuse_last_decision_seconds": 0.0,
                "max_concurrency": 1,
                "concurrency_policy": "skip",
            },
            PipelineRuntimeDependencies(services=services),
        )
        context = _ConditionRunContext()
        await context.put(_image_packet())
        task = asyncio.create_task(runtime.run(context))
        await asyncio.wait_for(services.primary_started.wait(), timeout=1.0)

        await context.put(_image_packet())
        await _wait_until(lambda: context.metrics.dropped_packets == 1)

        context.cancel()
        services.release_primary.set()
        await asyncio.wait_for(task, timeout=1.0)
        return context, services

    context, services = asyncio.run(scenario())
    condition_calls = [
        kwargs
        for service_id, kwargs in services.calls
        if service_id == "ai.infer.evaluate_condition"
    ]
    assert len(condition_calls) == 1
    assert context.metrics.dropped_packets == 1
    assert len(context.emitted) == 1
    assert context.emitted[0].payload["ai"]["condition_filter"]["profile_id"] == "primary"


def test_ai_condition_filter_queues_when_concurrency_is_full() -> None:
    async def scenario() -> tuple[_ConditionRunContext, _BlockingConditionServices]:
        services = _BlockingConditionServices(blocked_primary_calls=1)
        runtime = AiConditionFilterRuntime(
            {
                "profile_id": "primary",
                "condition_description": "someone is sitting on the sofa",
                "evaluation_interval_seconds": 0.0,
                "reuse_last_decision_seconds": 0.0,
                "max_concurrency": 1,
                "concurrency_policy": "queue",
            },
            PipelineRuntimeDependencies(services=services),
        )
        context = _ConditionRunContext()
        await context.put(_image_packet())
        task = asyncio.create_task(runtime.run(context))
        await asyncio.wait_for(services.primary_started.wait(), timeout=1.0)

        await context.put(_image_packet())
        await asyncio.sleep(0.05)
        assert len(services.calls) == 1
        assert context.metrics.dropped_packets == 0

        services.release_primary.set()
        await _wait_until(lambda: len(services.calls) == 2 and len(context.emitted) == 2)
        context.cancel()
        await asyncio.wait_for(task, timeout=1.0)
        return context, services

    context, services = asyncio.run(scenario())
    profiles = [
        kwargs["profile_id"]
        for service_id, kwargs in services.calls
        if service_id == "ai.infer.evaluate_condition"
    ]
    assert profiles == ["primary", "primary"]
    assert context.metrics.dropped_packets == 0
    assert len(context.emitted) == 2


def test_ai_condition_filter_emits_close_after_active_packet() -> None:
    async def scenario() -> _ConditionRunContext:
        services = _BlockingConditionServices(blocked_primary_calls=1)
        runtime = AiConditionFilterRuntime(
            {
                "profile_id": "primary",
                "condition_description": "someone is sitting on the sofa",
                "evaluation_interval_seconds": 0.0,
                "reuse_last_decision_seconds": 0.0,
                "max_concurrency": 1,
                "concurrency_policy": "skip",
            },
            PipelineRuntimeDependencies(services=services),
        )
        context = _ConditionRunContext()
        await context.put(_image_packet())
        task = asyncio.create_task(runtime.run(context))
        await asyncio.wait_for(services.primary_started.wait(), timeout=1.0)

        await context.put(Packet.create(stream_id="camera:test", lifecycle=Lifecycle.CLOSE))
        await asyncio.sleep(0.05)
        assert context.emitted == []

        services.release_primary.set()
        await _wait_until(lambda: len(context.emitted) == 2)
        context.cancel()
        await asyncio.wait_for(task, timeout=1.0)
        return context

    context = asyncio.run(scenario())
    assert [packet.lifecycle for packet in context.emitted] == [Lifecycle.UPDATE, Lifecycle.CLOSE]


def test_ai_condition_filter_uses_profile_fallback_when_concurrency_is_full() -> None:
    async def scenario() -> tuple[_ConditionRunContext, _BlockingConditionServices]:
        services = _BlockingConditionServices(
            settings={
                "profiles": [
                    {"id": "primary", "fallback_profile_ids": ["fallback"]},
                    {"id": "fallback", "fallback_profile_ids": []},
                ]
            }
        )
        runtime = AiConditionFilterRuntime(
            {
                "profile_id": "primary",
                "condition_description": "someone is sitting on the sofa",
                "evaluation_interval_seconds": 0.0,
                "reuse_last_decision_seconds": 0.0,
                "max_concurrency": 1,
                "concurrency_policy": "fallback",
            },
            PipelineRuntimeDependencies(services=services),
        )
        context = _ConditionRunContext()
        await context.put(_image_packet("camera:first"))
        task = asyncio.create_task(runtime.run(context))
        await asyncio.wait_for(services.primary_started.wait(), timeout=1.0)

        await context.put(_image_packet("camera:second"))
        await asyncio.wait_for(services.fallback_started.wait(), timeout=1.0)

        services.release_primary.set()
        await _wait_until(lambda: len(context.emitted) == 2)
        context.cancel()
        await asyncio.wait_for(task, timeout=1.0)
        return context, services

    context, services = asyncio.run(scenario())
    profiles = [
        kwargs["profile_id"]
        for service_id, kwargs in services.calls
        if service_id == "ai.infer.evaluate_condition"
    ]
    assert profiles == ["primary", "fallback"]
    fallback_packets = [
        packet
        for packet in context.emitted
        if packet.payload["ai"]["condition_filter"]["profile_id"] == "fallback"
    ]
    assert len(fallback_packets) == 1
    assert (
        fallback_packets[0].payload["ai"]["condition_filter"]["reason"]
        == "primary_concurrency_full"
    )
    assert context.metrics.dropped_packets == 0


@pytest.mark.parametrize("operation", ["locate_region", "evaluate_condition"])
@pytest.mark.parametrize("first_result", ["error", "low_confidence"])
def test_ai_router_falls_back_between_profiles(monkeypatch: pytest.MonkeyPatch, operation: str, first_result: str) -> None:
    async def scenario():
        class _Provider:
            def __init__(self, model: str) -> None:
                self.model = model

            async def locate_region(self, *, image: Any, description: str) -> RegionDetectionResult:  # noqa: ARG002
                if self.model == "bad-model" and first_result == "error":
                    raise RuntimeError("model failed")
                return RegionDetectionResult(
                    found=True,
                    confidence=0.2 if self.model == "bad-model" else 0.91,
                    bbox01=[0.1, 0.2, 0.7, 0.8],
                    label="target",
                    model=self.model,
                )

            async def evaluate_condition(self, *, image: Any, description: str) -> ConditionEvaluationResult:
                region = await self.locate_region(image=image, description=description)
                return ConditionEvaluationResult(matches=True, confidence=region.confidence, model=self.model)

        def _build_provider(provider, profile):  # noqa: ANN001
            return _Provider(profile.model)

        monkeypatch.setattr("toposync_ext_ai.router.build_provider", _build_provider)
        router = AiRouter(
            config_store=_FakeConfigStore(
                {
                    "default_profile_id": "first",
                    "providers": [
                        {"id": "local", "name": "Local", "kind": "ollama", "host": "http://localhost:11434"},
                    ],
                    "profiles": [
                        {
                            "id": "first",
                            "name": "First",
                            "provider_id": "local",
                            "model": "bad-model",
                            "fallback_profile_ids": ["second"],
                        },
                        {"id": "second", "name": "Second", "provider_id": "local", "model": "good-model"},
                    ],
                    "limits": {
                        "max_concurrency": 1,
                        "requests_per_minute": 1,
                        "requests_per_hour": 10,
                        "requests_per_day": 10,
                    },
                }
            )
        )
        result = await getattr(router, operation)(
            image=b"image",
            description="target",
            min_confidence=0.5,
            fallback_on_low_confidence=True,
        )
        limited = await getattr(router, operation)(image=b"image", description="target")
        return result, limited

    result, limited = asyncio.run(scenario())
    assert getattr(result, "found" if operation == "locate_region" else "matches") is True
    assert result.model == "good-model"
    assert [attempt.ok for attempt in result.attempts] == [first_result != "error", True]
    assert limited.reason == "all_ai_profiles_failed"
    assert [attempt.error for attempt in limited.attempts] == ["minute_limit", "minute_limit"]


@pytest.mark.parametrize("operation", ["locate_region", "evaluate_condition"])
def test_ai_router_blocks_cloud_profiles_without_image_upload_opt_in(monkeypatch: pytest.MonkeyPatch, operation: str) -> None:
    def _build_provider(_provider, _profile):  # noqa: ANN001
        raise AssertionError("cloud provider should not be called")

    monkeypatch.setattr("toposync_ext_ai.router.build_provider", _build_provider)

    async def scenario():
        router = AiRouter(
            config_store=_FakeConfigStore(
                {
                    "default_profile_id": "cloud",
                    "providers": [
                        {
                            "id": "openai",
                            "name": "OpenAI",
                            "kind": "openai",
                            "api_key": "test",
                            "allow_image_upload": False,
                        },
                    ],
                    "profiles": [
                        {"id": "cloud", "name": "Cloud", "provider_id": "openai", "model": "gpt-4o-mini"},
                    ],
                }
            )
        )
        result = await getattr(router, operation)(image=b"image", description="target", min_confidence=0.5)
        missing = await getattr(router, operation)(image=b"image", description="target", profile_id="missing")
        return result, missing

    result, missing = asyncio.run(scenario())
    assert getattr(result, "found" if operation == "locate_region" else "matches") is False
    assert result.reason == "all_ai_profiles_failed"
    assert result.attempts[0].error == "image_upload_not_allowed"
    assert missing.reason == "no_ai_profile_available"
    assert missing.model_fields_set == {"found" if operation == "locate_region" else "matches", "reason"}


def test_ai_router_detects_installed_ollama_model_alias(monkeypatch: pytest.MonkeyPatch) -> None:
    async def _list_models(_self) -> list[dict[str, Any]]:  # noqa: ANN001
        return [{"name": "Qwen3.8 27B MLX"}]

    monkeypatch.setattr("toposync_ext_ai.router.OllamaProvider.list_models", _list_models)

    async def scenario() -> dict[str, Any]:
        router = AiRouter(
            config_store=_FakeConfigStore(
                {
                    "providers": [
                        {"id": "local", "name": "Local", "kind": "ollama", "host": "http://localhost:11434"},
                    ],
                    "profiles": [
                        {
                            "id": "quality",
                            "name": "Quality",
                            "provider_id": "local",
                            "model": "qwen3.8:27b-mlx",
                        },
                    ],
                }
            )
        )
        return await router.test_provider(provider_id="local", profile_id="quality")

    result = asyncio.run(scenario())
    assert result["ok"] is True
    assert result["model_installed"] is True


def test_ai_settings_and_preview_api(tmp_path, monkeypatch: pytest.MonkeyPatch) -> None:  # noqa: ANN001
    class _Provider:
        async def locate_region(self, *, image: Any, description: str) -> RegionDetectionResult:  # noqa: ARG002
            return RegionDetectionResult(
                found=True,
                confidence=0.88,
                bbox01=[0.2, 0.2, 0.8, 0.8],
                label="box",
                model="fake-model",
            )

        async def evaluate_condition(self, *, image: Any, description: str) -> ConditionEvaluationResult:  # noqa: ARG002
            return ConditionEvaluationResult(matches=True, confidence=0.77, reason="yes", model="fake-model")

    monkeypatch.setattr("toposync_ext_ai.router.build_provider", lambda _provider, _profile: _Provider())
    monkeypatch.setenv("TOPOSYNC_DATA_DIR", str(tmp_path / "data"))
    monkeypatch.setenv("TOPOSYNC_NO_FRONTEND", "1")
    monkeypatch.setenv("TOPOSYNC_AUTH_MODE", "bypass")

    with TestClient(create_app()) as client:
        settings = client.get("/api/ai/settings")
        assert settings.status_code == 200
        assert settings.json()["default_profile_id"] == "local_qwen3_vl_quality"

        patched = client.patch("/api/ai/settings", json={"limits": {"max_concurrency": 2}})
        assert patched.status_code == 200
        assert patched.json()["limits"]["max_concurrency"] == 2

        provider_test = client.post(
            "/api/ai/providers/test",
            json={
                "provider": {
                    "id": "openai",
                    "name": "OpenAI",
                    "kind": "openai",
                    "api_key": "",
                    "allow_image_upload": True,
                },
                "model": "gpt-4o-mini",
            },
        )
        assert provider_test.status_code == 200
        assert provider_test.json()["litellm_available"] is True
        assert provider_test.json()["missing_api_key"] is True

        preview = client.post(
            "/api/ai/preview/locate_region",
            json={"image_base64": "aGVsbG8=", "description": "box", "min_confidence": 0.5},
        )
        assert preview.status_code == 200
        assert preview.json()["found"] is True
        assert preview.json()["bbox01"] == pytest.approx([0.2, 0.2, 0.8, 0.8])
        assert len(preview.json()["detections"]) == 1


def test_ai_annotation_preserves_packets_when_concurrency_is_full() -> None:
    async def scenario():
        services = _BlockingConditionServices()
        runtime = AiConditionFilterRuntime(
            {"emit_mode": "annotate", "profile_id": "primary", "condition_description": "visible package",
             "evaluation_interval_seconds": 0, "max_concurrency": 1, "concurrency_policy": "skip"},
            PipelineRuntimeDependencies(services=services))
        context = _ConditionRunContext()
        first = _image_packet("visitor-1")
        first.payload["capture_evidence"] = {"capture_instance": "test", "generation": 0,
                                            "sequence": 1, "published_at": time.time()}
        await context.put(first)
        task = asyncio.create_task(runtime.run(context))
        await asyncio.wait_for(services.primary_started.wait(), timeout=1)
        second = _image_packet("visitor-2")
        await context.put(second)
        await _wait_until(lambda: context.metrics.processed_packets == 2)
        assert context.emitted == []
        services.release_primary.set()
        await _wait_until(lambda: len(context.emitted) == 2)
        assert [packet.packet_id for packet in context.emitted] == [first.packet_id, second.packet_id]
        assert context.emitted[1].payload["ai"]["condition_filter"]["reason"] == "concurrency_full"
        assert context.metrics.dropped_packets == 0
        context.cancel()
        await asyncio.wait_for(task, timeout=1)
    asyncio.run(scenario())


@pytest.mark.parametrize("policy", ["drop", "pass_through", "reuse_last"])
@pytest.mark.parametrize("validity", [0, 10, 12])
def test_filter_failure_does_not_renew_success(monkeypatch, policy, validity):
    from types import SimpleNamespace
    from toposync_ext_ai.pipelines import runtime as module

    async def run():
        now = 100
        monkeypatch.setattr(module, "time", SimpleNamespace(monotonic=lambda: now))
        services = _FakeServices()
        runtime = AiConditionFilterRuntime({
            "failure_policy": policy, "condition_description": "person visible",
            "evaluation_interval_seconds": 10, "reuse_last_decision_seconds": validity,
        }, PipelineRuntimeDependencies(services=services))
        for now in [100, 101, 111, 112, 113, 122, 123, 133]:
            services.condition = ({"matches": True, "confidence": 0.95} if now in {100, 133}
                                  else {"reason": "all_ai_profiles_failed"})
            outputs = await runtime.process_packet(_image_packet(), None)
            if now in {100, 101, 133}:
                assert outputs[0].payload["ai"]["condition_filter"]["status"] == "matched"
            elif policy == "pass_through":
                [packet] = outputs
                result = packet.payload["ai"]["condition_filter"]
                assert result["status"] == "skipped" and result["reason"] == "all_ai_profiles_failed"
                assert not result["matches"] and result["confidence"] == 0
            elif policy == "reuse_last" and 0 < now - 100 <= validity:
                assert outputs[0].payload["ai"]["condition_filter"]["status"] == "reused"
            else:
                assert outputs == []
        assert len(services.calls) == 4

    asyncio.run(run())


@pytest.mark.parametrize("first,second", [(False, True), (True, False), (False, False), (True, True)])
def test_filter_close_depends_on_any_prior_emission(first, second):
    from dataclasses import replace

    async def run():
        services = _FakeServices()
        runtime = AiConditionFilterRuntime({
            "condition_description": "person visible", "evaluation_interval_seconds": 0,
            "reuse_last_decision_seconds": 0,
        }, PipelineRuntimeDependencies(services=services))
        for lifecycle, matches in [(Lifecycle.OPEN, first), (Lifecycle.UPDATE, second)]:
            services.condition = {"matches": matches, "confidence": 0.95}
            outputs = await runtime.process_packet(replace(_image_packet(), lifecycle=lifecycle), None)
            assert bool(outputs) is matches
        close = Packet.create(stream_id="camera:test", lifecycle=Lifecycle.CLOSE)
        outputs = await runtime.process_packet(close, None)
        assert [item.lifecycle for item in outputs] == ([Lifecycle.CLOSE] if first or second else [])
        assert await runtime.process_packet(close, None) == []
        assert not runtime._states and len(services.calls) == 2

    asyncio.run(run())


@pytest.mark.parametrize("failure", ["missing", "exception", "invalid", "unavailable"])
def test_filter_pass_through_failure_also_closes_once(failure):
    async def run():
        class Service:
            async def call(self, *args, **kwargs):
                if failure == "exception":
                    raise TimeoutError("private profile")
                if failure == "invalid":
                    return {"confidence": 9}
                return {"reason": "no_ai_profile_available"}

        runtime = AiConditionFilterRuntime({
            "failure_policy": "pass_through", "condition_description": "person visible",
        }, PipelineRuntimeDependencies(services=Service()))
        packet = Packet.create(stream_id="camera:test") if failure == "missing" else _image_packet()
        [result] = await runtime.process_packet(packet, None)
        annotation = result.payload["ai"]["condition_filter"]
        assert annotation["status"] == "skipped" and not annotation["matches"]
        assert "private profile" not in str(annotation)
        close = Packet.create(stream_id="camera:test", lifecycle=Lifecycle.CLOSE)
        [end] = await runtime.process_packet(close, None)
        assert end.lifecycle == Lifecycle.CLOSE
        assert not await runtime.process_packet(close, None)
        assert not runtime._states

    asyncio.run(run())


@pytest.mark.parametrize("observable,confidence", [(False, 0.99), (True, 0.2)])
def test_filter_reuse_requires_observability_and_confidence(observable, confidence):
    async def run():
        services = _FakeServices(condition={"matches": True, "observable": observable, "confidence": confidence})
        runtime = AiConditionFilterRuntime({
            "failure_policy": "reuse_last", "condition_description": "person visible",
            "confidence_threshold": 0.7, "reuse_last_decision_seconds": 60,
        }, PipelineRuntimeDependencies(services=services))
        assert await runtime.process_packet(_image_packet(), None) == []
        assert await runtime.process_packet(Packet.create(stream_id="camera:test"), None) == []
        assert await runtime.process_packet(Packet.create(stream_id="camera:test", lifecycle=Lifecycle.CLOSE), None) == []

    asyncio.run(run())


def test_filter_late_success_cannot_replace_a_newer_failure(monkeypatch):
    from types import SimpleNamespace
    from toposync_ext_ai.pipelines import runtime as module

    async def run():
        now = 100
        monkeypatch.setattr(module, "time", SimpleNamespace(monotonic=lambda: now))
        started, release = asyncio.Event(), asyncio.Event()

        class Service:
            async def call(self, *args, **kwargs):
                if not started.is_set():
                    started.set()
                    await release.wait()
                    return {"matches": True, "confidence": 1}
                raise TimeoutError("private details")

        runtime = AiConditionFilterRuntime({
            "condition_description": "person visible", "evaluation_interval_seconds": 10,
            "failure_policy": "drop", "max_concurrency": 2,
        }, PipelineRuntimeDependencies(services=Service()))
        context = _ConditionRunContext()
        first = asyncio.create_task(runtime.process_packet(_image_packet(), context))
        await asyncio.wait_for(started.wait(), 1)
        now = 111
        assert await runtime.process_packet(_image_packet(), context) == []
        release.set()
        assert await first == []
        now = 112
        assert await runtime.process_packet(_image_packet(), context) == []
        assert context.metrics.error_count == 1
        close = Packet.create(stream_id="camera:test", lifecycle=Lifecycle.CLOSE)
        assert await runtime.process_packet(close, context) == []
        assert not runtime._states

    asyncio.run(run())
