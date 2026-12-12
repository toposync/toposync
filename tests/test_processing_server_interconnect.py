from __future__ import annotations

import asyncio
import os
import socket
import threading
import time
from contextlib import asynccontextmanager
from dataclasses import replace
from pathlib import Path
from typing import Any

import httpx
from fastapi import FastAPI
from pydantic import BaseModel, ConfigDict, Field
import pytest
import uvicorn

from toposync.processing_server import create_app as create_processing_app
from toposync.runtime.config_store import ConfigStore, Pipeline, ProcessingServer, UserDataPaths
from toposync.runtime.notifications import NotificationsRuntime
from toposync.runtime.pipelines import (
    Lifecycle,
    OperatorRegistry,
    Packet,
    PipelineGraphCompiler,
    PipelineRuntimeDependencies,
    SinkRuntime,
    SourceOperatorRuntime,
    TransformOperatorRuntime,
    register_builtin_operators,
)
from toposync.runtime.pipelines.templates import build_pipeline_graph_v2
from toposync.runtime.pipelines.stats import PipelineStatsStore
from toposync.runtime.pipelines.telemetry import PipelineTelemetryStore
from toposync.runtime.pipelines.distributed.orchestrator import PipelinesOrchestrator
from toposync.runtime.pipelines.distributed.transport import HttpProcessingTransport
from toposync.runtime.pipelines.distributed import processing_server as processing_module


_PROCESSING_TEST_METRIC_ID = "test.processing.score"


def test_ai_inventory_is_checked_by_the_worker_over_http_without_configuration_changes(tmp_path, monkeypatch):
    from types import SimpleNamespace
    import toposync.extensions.manager as extension_manager
    from toposync_ext_ai.plugin import AiExtension
    from toposync_ext_ai.pipelines import register_ai_pipeline_operators

    monkeypatch.setenv("TOPOSYNC_DATA_DIR", str(tmp_path / "worker"))
    monkeypatch.setenv("TOPOSYNC_PROCESSING_USERNAME", "fixture")
    monkeypatch.setenv("TOPOSYNC_PROCESSING_PASSWORD", "fixture-password")
    monkeypatch.setenv("TOPOSYNC_ROLE", "processing")
    monkeypatch.setattr(extension_manager, "_iter_entry_points", lambda _group: [
        SimpleNamespace(name="ai", value="toposync_ext_ai.plugin:AiExtension", load=lambda: AiExtension)
    ])
    calls = []

    async def list_models(provider):
        calls.append(threading.current_thread().name)
        assert calls[-1] == "test-toposync-processing-server", "The origin must not query the provider"
        assert provider._provider.host == "http://worker-provider.invalid:11434"
        return [{"name": "worker-model"}]

    def must_not_infer(*_args, **_kwargs):
        pytest.fail("Inventory validation must not construct an inference provider")

    monkeypatch.setattr("toposync_ext_ai.router.OllamaProvider.list_models", list_models)
    monkeypatch.setattr("toposync_ext_ai.router.build_provider", must_not_infer)
    app = create_processing_app()
    server = _LiveProcessingServer(app)
    server.start()
    try:
        assert "ai.infer.locate_region" in app.state.services._services
        assert "ai.infer.evaluate_condition" in app.state.services._services
        assert not any(route.path.startswith(("/api/ai/history/", "/api/ai/assistant/")) for route in app.routes)
        config_path = app.state.config_store.paths.config_path
        before = config_path.read_bytes()
        registry = OperatorRegistry()
        register_ai_pipeline_operators(registry)
        diagnostics = registry.collect_diagnostics("ai.smart_crop", {
            "profile_id": "selected", "target_description": "Observe an object",
        }, {
            "processing_server_id": "worker", "check_runtime_prerequisites": True,
            "processing_server": {"url": server.base_url, "username": "fixture", "password": "fixture-password"},
            "extension_settings": {"com.toposync.ai": {
                "providers": [{"id": "worker-provider", "host": "http://worker-provider.invalid:11434"}],
                "profiles": [{"id": "selected", "provider_id": "worker-provider", "model": "worker-model"}],
            }},
        })
        assert [item.code for item in diagnostics] == ["ai_model_inventory_checked"]
        assert calls == ["test-toposync-processing-server"]
        assert config_path.read_bytes() == before, "Checking a proposed provider must not persist its settings"
    finally:
        server.stop()
    assert server._thread is not None and not server._thread.is_alive()


