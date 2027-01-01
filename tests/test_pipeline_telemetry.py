from __future__ import annotations

from toposync.runtime.pipelines.templates import build_pipeline_graph_v2

import asyncio
from typing import Any

import pytest
from pydantic import BaseModel, ConfigDict, Field

from toposync.runtime.config_store import Pipeline
from toposync.runtime.pipelines import (
    Lifecycle,
    OperatorRegistry,
    Packet,
    PipelineGraphCompiler,
    PipelineRuntime,
    PipelineRuntimeDependencies,
    SinkRuntime,
    SourceOperatorRuntime,
    TransformOperatorRuntime,
    register_builtin_operators,
)
from toposync.runtime.pipelines.observability import RECORD_TELEMETRY_NUMERIC
from toposync.runtime.pipelines.telemetry import (
    NumericMetricSpec,
    PipelineTelemetryStore,
    create_default_pipeline_telemetry_store,
)


class _TelemetrySourceConfig(BaseModel):
    model_config = ConfigDict(extra="forbid")
    frames: int = Field(default=6, ge=1, le=512)


def test_optional_metric_registration_preserves_existing_histogram():
    store = PipelineTelemetryStore(metric_specs=[NumericMetricSpec(
        metric_id="example.temperature", histogram_min=-20, histogram_max=100, histogram_bins=12,
    )])
    store.register_metric(NumericMetricSpec(metric_id="example.temperature"), if_missing=True)
    store.observe_numeric("pipeline", "node", "example.temperature", 40, now_s=100)
    snapshot = store.snapshot_numeric_metric("pipeline", "node", "example.temperature", now_s=100)
    assert (snapshot["histogram_min"], snapshot["histogram_max"]) == (-20, 100)
    assert len(snapshot["histogram_bins"]) == 12


def test_operator_metrics_use_configured_window_without_replacing_sampling(monkeypatch):
    monkeypatch.setenv("TOPOSYNC_TELEMETRY_ENABLED", "true")
    monkeypatch.setenv("TOPOSYNC_TELEMETRY_WINDOW_SECONDS", "3600")
    monkeypatch.setenv("TOPOSYNC_TELEMETRY_BUCKET_SECONDS", "5")
    monkeypatch.setenv("TOPOSYNC_TELEMETRY_VISION_SAMPLE_INTERVAL_S", "1")
    store = create_default_pipeline_telemetry_store()
    registry = OperatorRegistry()
    registry.register_operator(operator_id="example.analysis", telemetry_metrics=[
        {"id": "example.elapsed", "label": "Duration", "unit": "ms", "maximum": 128},
        {"id": "vision.confidence", "label": "Confidence"},
    ])
    store.register_operator_metrics(registry)
    assert store.observe_numeric("pipe", "node", "vision.confidence", 0.8, now_s=100)
    assert not store.observe_numeric("pipe", "node", "vision.confidence", 0.9, now_s=100.5)
    assert len(store.snapshot_numeric_metric("pipe", "node", "vision.confidence", now_s=100)["histogram_bins"]) == 100

    for now in (100, 100.5, 105):
        assert store.observe_numeric("pipe", "node", "example.elapsed", 70, now_s=now)
    snapshot = store.snapshot_numeric_metric("pipe", "node", "example.elapsed", now_s=105)
    assert (snapshot["window_seconds"], snapshot["bucket_seconds"]) == (3600, 5)
    assert [point["count"] for point in snapshot["points"]] == [2, 1]
    assert snapshot["histogram_max"] == 128
    assert store.snapshot_numeric_metric("pipe", "node", "example.elapsed", now_s=7300)["total_count"] == 0


def test_restored_metric_keeps_its_scale_for_new_nodes_until_declared():
    source = PipelineTelemetryStore(metric_specs=[NumericMetricSpec(
        metric_id="example.elapsed", window_seconds=3600, bucket_seconds=5, histogram_max=100,
    )])
    source.observe_numeric("pipe", "first", "example.elapsed", 50, now_s=100)
    restored = PipelineTelemetryStore()
    restored.load_checkpoint_bytes(source.dump_checkpoint_bytes(include_hist=True, now_s=100))
    restored.observe_numeric("pipe", "second", "example.elapsed", 60, now_s=105)
    snapshot = restored.snapshot_numeric_metric_aggregate("example.elapsed", now_s=105)
    assert (snapshot["window_seconds"], snapshot["bucket_seconds"]) == (3600, 5)
    assert snapshot["histogram_max"] == 100
    assert sum(snapshot["histogram_bins"]) == 2