def test_http_open_subscription_rotates_epoch_without_frames_and_rejects_old_ack(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Real routes/HTTP, minimal runtime lifecycle; no extensions or model inference."""
    monkeypatch.setenv("TOPOSYNC_DATA_DIR", str(tmp_path / "processing-data"))
    monkeypatch.delenv("TOPOSYNC_PROCESSING_USERNAME", raising=False)
    monkeypatch.delenv("TOPOSYNC_PROCESSING_PASSWORD", raising=False)
    owners = []
    constructor = processing_module.ProcessingServerRuntime

    def capture_runtime(**arguments):
        owner = constructor(**arguments)
        owners.append(owner)
        return owner

    monkeypatch.setattr(processing_module, "ProcessingServerRuntime", capture_runtime)
    app = processing_module.create_processing_app()
    owner = owners[0]

    @asynccontextmanager
    async def minimal_lifespan(_app):
        owner.start()
        try:
            yield
        finally:
            await owner.stop()

    app.router.lifespan_context = minimal_lifespan
    live_server = _LiveProcessingServer(app)
    live_server.start()

    async def on_server(operation):
        return await asyncio.wrap_future(asyncio.run_coroutine_threadsafe(operation, owner._loop))

    async def publish(label):
        owner._publish_processing_event({"sample": label})

    async def snapshot():
        return owner.status()

    async def scenario():
        transport = HttpProcessingTransport(base_url=live_server.base_url, timeout_s=2)
        stream = transport.stream_events()
        try:
            first_ready = await asyncio.wait_for(anext(stream), 2)
            assert first_ready["event_type"] == "processing_ready"
            first_epoch = first_ready["event_epoch"]
            await on_server(publish("before-reconfiguration"))
            first = await asyncio.wait_for(anext(stream), 2)
            assert first["event_id"] == 1 and first["event_epoch"] == first_epoch
            await transport.ack(1, event_epoch=first_epoch)
            await transport.push_config({"pipelines": []})
            # No packet has been published since the configuration changed.
            second_ready = await asyncio.wait_for(anext(stream), 2)
            assert second_ready["event_type"] == "processing_ready"
            second_epoch = second_ready["event_epoch"]
            assert second_epoch and second_epoch != first_epoch
            state = await on_server(snapshot())
            assert not state["active"] and state["last_event_id"] == 0
            await on_server(publish("after-reconfiguration"))
            second = await asyncio.wait_for(anext(stream), 2)
            assert second["sample"] == "after-reconfiguration"
            assert second["event_id"] == 1 and second["event_epoch"] == second_epoch
            await transport.ack(100, event_epoch=first_epoch)
            state = await on_server(snapshot())
            assert state["last_acked_event_id"] == 0 and state["replay_events"] == 1
            await stream.aclose()
            stream = transport.stream_events(last_event_id=100, event_epoch=first_epoch)
            assert (await asyncio.wait_for(anext(stream), 2))["event_epoch"] == second_epoch
            replayed = await asyncio.wait_for(anext(stream), 2)
            assert replayed == second
            await transport.ack(1, event_epoch=second_epoch)
            state = await on_server(snapshot())
            assert state["last_acked_event_id"] == 1 and state["replay_events"] == 0
        finally:
            await stream.aclose()
            await transport.close()

    try:
        asyncio.run(scenario())
    finally:
        live_server.stop()
    assert not live_server._thread.is_alive()
    assert not owner.broadcaster._subscribers
    assert live_server._socket is None


class _LiveProcessingServer:
    def __init__(self, app: FastAPI) -> None:
        self._app = app
        self._server: uvicorn.Server | None = None
        self._thread: threading.Thread | None = None
        self._socket: socket.socket | None = None
        self._error: BaseException | None = None
        self.port = 0

    @property
    def base_url(self) -> str:
        return f"http://127.0.0.1:{self.port}"

    def start(self) -> None:
        sock = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
        sock.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
        sock.bind(("127.0.0.1", 0))
        sock.listen(128)
        self.port = int(sock.getsockname()[1])
        self._socket = sock

        config = uvicorn.Config(
            self._app,
            lifespan="on",
            loop="asyncio",
            log_level="warning",
            access_log=False,
        )
        self._server = uvicorn.Server(config)
        self._thread = threading.Thread(
            target=self._run,
            name="test-toposync-processing-server",
            daemon=True,
        )
        self._thread.start()

        deadline = time.monotonic() + 10.0
        while time.monotonic() < deadline:
            if self._error is not None:
                raise RuntimeError("Processing server failed to start") from self._error
            if self._server.started:
                return
            if self._thread is not None and not self._thread.is_alive():
                break
            time.sleep(0.02)

        self.stop()
        if self._error is not None:
            raise RuntimeError("Processing server failed to start") from self._error
        raise RuntimeError("Processing server did not start in time")

    def stop(self) -> None:
        if self._server is not None:
            self._server.should_exit = True
        if self._thread is not None:
            self._thread.join(timeout=5.0)
            if self._thread.is_alive() and self._server is not None:
                self._server.force_exit = True
                self._thread.join(timeout=2.0)
        if self._socket is not None:
            try:
                self._socket.close()
            except OSError:
                pass
            self._socket = None

    def _run(self) -> None:
        assert self._server is not None
        assert self._socket is not None
        try:
            asyncio.run(self._server.serve(sockets=[self._socket]))
        except BaseException as exc:  # noqa: BLE001
            self._error = exc


class _FiniteSourceConfig(BaseModel):
    model_config = ConfigDict(extra="forbid")
    stream_id: str = "processing:probe"
    packets: int = Field(default=4, ge=1, le=20)
    interval_ms: int = Field(default=10, ge=0, le=1000)


class _ProcessingWorkConfig(BaseModel):
    model_config = ConfigDict(extra="forbid")
    matrix_size: int = Field(default=24, ge=2, le=96)


class _OriginCollectConfig(BaseModel):
    model_config = ConfigDict(extra="forbid")
    expected_packets: int = Field(default=4, ge=1, le=100)


class _SettingsGateSourceConfig(BaseModel):
    model_config = ConfigDict(extra="forbid")
    extension_id: str = "test.sync"
    key: str = "ready"
    value: str = "yes"


class _FiniteSourceRuntime(SourceOperatorRuntime):
    def __init__(self, config: dict[str, Any], counters: dict[str, Any], side: str) -> None:
        parsed = _FiniteSourceConfig.model_validate(config)
        self._stream_id = parsed.stream_id
        self._packets = int(parsed.packets)
        self._interval_s = float(parsed.interval_ms) / 1000.0
        self._sequence = 0
        self._next_tick = time.monotonic()
        self._counters = counters
        self._side = side

    async def produce(self, context) -> Packet | None:  # noqa: ANN001
        if self._sequence >= self._packets:
            return None
        now = time.monotonic()
        if now < self._next_tick:
            await context.sleep(self._next_tick - now)
        self._next_tick = max(self._next_tick + self._interval_s, time.monotonic())

        sequence = self._sequence
        self._sequence += 1
        self._counters["source_packets"] = int(self._counters.get("source_packets", 0)) + 1
        return Packet.create(
            stream_id=self._stream_id,
            lifecycle=Lifecycle.UPDATE,
            payload={"sequence": sequence, "source_side": self._side},
            metadata={"source_side": self._side},
        )


class _ProcessingWorkRuntime(TransformOperatorRuntime):
    def __init__(self, config: dict[str, Any], counters: dict[str, Any], side: str) -> None:
        parsed = _ProcessingWorkConfig.model_validate(config)
        self._matrix_size = int(parsed.matrix_size)
        self._counters = counters
        self._side = side

    async def process_packet(self, packet: Packet, context) -> list[Packet]:  # noqa: ANN001
        result = await context.run_blocking(_run_best_available_workload, self._matrix_size)
        sequence = int(packet.payload.get("sequence", 0) or 0)
        context.observe_telemetry_numeric(
            _PROCESSING_TEST_METRIC_ID,
            min(1.0, 0.25 + (float(sequence) * 0.1)),
            now_s=time.time(),
        )

        self._counters["processing_work_calls"] = (
            int(self._counters.get("processing_work_calls", 0)) + 1
        )
        engine_key = f"{result.get('engine')}:{result.get('device')}"
        engines = self._counters.setdefault("engines", {})
        engines[engine_key] = int(engines.get(engine_key, 0)) + 1

        payload = dict(packet.payload)
        payload["processing_probe"] = {
            **result,
            "side": self._side,
            "pid": os.getpid(),
            "pipeline_name": str(getattr(context, "pipeline_name", "") or ""),
            "node_id": str(getattr(context, "node_id", "") or ""),
            "sequence": int(packet.payload.get("sequence", -1)),
        }
        metadata = dict(packet.metadata)
        metadata["processing_probe_side"] = self._side
        return [replace(packet, payload=payload, metadata=metadata)]


class _OriginCollectRuntime(SinkRuntime):
    def __init__(
        self,
        config: dict[str, Any],
        counters: dict[str, Any],
        done_event: asyncio.Event | None,
        side: str,
    ) -> None:
        parsed = _OriginCollectConfig.model_validate(config)
        self._expected_packets = int(parsed.expected_packets)
        self._counters = counters
        self._done_event = done_event
        self._side = side

    async def process_packet(self, packet: Packet, context) -> list[Packet]:  # noqa: ANN001, ARG002
        probe = packet.payload.get("processing_probe")
        collected = self._counters.setdefault("collected", [])
        collected.append(
            {
                "sequence": int(packet.payload.get("sequence", -1)),
                "stream_id": packet.stream_id,
                "origin_side": self._side,
                "probe": dict(probe) if isinstance(probe, dict) else {},
            }
        )
        self._counters["origin_packets"] = int(self._counters.get("origin_packets", 0)) + 1
        if self._done_event is not None and len(collected) >= self._expected_packets:
            self._done_event.set()
        return []


class _SettingsGateSourceRuntime(SourceOperatorRuntime):
    def __init__(
        self,
        config: dict[str, Any],
        dependencies: PipelineRuntimeDependencies,
        counters: dict[str, Any],
    ) -> None:
        parsed = _SettingsGateSourceConfig.model_validate(config)
        self._extension_id = parsed.extension_id
        self._key = parsed.key
        self._value = parsed.value
        self._dependencies = dependencies
        self._counters = counters
        self._emitted = False

    async def produce(self, context) -> Packet | None:  # noqa: ANN001
        if self._emitted:
            return None
        store = self._dependencies.config_store
        if not isinstance(store, ConfigStore):
            self._counters["last_error"] = "missing_config_store"
            await context.sleep(0.02)
            return None

        settings = await store.get_settings()
        ext = dict(settings.extensions.get(self._extension_id) or {})
        self._counters["last_seen_settings"] = ext
        if str(ext.get(self._key) or "") != self._value:
            await context.sleep(0.02)
            return None

        self._emitted = True
        self._counters["settings_gate_packets"] = (
            int(self._counters.get("settings_gate_packets", 0)) + 1
        )
        return Packet.create(
            stream_id="processing:settings",
            lifecycle=Lifecycle.UPDATE,
            payload={"settings": ext},
            metadata={"settings_gate_side": "processing-server"},
        )


def _run_best_available_workload(matrix_size: int) -> dict[str, Any]:
    size = int(matrix_size)
    torch_error = ""
    try:
        import torch  # type: ignore

        cuda_available = bool(torch.cuda.is_available())
        device = "cuda" if cuda_available else "cpu"
        tensor = torch.arange(size * size, dtype=torch.float32, device=device).reshape(size, size)
        product = torch.mm(tensor, tensor.transpose(0, 1))
        checksum = float(product.mean().detach().cpu().item())
        if device == "cuda":
            torch.cuda.synchronize()
        return {
            "engine": "torch",
            "device": device,
            "cuda_available": cuda_available,
            "checksum": round(checksum, 4),
        }
    except Exception as exc:  # noqa: BLE001
        torch_error = f"{type(exc).__name__}: {exc}"[:160]

    numpy_error = ""
    try:
        import numpy as np  # type: ignore

        values = np.arange(size * size, dtype=np.float32).reshape(size, size)
        product = values @ values.T
        return {
            "engine": "numpy",
            "device": "cpu",
            "cuda_available": False,
            "checksum": round(float(product.mean()), 4),
            "torch_error": torch_error,
        }
    except Exception as exc:  # noqa: BLE001
        numpy_error = f"{type(exc).__name__}: {exc}"[:160]

    values = [float(i) for i in range(size * size)]
    checksum = 0.0
    for row in range(size):
        row_start = row * size
        checksum += sum(values[row_start + col] * float(col + 1) for col in range(size))
    return {
        "engine": "python",
        "device": "cpu",
        "cuda_available": False,
        "checksum": round(checksum, 4),
        "torch_error": torch_error,
        "numpy_error": numpy_error,
    }


def _register_probe_operators(
    registry: OperatorRegistry,
    *,
    counters: dict[str, Any],
    side: str,
    done_event: asyncio.Event | None = None,
) -> None:
    registry.register_operator(
        operator_id="test.processing_finite_source",
        config_model=_FiniteSourceConfig,
        inputs=[],
        outputs=[{"name": "out"}],
        capabilities=["source", "test"],
        defaults=_FiniteSourceConfig().model_dump(),
        share_strategy="never",
        owner="test",
        runtime_factory=lambda config, _deps: _FiniteSourceRuntime(config, counters, side),
    )
    registry.register_operator(
        operator_id="test.processing_workload",
        config_model=_ProcessingWorkConfig,
        inputs=[{"name": "in", "required": True}],
        outputs=[{"name": "out"}],
        capabilities=["heavy_compute", "test"],
        defaults=_ProcessingWorkConfig().model_dump(),
        execution_mode="thread_pool",
        max_concurrency=1,
        share_strategy="never",
        owner="test",
        runtime_factory=lambda config, _deps: _ProcessingWorkRuntime(config, counters, side),
    )
    registry.register_operator(
        operator_id="test.origin_collect",
        config_model=_OriginCollectConfig,
        inputs=[{"name": "in", "required": True}],
        outputs=[],
        capabilities=["origin_only", "sink", "test"],
        defaults=_OriginCollectConfig().model_dump(),
        share_strategy="never",
        owner="test",
        runtime_factory=lambda config, _deps: _OriginCollectRuntime(
            config,
            counters,
            done_event,
            side,
        ),
    )


def _register_settings_gate_operator(
    registry: OperatorRegistry,
    *,
    counters: dict[str, Any],
) -> None:
    registry.register_operator(
        operator_id="test.settings_gate_source",
        config_model=_SettingsGateSourceConfig,
        inputs=[],
        outputs=[{"name": "out"}],
        capabilities=["source", "test"],
        defaults=_SettingsGateSourceConfig().model_dump(),
        share_strategy="never",
        owner="test",
        runtime_factory=lambda config, deps: _SettingsGateSourceRuntime(
            config,
            deps,
            counters,
        ),
    )


def _current_probe_graph(graph: dict[str, Any], *, name: str) -> dict[str, Any]:
    # Atualizar só o envelope das fixtures; operadores e assertions permanecem iguais.
    return build_pipeline_graph_v2(
        graph_uid=name, **{key: value for key, value in graph.items() if key != "schema_version"}
    )


def _processing_probe_graph(*, expected_packets: int) -> dict[str, Any]:
    return {
        "schema_version": 1,
        "nodes": [
            {
                "id": "source",
                "operator": "test.processing_finite_source",
                "config": {
                    "stream_id": "processing:probe",
                    "packets": expected_packets,
                    "interval_ms": 10,
                },
            },
            {
                "id": "workload",
                "operator": "test.processing_workload",
                "config": {"matrix_size": 24},
            },
            {
                "id": "collect",
                "operator": "test.origin_collect",
                "config": {"expected_packets": expected_packets},
            },
        ],
        "edges": [
            {
                "from": {"node": "source", "port": "out"},
                "to": {"node": "workload", "port": "in"},
                "maxsize": 16,
                "drop_policy": "drop_oldest",
            },
            {
                "from": {"node": "workload", "port": "out"},
                "to": {"node": "collect", "port": "in"},
                "maxsize": 16,
                "drop_policy": "drop_oldest",
            },
        ],
    }


def _settings_sync_probe_graph() -> dict[str, Any]:
    return {
        "schema_version": 1,
        "nodes": [
            {
                "id": "settings",
                "operator": "test.settings_gate_source",
                "config": {"extension_id": "test.sync", "key": "ready", "value": "yes"},
            },
            {
                "id": "collect",
                "operator": "test.origin_collect",
                "config": {"expected_packets": 1},
            },
        ],
        "edges": [
            {
                "from": {"node": "settings", "port": "out"},
                "to": {"node": "collect", "port": "in"},
                "maxsize": 4,
                "drop_policy": "drop_oldest",
            },
        ],
    }


async def _wait_for_processing_ack(
    *,
    base_url: str,
    expected_events: int,
    timeout_s: float = 5.0,
) -> dict[str, Any]:
    transport = HttpProcessingTransport(base_url=base_url, timeout_s=2.0)
    deadline = time.monotonic() + timeout_s
    last_status: dict[str, Any] = {}
    try:
        while time.monotonic() < deadline:
            last_status = await transport.status()
            if int(last_status.get("last_acked_event_id") or 0) >= expected_events:
                return last_status
            await asyncio.sleep(0.05)
        return last_status
    finally:
        await transport.close()


async def _wait_for_origin_metrics(
    *,
    stats_store: PipelineStatsStore,
    telemetry_store: PipelineTelemetryStore,
    pipeline_name: str,
    expected_packets: int,
    timeout_s: float = 5.0,
) -> tuple[dict[str, Any], dict[str, Any]]:
    deadline = time.monotonic() + timeout_s
    last_stats: dict[str, Any] = {}
    last_numeric: dict[str, Any] | None = None
    while time.monotonic() < deadline:
        last_stats = stats_store.snapshot(
            pipeline_name,
            node_ids={"source", "workload", "collect"},
        )
        numeric = telemetry_store.snapshot_numeric_metric(
            pipeline_name,
            "workload",
            _PROCESSING_TEST_METRIC_ID,
        )
        if isinstance(numeric, dict):
            last_numeric = numeric
        node_outputs = last_stats.get("node_outputs")
        if (
            isinstance(node_outputs, dict)
            and int(node_outputs.get("source") or 0) >= expected_packets
            and int(node_outputs.get("workload") or 0) >= expected_packets
            and int(node_outputs.get("collect") or 0) >= expected_packets
            and isinstance(numeric, dict)
            and int(numeric.get("total_count") or 0) >= expected_packets
        ):
            return last_stats, numeric
        await asyncio.sleep(0.05)
    raise AssertionError(
        f"origin metrics did not arrive in time stats={last_stats!r} numeric={last_numeric!r}"
    )


def test_processing_server_http_interconnect_executes_remote_workload(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    expected_packets = 4
    processing_counters: dict[str, Any] = {}

    monkeypatch.setenv("TOPOSYNC_DATA_DIR", str(tmp_path / "processing-data"))
    monkeypatch.setenv("TOPOSYNC_PROCESSING_OBSERVABILITY_FLUSH_INTERVAL_MS", "20")
    monkeypatch.setenv("TOPOSYNC_PROCESSING_OBSERVABILITY_BATCH_SIZE", "4")
    monkeypatch.delenv("TOPOSYNC_PROCESSING_USERNAME", raising=False)
    monkeypatch.delenv("TOPOSYNC_PROCESSING_PASSWORD", raising=False)

    processing_app = create_processing_app()
    live_server = _LiveProcessingServer(processing_app)
    live_server.start()
    try:
        processing_registry: OperatorRegistry = processing_app.state.pipeline_operator_registry
        _register_probe_operators(
            processing_registry,
            counters=processing_counters,
            side="processing-server",
        )

        async def scenario() -> None:
            origin_counters: dict[str, Any] = {}
            done_event = asyncio.Event()

            origin_registry = OperatorRegistry()
            register_builtin_operators(origin_registry)
            _register_probe_operators(
                origin_registry,
                counters=origin_counters,
                side="origin-main",
                done_event=done_event,
            )

            paths = UserDataPaths(
                data_dir=tmp_path / "origin-data",
                config_path=tmp_path / "origin-data" / "config.json",
                files_dir=tmp_path / "origin-data" / "files",
            )
            config_store = ConfigStore(paths=paths)
            await config_store.upsert_processing_server(
                ProcessingServer(
                    id="edge_gpu",
                    name="Edge GPU",
                    kind="http",
                    url=live_server.base_url,
                )
            )
            await config_store.create_pipeline(
                Pipeline(
                    name="processing_server_probe",
                    processing_server_id="edge_gpu",
                    graph=_current_probe_graph(_processing_probe_graph(expected_packets=expected_packets), name="processing_probe"),
                )
            )

            notifications = NotificationsRuntime(data_dir=tmp_path / "origin-notifications")
            stats_store = PipelineStatsStore(window_seconds=24 * 60 * 60, bucket_seconds=60)
            telemetry_store = PipelineTelemetryStore(
                metric_specs=[],
                max_numeric_series=64,
                max_image_markers_per_pipeline=64,
                max_image_pipelines=8,
            )
            orchestrator = PipelinesOrchestrator(
                config_store=config_store,
                operator_registry=origin_registry,
                compiler=PipelineGraphCompiler(origin_registry),
                notifications=notifications,
                files_dir=paths.files_dir,
                poll_interval_s=999.0,
                runtime_dependencies=PipelineRuntimeDependencies(
                    pipeline_stats_store=stats_store,
                    pipeline_telemetry_store=telemetry_store,
                ),
            )

            try:
                await orchestrator._reconcile()
                await asyncio.wait_for(done_event.wait(), timeout=8.0)

                status = await _wait_for_processing_ack(
                    base_url=live_server.base_url,
                    expected_events=expected_packets,
                )

                assert status.get("active") is True
                assert "processing_server_probe" in status.get("pipelines", [])
                assert int(status.get("last_event_id") or 0) >= expected_packets
                assert int(status.get("last_acked_event_id") or 0) >= expected_packets
                metrics_stats, metrics_numeric = await _wait_for_origin_metrics(
                    stats_store=stats_store,
                    telemetry_store=telemetry_store,
                    pipeline_name="processing_server_probe",
                    expected_packets=expected_packets,
                )

                assert int(processing_counters.get("source_packets", 0)) == expected_packets
                assert int(processing_counters.get("processing_work_calls", 0)) == expected_packets
                assert int(origin_counters.get("source_packets", 0)) == 0
                assert int(origin_counters.get("processing_work_calls", 0)) == 0
                assert metrics_stats["node_outputs"]["source"] == expected_packets
                assert metrics_stats["node_outputs"]["workload"] == expected_packets
                assert metrics_stats["node_outputs"]["collect"] == expected_packets
                assert int(metrics_numeric["total_count"]) == expected_packets

                collected = origin_counters.get("collected")
                assert isinstance(collected, list)
                assert len(collected) >= expected_packets
                for item in collected[:expected_packets]:
                    probe = item.get("probe")
                    assert isinstance(probe, dict)
                    assert probe.get("side") == "processing-server"
                    assert probe.get("device") in {"cpu", "cuda"}
                    assert probe.get("engine") in {"torch", "numpy", "python"}
                    assert float(probe.get("checksum") or 0.0) > 0.0

                assert processing_counters.get("engines")

                async with httpx.AsyncClient(trust_env=False) as client:
                    rejected = await client.post(
                        f"{live_server.base_url}/api/processing/config/release",
                        json={"stream_instance_id": "superseded-instance"},
                    )
                    assert rejected.status_code == 409
                    assert (await client.get(f"{live_server.base_url}/api/processing/status")).json()["active"]

                current = await config_store.get_pipeline("processing_server_probe")
                assert current is not None
                await config_store.replace_pipeline(current.name, current.model_copy(update={"enabled": False}))
                await orchestrator._reconcile()
                transport = HttpProcessingTransport(base_url=live_server.base_url)
                try:
                    stopped = await transport.status()
                    assert stopped["active"] is False
                    assert stopped["pipelines"] == []
                finally:
                    await transport.close()
            finally:
                await orchestrator.stop()

        asyncio.run(scenario())
    finally:
        live_server.stop()


def test_processing_server_syncs_settings_updates_to_running_remote_pipeline(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from types import SimpleNamespace
    from unittest.mock import AsyncMock

    from toposync.extensions.manifest import ExtensionManifest

    class SyncExtension:
        def manifest(self):
            return ExtensionManifest(id="test.sync", name="Sync", version="1.0")

    monkeypatch.setattr("toposync.extensions.manager._iter_entry_points", lambda _: [
        SimpleNamespace(name="sync", value="tests:SyncExtension", load=lambda: SyncExtension)
    ])
    # System and camera discovery are independent of configuration synchronization.
    monkeypatch.setattr(processing_module, "collect_processing_server_diagnostics", AsyncMock(return_value={}))
    processing_counters: dict[str, Any] = {}

    monkeypatch.setenv("TOPOSYNC_DATA_DIR", str(tmp_path / "processing-data"))
    monkeypatch.delenv("TOPOSYNC_PROCESSING_USERNAME", raising=False)
    monkeypatch.delenv("TOPOSYNC_PROCESSING_PASSWORD", raising=False)

    processing_app = create_processing_app()
    live_server = _LiveProcessingServer(processing_app)
    live_server.start()
    try:
        processing_registry: OperatorRegistry = processing_app.state.pipeline_operator_registry
        _register_settings_gate_operator(
            processing_registry,
            counters=processing_counters,
        )
        _register_probe_operators(
            processing_registry,
            counters={},
            side="processing-server",
        )

        async def scenario() -> None:
            origin_counters: dict[str, Any] = {}
            done_event = asyncio.Event()

            origin_registry = OperatorRegistry()
            register_builtin_operators(origin_registry)
            _register_settings_gate_operator(origin_registry, counters={})
            _register_probe_operators(
                origin_registry,
                counters=origin_counters,
                side="origin-main",
                done_event=done_event,
            )

            paths = UserDataPaths(
                data_dir=tmp_path / "origin-data",
                config_path=tmp_path / "origin-data" / "config.json",
                files_dir=tmp_path / "origin-data" / "files",
            )
            config_store = ConfigStore(paths=paths)
            await config_store.upsert_processing_server(
                ProcessingServer(
                    id="edge_gpu",
                    name="Edge GPU",
                    kind="http",
                    url=live_server.base_url,
                )
            )
            await config_store.create_pipeline(
                Pipeline(
                    name="processing_settings_sync",
                    processing_server_id="edge_gpu",
                    graph=_current_probe_graph(_settings_sync_probe_graph(), name="settings_sync_probe"),
                )
            )

            notifications = NotificationsRuntime(data_dir=tmp_path / "origin-notifications")
            orchestrator = PipelinesOrchestrator(
                can_share_settings=lambda identifier: identifier == "test.sync",
                shareable_extension_ids=lambda: {"test.sync"},
                config_store=config_store,
                operator_registry=origin_registry,
                compiler=PipelineGraphCompiler(origin_registry),
                notifications=notifications,
                files_dir=paths.files_dir,
                poll_interval_s=999.0,
                runtime_dependencies=PipelineRuntimeDependencies(),
            )

            try:
                await orchestrator._reconcile()
                await asyncio.sleep(0.2)

                assert int(processing_counters.get("settings_gate_packets", 0)) == 0

                await config_store.patch_extension_settings(
                    "test.sync",
                    {"ready": "yes", "camera_id": "frente"},
                )
                await orchestrator._reconcile()
                await asyncio.wait_for(done_event.wait(), timeout=8.0)

                assert processing_counters.get("last_seen_settings") == {
                    "ready": "yes",
                    "camera_id": "frente",
                }
                assert int(processing_counters.get("settings_gate_packets", 0)) == 1
                assert int(origin_counters.get("origin_packets", 0)) == 1

                remote_transport = HttpProcessingTransport(
                    base_url=live_server.base_url,
                    timeout_s=2.0,
                )
                try:
                    await remote_transport.push_config({"pipelines": []})
                    cleared_status = await remote_transport.status()
                    assert cleared_status.get("active") is False
                    assert "managed_extension_settings_v1" in cleared_status["transport_capabilities"]

                    await orchestrator._reconcile()
                    restored_status = await remote_transport.status()
                    assert restored_status.get("active") is True
                    assert "processing_settings_sync" in restored_status.get("pipelines", [])
                finally:
                    await remote_transport.close()
            finally:
                await orchestrator.stop()

        asyncio.run(scenario())
    finally:
        live_server.stop()