@pytest.mark.parametrize("when", ["before_restore", "after_restore", "after_first_sample"])
def test_late_operator_definition_keeps_totals_without_reinterpreting_histogram(when):
    registry = OperatorRegistry()
    registry.register_operator(operator_id="example.analysis", telemetry_metrics=[
        {"id": "example.elapsed", "label": "Duration", "unit": "ms", "maximum": 128},
    ])
    store = PipelineTelemetryStore()
    assert store.observe_numeric("pipe", "node", "example.elapsed", 50, now_s=100)
    if when != "after_first_sample":
        checkpoint = store.dump_checkpoint_bytes(include_hist=True, now_s=101)
        store = PipelineTelemetryStore()
        if when == "before_restore":
            store.register_operator_metrics(registry)
        store.load_checkpoint_bytes(checkpoint)
    store.register_operator_metrics(registry)
    assert store.observe_numeric("pipe", "node", "example.elapsed", 70, now_s=105)
    store.register_operator_metrics(registry)
    snapshot = store.snapshot_numeric_metric("pipe", "node", "example.elapsed", now_s=105)
    assert (snapshot["total_count"], snapshot["total_avg"]) == (2, 60)
    assert (snapshot["total_min"], snapshot["total_max"]) == (50, 70)
    assert snapshot["histogram_max"] == 128
    # The 0..1 fallback histogram has lost the actual value. Only new samples are binned.
    assert sum(snapshot["histogram_bins"]) == snapshot["histogram_bins"][35] == 1

    restored = PipelineTelemetryStore()
    restored.register_operator_metrics(registry)
    restored.load_checkpoint_bytes(store.dump_checkpoint_bytes(include_hist=True, now_s=105))
    assert restored.snapshot_numeric_metric("pipe", "node", "example.elapsed", now_s=105) == snapshot


class _TelemetrySinkConfig(BaseModel):
    model_config = ConfigDict(extra="forbid")
    expected: int = Field(default=6, ge=1, le=512)


class _TelemetryTapConfig(BaseModel):
    model_config = ConfigDict(extra="forbid")


class _TelemetrySourceRuntime(SourceOperatorRuntime):
    def __init__(self, config: dict[str, Any]) -> None:
        parsed = _TelemetrySourceConfig.model_validate(config)
        self._frames = int(parsed.frames)
        self._index = 0

    async def produce(self, _context) -> Packet | None:  # noqa: ANN001
        if self._index >= self._frames:
            return None
        idx = self._index
        self._index += 1
        image_rel = f"pipelines/test/frame_{idx}.png" if idx % 2 == 0 else ""
        return Packet.create(
            stream_id="stream:telemetry",
            lifecycle=Lifecycle.UPDATE,
            payload={
                "seq": idx,
                "score": float(idx) / 10.0,
                "frame_ts": 1_700_000_000.0 + float(idx),
                "image_rel": image_rel,
            },
            metadata={"source": "test.telemetry_source"},
        )


class _TelemetryTapRuntime(TransformOperatorRuntime):
    async def process_packet(self, packet: Packet, context) -> list[Packet]:  # noqa: ANN001
        score = float(packet.payload.get("score") or 0.0)
        frame_ts = float(packet.payload.get("frame_ts") or packet.created_at)
        context.observe_telemetry_numeric("test.score", score, now_s=frame_ts)

        rel_path = str(packet.payload.get("image_rel") or "").strip()
        if rel_path:
            context.record_telemetry_image_marker(
                "test.image",
                rel_path=rel_path,
                ts_s=frame_ts,
                image_key="main",
                confidence=score,
            )
        return [packet]


class _TelemetrySinkRuntime(SinkRuntime):
    def __init__(self, config: dict[str, Any], done_event: asyncio.Event) -> None:
        parsed = _TelemetrySinkConfig.model_validate(config)
        self._expected = int(parsed.expected)
        self._seen = 0
        self._done_event = done_event

    async def process_packet(self, _packet: Packet, _context) -> list[Packet]:  # noqa: ANN001
        self._seen += 1
        if self._seen >= self._expected:
            self._done_event.set()
        return []


def test_first_numeric_sample_has_bounded_allocation_peak() -> None:
    import tracemalloc

    store = PipelineTelemetryStore(metric_specs=[NumericMetricSpec(metric_id="test.score", histogram_bins=100)])
    tracemalloc.start()
    try:
        assert store.observe_numeric("pipe", "node", "test.score", 0.25, now_s=100.0)
        _, peak = tracemalloc.get_traced_memory()
    finally:
        tracemalloc.stop()
    # An initial sample must not allocate histograms for three days of empty buckets.
    assert peak < 512 * 1024
    snapshot = store.snapshot_numeric_metric("pipe", "node", "test.score", now_s=100.0)
    assert snapshot["total_count"] == 1
    assert sum(snapshot["histogram_bins"]) == 1


def test_sparse_histograms_preserve_dense_checkpoint_and_rollover() -> None:
    import base64
    import zlib

    # Written by the dense v4 implementation, including a reused circular bucket.
    checkpoint = base64.b64decode(
        "VE9QT1NZTkNfUElQRUxJTkVfVEVMRU1FVFJZX1YxCnheY2FgYGAEYjBwiHMAsVmAuCCzIBVE5+WnpHIB6ZLU4hK94uT8olSYShgtAmSwwkyA0x/sQbphAMRWAGIJqIAolP6PBgSgrmFC0gvSN2smCNy0hwj/gNIIRchqjMHgMV41Z8+AwBsMNQ5QI+EhguQOkBg2cQyvAwUAZbsz4A=="
    )
    store = PipelineTelemetryStore()
    store.load_checkpoint_bytes(checkpoint)
    snapshot = store.snapshot_numeric_metric("pipe", "node", "test.score", now_s=121.0)
    assert snapshot["total_count"] == 3
    assert snapshot["histogram_bins"] == [0, 1, 1, 1]
    rewritten = store.dump_checkpoint_bytes(include_hist=True, now_s=121.0)
    assert zlib.decompress(rewritten.split(b"\n", 1)[1]) == zlib.decompress(checkpoint.split(b"\n", 1)[1])

    without_histogram = PipelineTelemetryStore()
    without_histogram.load_checkpoint_bytes(store.dump_checkpoint_bytes(include_hist=False, now_s=121.0))
    snapshot_without_histogram = without_histogram.snapshot_numeric_metric("pipe", "node", "test.score", now_s=121.0)
    assert snapshot_without_histogram == {**snapshot, "histogram_bins": [0, 0, 0, 0]}
    assert without_histogram.observe_numeric("pipe", "node", "test.score", 0.8, now_s=122.0)
    assert without_histogram.snapshot_numeric_metric("pipe", "node", "test.score", now_s=122.0)["histogram_bins"] == [0, 0, 0, 1]

    assert store.observe_numeric("pipe", "node", "test.score", 0.1, now_s=126.0)
    rolled = store.snapshot_numeric_metric("pipe", "node", "test.score", now_s=126.0)
    assert rolled["total_count"] == 2
    assert rolled["histogram_bins"] == [1, 1, 0, 0]


def test_pipeline_telemetry_store_applies_sampling_and_window_rollover() -> None:
    store = PipelineTelemetryStore(
        metric_specs=[
            NumericMetricSpec(
                metric_id="test.score",
                window_seconds=20,
                bucket_seconds=5,
                histogram_min=0.0,
                histogram_max=1.0,
                histogram_bins=20,
                min_sample_interval_s=0.5,
            )
        ],
        max_numeric_series=8,
        max_image_markers_per_pipeline=16,
        max_image_pipelines=4,
    )

    assert store.observe_numeric("pipe", "node", "test.score", 0.10, now_s=100.0)
    assert not store.observe_numeric("pipe", "node", "test.score", 0.90, now_s=100.1)
    assert store.observe_numeric("pipe", "node", "test.score", 0.30, now_s=100.7)

    snap = store.snapshot_numeric_metric("pipe", "node", "test.score", now_s=101.0)
    assert snap is not None
    assert int(snap["total_count"]) == 2
    assert float(snap["total_min"]) == 0.10
    assert float(snap["total_max"]) == 0.30
    assert int(sum(int(item) for item in snap["histogram_bins"])) == 2

    rolled = store.snapshot_numeric_metric("pipe", "node", "test.score", now_s=130.0)
    assert rolled is not None
    assert int(rolled["total_count"]) == 0


def test_pipeline_telemetry_store_cancel_check_stops_heavy_queries() -> None:
    store = PipelineTelemetryStore(
        metric_specs=[
            NumericMetricSpec(
                metric_id="test.score",
                window_seconds=4096,
                bucket_seconds=1,
                histogram_min=0.0,
                histogram_max=1.0,
                histogram_bins=20,
            )
        ],
        max_numeric_series=8,
        max_image_markers_per_pipeline=4096,
        max_image_pipelines=4,
    )

    for index in range(2048):
        store.observe_numeric(
            "pipe",
            "node",
            "test.score",
            float(index % 100) / 100.0,
            now_s=1_700_000_000.0 + float(index),
        )

    numeric_cancel_checks = 0

    def cancel_numeric() -> None:
        nonlocal numeric_cancel_checks
        numeric_cancel_checks += 1
        if numeric_cancel_checks >= 2:
            raise RuntimeError("cancelled")

    with pytest.raises(RuntimeError, match="cancelled"):
        store.snapshot_numeric_metric(
            "pipe",
            "node",
            "test.score",
            now_s=1_700_004_000.0,
            cancel_check=cancel_numeric,
        )
    assert numeric_cancel_checks >= 2

    for index in range(2048):
        store.record_image_marker(
            "pipe",
            node_id="store",
            rel_path=f"pipelines/pipe/frame_{index}.png",
            ts_s=1_700_000_000.0 + float(index),
        )

    marker_cancel_checks = 0

    def cancel_markers() -> None:
        nonlocal marker_cancel_checks
        marker_cancel_checks += 1
        if marker_cancel_checks >= 3:
            raise RuntimeError("cancelled")

    with pytest.raises(RuntimeError, match="cancelled"):
        store.list_all_image_markers(limit=4096, cancel_check=cancel_markers)
    assert marker_cancel_checks >= 3


def test_pipeline_telemetry_store_keeps_numeric_metric_index_after_eviction() -> None:
    store = PipelineTelemetryStore(max_numeric_series=2)

    assert store.observe_numeric("old_pipe", "node", "metric.old", 0.1, now_s=100.0)
    assert store.observe_numeric("keep_pipe", "node", "metric.keep", 0.2, now_s=200.0)
    assert store.observe_numeric("new_pipe", "node", "metric.new", 0.3, now_s=300.0)

    assert store.snapshot_numeric_metric_aggregate("metric.old", now_s=300.0) is None
    assert not store._numeric_keys_by_metric.get("metric.old")

    keep_snapshot = store.snapshot_numeric_metric_aggregate("metric.keep", now_s=300.0)
    assert keep_snapshot is not None
    assert keep_snapshot["metric_id"] == "metric.keep"
    assert keep_snapshot["series_count"] == 1


def test_pipeline_telemetry_store_lists_filtered_image_markers_from_target_pipelines() -> None:
    store = PipelineTelemetryStore(max_image_markers_per_pipeline=120, max_image_pipelines=8)
    base_ts = 1_700_000_000.0

    for pipeline_index in range(6):
        pipeline_name = f"pipe_{pipeline_index:02d}"
        for marker_index in range(120):
            store.record_image_marker(
                pipeline_name,
                node_id="store",
                metric_id="store.image",
                rel_path=f"pipelines/{pipeline_name}/frame_{marker_index:03d}.png",
                ts_s=base_ts + float(pipeline_index * 10_000 + marker_index),
            )

    markers = store.list_all_image_markers(
        limit=40,
        metric_id="store.image",
        pipeline_names=["pipe_04"],
    )

    assert len(markers) == 40
    assert {str(item.get("pipeline_name") or "") for item in markers} == {"pipe_04"}
    assert [str(item.get("rel_path") or "") for item in markers][:2] == [
        "pipelines/pipe_04/frame_080.png",
        "pipelines/pipe_04/frame_081.png",
    ]
    assert str(markers[-1].get("rel_path") or "") == "pipelines/pipe_04/frame_119.png"


def test_pipeline_telemetry_store_preserves_window_correctness_with_out_of_order_markers() -> None:
    store = PipelineTelemetryStore(max_image_markers_per_pipeline=10, max_image_pipelines=2)

    store.record_image_marker(
        "pipe",
        node_id="store",
        metric_id="store.image",
        rel_path="pipelines/pipe/valid_older.png",
        ts_s=1_000.0,
    )
    store.record_image_marker(
        "pipe",
        node_id="store",
        metric_id="store.image",
        rel_path="pipelines/pipe/too_old.png",
        ts_s=900.0,
    )
    store.record_image_marker(
        "pipe",
        node_id="store",
        metric_id="store.image",
        rel_path="pipelines/pipe/valid_newer.png",
        ts_s=1_100.0,
    )

    assert store._image_pipeline_markers_ordered["pipe"] is False

    specific = store.list_image_markers("pipe", limit=10, window_seconds=150, now_s=1_120.0)
    assert [str(item.get("rel_path") or "") for item in specific] == [
        "pipelines/pipe/valid_older.png",
        "pipelines/pipe/valid_newer.png",
    ]

    aggregate = store.list_all_image_markers(
        limit=10,
        metric_id="store.image",
        pipeline_names=["pipe"],
        window_seconds=150,
        now_s=1_120.0,
    )
    assert [str(item.get("rel_path") or "") for item in aggregate] == [
        "pipelines/pipe/valid_older.png",
        "pipelines/pipe/valid_newer.png",
    ]


def test_pipeline_runtime_collects_numeric_and_image_telemetry() -> None:
    async def scenario() -> None:
        registry = OperatorRegistry()
        register_builtin_operators(registry)

        done_event = asyncio.Event()
        registry.register_operator(
            operator_id="test.telemetry_source",
            config_model=_TelemetrySourceConfig,
            inputs=[],
            outputs=[{"name": "out"}],
            defaults=_TelemetrySourceConfig().model_dump(),
            share_strategy="never",
            runtime_factory=lambda config, _deps: _TelemetrySourceRuntime(config),
        )
        registry.register_operator(
            operator_id="test.telemetry_tap",
            config_model=_TelemetryTapConfig,
            inputs=[{"name": "in", "required": True}],
            outputs=[{"name": "out"}],
            defaults={},
            share_strategy="never",
            runtime_factory=lambda _config, _deps: _TelemetryTapRuntime(),
        )
        registry.register_operator(
            operator_id="test.telemetry_sink",
            config_model=_TelemetrySinkConfig,
            inputs=[{"name": "in", "required": True}],
            outputs=[],
            defaults=_TelemetrySinkConfig().model_dump(),
            share_strategy="never",
            runtime_factory=lambda config, _deps: _TelemetrySinkRuntime(config, done_event),
        )

        graph = {
            "schema_version": 1,
            "nodes": [
                {"id": "source", "operator": "test.telemetry_source", "config": {"frames": 6}},
                {"id": "tap", "operator": "test.telemetry_tap", "config": {}},
                {"id": "sink", "operator": "test.telemetry_sink", "config": {"expected": 6}},
            ],
            "edges": [
                {
                    "from": {"node": "source", "port": "out"},
                    "to": {"node": "tap", "port": "in"},
                    "maxsize": 2,
                    "drop_policy": "block",
                },
                {
                    "from": {"node": "tap", "port": "out"},
                    "to": {"node": "sink", "port": "in"},
                    "maxsize": 2,
                    "drop_policy": "block",
                },
            ],
        }
        pipeline = Pipeline(name="telemetry_runtime_pipeline", graph=build_pipeline_graph_v2(
            graph_uid="telemetry_runtime_pipeline", nodes=graph["nodes"], edges=graph["edges"],
        ))
        compiled = PipelineGraphCompiler(registry).compile_pipeline(pipeline)

        telemetry_store = PipelineTelemetryStore(
            metric_specs=[
                NumericMetricSpec(
                    metric_id="test.score",
                    window_seconds=120,
                    bucket_seconds=5,
                    histogram_min=0.0,
                    histogram_max=1.0,
                    histogram_bins=20,
                    min_sample_interval_s=0.0,
                )
            ],
            max_numeric_series=16,
            max_image_markers_per_pipeline=16,
            max_image_pipelines=8,
        )

        observability_records: list[dict[str, Any]] = []
        deps = PipelineRuntimeDependencies(
            pipeline_telemetry_store=telemetry_store,
            pipeline_observability_sink=observability_records.append,
        )
        runtime = PipelineRuntime(compiled=compiled, registry=registry, dependencies=deps)
        await runtime.start()
        await asyncio.wait_for(done_event.wait(), timeout=2.0)
        await runtime.stop()

        snap = telemetry_store.snapshot_numeric_metric(
            "telemetry_runtime_pipeline",
            "tap",
            "test.score",
            now_s=1_700_000_010.0,
        )
        assert snap is not None
        assert int(snap["total_count"]) == 6
        assert int(sum(int(item) for item in snap["histogram_bins"])) == 6

        markers = telemetry_store.list_image_markers("telemetry_runtime_pipeline")
        assert len(markers) == 3
        assert all(str(item.get("node_id") or "") == "tap" for item in markers)
        assert all(str(item.get("metric_id") or "") == "test.image" for item in markers)
        numeric_records = [
            item for item in observability_records if item.get("type") == RECORD_TELEMETRY_NUMERIC
        ]
        assert len(numeric_records) == 6
        assert all(str(item.get("pipeline_name") or "") == "telemetry_runtime_pipeline" for item in numeric_records)
        assert all(str(item.get("node_id") or "") == "tap" for item in numeric_records)

    asyncio.run(scenario())


def test_pipeline_telemetry_store_filters_image_markers_by_window() -> None:
    store = PipelineTelemetryStore(
        metric_specs=[],
        max_numeric_series=8,
        max_image_markers_per_pipeline=16,
        max_image_pipelines=4,
    )

    assert store.record_image_marker(
        "pipe",
        node_id="node",
        rel_path="pipelines/test/frame_0.png",
        metric_id="test.image",
        ts_s=100.0,
    )
    assert store.record_image_marker(
        "pipe",
        node_id="node",
        rel_path="pipelines/test/frame_1.png",
        metric_id="test.image",
        ts_s=150.0,
    )
    assert store.record_image_marker(
        "pipe",
        node_id="node",
        rel_path="pipelines/test/frame_2.png",
        metric_id="test.image",
        ts_s=195.0,
    )

    recent = store.list_image_markers(
        "pipe", metric_id="test.image", window_seconds=60, now_s=200.0
    )
    assert [str(item.get("rel_path") or "") for item in recent] == [
        "pipelines/test/frame_1.png",
        "pipelines/test/frame_2.png",
    ]

    newest_only = store.list_image_markers(
        "pipe", metric_id="test.image", window_seconds=10, now_s=200.0
    )
    assert [str(item.get("rel_path") or "") for item in newest_only] == [
        "pipelines/test/frame_2.png"
    ]


def test_pipeline_telemetry_store_filters_aggregate_queries_by_pipeline_names() -> None:
    store = PipelineTelemetryStore(
        metric_specs=[
            NumericMetricSpec(
                metric_id="test.score",
                window_seconds=120,
                bucket_seconds=10,
                histogram_min=0.0,
                histogram_max=1.0,
                histogram_bins=20,
                min_sample_interval_s=0.0,
            )
        ],
        max_numeric_series=8,
        max_image_markers_per_pipeline=16,
        max_image_pipelines=4,
    )

    assert store.observe_numeric("pipe_a", "node", "test.score", 0.2, now_s=100.0)
    assert store.observe_numeric("pipe_b", "node", "test.score", 0.8, now_s=100.0)
    assert store.record_image_marker(
        "pipe_a",
        node_id="node",
        rel_path="pipelines/a/frame.png",
        metric_id="test.image",
        ts_s=100.0,
    )
    assert store.record_image_marker(
        "pipe_b",
        node_id="node",
        rel_path="pipelines/b/frame.png",
        metric_id="test.image",
        ts_s=100.0,
    )

    filtered_numeric = store.snapshot_numeric_metric_aggregate(
        "test.score", pipeline_names=["pipe_a"], now_s=105.0
    )
    assert filtered_numeric is not None
    assert int(filtered_numeric["pipeline_count"]) == 1
    assert int(filtered_numeric["series_count"]) == 1
    assert [float(item["avg"]) for item in filtered_numeric["points"]] == [0.2]

    filtered_markers = store.list_all_image_markers(
        metric_id="test.image", pipeline_names=["pipe_b"], now_s=105.0
    )
    assert [str(item.get("pipeline_name") or "") for item in filtered_markers] == ["pipe_b"]
    assert [str(item.get("rel_path") or "") for item in filtered_markers] == [
        "pipelines/b/frame.png"
    ]


def test_pipeline_telemetry_store_roundtrips_checkpoint_bytes() -> None:
    store = PipelineTelemetryStore(
        metric_specs=[
            NumericMetricSpec(
                metric_id="test.score",
                window_seconds=20,
                bucket_seconds=5,
                histogram_min=0.0,
                histogram_max=1.0,
                histogram_bins=10,
                min_sample_interval_s=0.0,
            )
        ],
        max_numeric_series=8,
        max_image_markers_per_pipeline=16,
        max_image_pipelines=4,
    )

    assert store.observe_numeric("pipe", "node", "test.score", 0.10, now_s=100.0)
    assert store.observe_numeric("pipe", "node", "test.score", 0.30, now_s=101.0)
    assert store.observe_numeric("pipe", "node", "test.score", 0.90, now_s=104.0)
    assert store.record_image_marker(
        "pipe",
        node_id="node",
        rel_path="pipelines/test/frame_0.png",
        metric_id="test.image",
        ts_s=103.0,
        image_key="main",
        confidence=0.5,
        layer_label="Original",
        size_bytes=1234,
        event_id="event-telemetry-1",
        event_code="7",
        tracking_id="track-telemetry-1",
    )

    checkpoint = store.dump_checkpoint_bytes(include_hist=True, now_s=110.0)

    restored = PipelineTelemetryStore(
        metric_specs=[
            NumericMetricSpec(
                metric_id="test.score",
                window_seconds=20,
                bucket_seconds=5,
                histogram_min=0.0,
                histogram_max=1.0,
                histogram_bins=10,
                min_sample_interval_s=0.0,
            )
        ],
        max_numeric_series=8,
        max_image_markers_per_pipeline=16,
        max_image_pipelines=4,
    )
    restored.load_checkpoint_bytes(checkpoint)
    assert not restored.is_dirty()

    snap = restored.snapshot_numeric_metric("pipe", "node", "test.score", now_s=110.0)
    assert snap is not None
    assert int(snap["total_count"]) == 3
    assert float(snap["total_min"]) == 0.10
    assert float(snap["total_max"]) == 0.90
    assert int(sum(int(item) for item in snap["histogram_bins"])) == 3

    markers = restored.list_image_markers("pipe")
    assert len(markers) == 1
    assert str(markers[0].get("rel_path") or "") == "pipelines/test/frame_0.png"
    assert str(markers[0].get("layer_label") or "") == "Original"
    assert int(markers[0].get("size_bytes") or 0) == 1234
    assert str(markers[0].get("event_id") or "") == "event-telemetry-1"
    assert str(markers[0].get("event_code") or "") == "7"
    assert str(markers[0].get("tracking_id") or "") == "track-telemetry-1"


def test_pipeline_telemetry_removes_image_markers_by_rel_path() -> None:
    store = PipelineTelemetryStore(
        metric_specs=[],
        max_numeric_series=8,
        max_image_markers_per_pipeline=16,
        max_image_pipelines=4,
    )
    assert store.record_image_marker(
        "pipe",
        node_id="store",
        rel_path="pipelines/pipe/a.png",
        ts_s=100.0,
    )
    assert store.record_image_marker(
        "pipe",
        node_id="store",
        rel_path="pipelines/pipe/b.png",
        ts_s=101.0,
    )

    assert store.remove_image_markers_by_rel_paths("pipe", ("pipelines/pipe/a.png",)) == 1
    markers = store.list_image_markers("pipe")
    assert [item["rel_path"] for item in markers] == ["pipelines/pipe/b.png"]


def test_default_pipeline_telemetry_store_supports_ui_range_presets(monkeypatch) -> None:  # noqa: ANN001
    monkeypatch.setenv("TOPOSYNC_TELEMETRY_ENABLED", "true")
    monkeypatch.delenv("TOPOSYNC_TELEMETRY_WINDOW_SECONDS", raising=False)
    monkeypatch.delenv("TOPOSYNC_TELEMETRY_BUCKET_SECONDS", raising=False)

    store = create_default_pipeline_telemetry_store()
    assert store is not None

    now = 1_700_000_000.0
    assert store.observe_numeric("pipe", "node", "motion.score", 0.10, now_s=now)

    short = store.snapshot_numeric_metric(
        "pipe", "node", "motion.score", now_s=now, window_seconds=2 * 60 * 60
    )
    assert short is not None
    assert int(short["window_seconds"]) == 2 * 60 * 60

    default = store.snapshot_numeric_metric(
        "pipe", "node", "motion.score", now_s=now, window_seconds=24 * 60 * 60
    )
    assert default is not None
    assert int(default["window_seconds"]) == 24 * 60 * 60

    long = store.snapshot_numeric_metric(
        "pipe", "node", "motion.score", now_s=now, window_seconds=3 * 24 * 60 * 60
    )
    assert long is not None
    assert int(long["window_seconds"]) == 3 * 24 * 60 * 60
