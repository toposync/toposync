from __future__ import annotations

import asyncio
import multiprocessing
import time
from types import SimpleNamespace

import numpy as np
import pytest

from toposync.runtime.config_store import AppConfig, ConfigStore, Pipeline, UserDataPaths
from toposync.runtime.pipelines.distributed.orchestrator import _remote_config_payload
from toposync.runtime.pipelines.distributed.processing_server import ProcessingConfig
from toposync.runtime.pipelines.execution import PipelineRuntimeDependencies
from toposync.runtime.pipelines.image_geometry import image_geometry
from toposync.runtime.pipelines.operators_distributed import (
    ProjectToOriginRuntime,
    RemoteSourceRuntime,
)
from toposync.runtime.pipelines.runtime import Artifact, BoundedChannel, DropPolicy, Packet
from toposync.runtime.pipelines.templates import build_pipeline_graph_v2
from toposync.runtime.services import ServiceRegistry, composition_evidence_current
from toposync_ext_cameras.distributed_crossings import register_crossing_preparation
from toposync_ext_cameras.line_crossing import LineCrossingRuntime
from toposync_ext_cameras.pipelines.postprocess import CameraMappingRuntime
from toposync_ext_cameras.processing.composition_revision import composition_revision
from toposync_ext_cameras.processing.panorama_mapping import estimate_image_plane_mapping
from toposync_ext_vision.processing.tasks.tracking import VisionTrackRuntime


def _store(directory):
    return ConfigStore(
        paths=UserDataPaths(
            data_dir=directory, config_path=directory / "config.json", files_dir=directory / "files"
        )
    )


def _configuration():
    fits = [(0.1, 0.1), (0.9, 0.1), (0.9, 0.9), (0.1, 0.9), (0.5, 0.1), (0.5, 0.9)]
    view = {
        "id": "fixed",
        "stream_scope": {"physical_view_id": "fixed", "compatible_source_ids": ["main"]},
        "projection_model": {
            "type": "camera_ray_ground_v2",
            "source_geometry": {"width": 640, "height": 480},
            "lens": {"type": "identity_rectilinear_v1"},
            "correspondences": [
                {
                    "id": str(i),
                    "role": "fit" if i < len(fits) else "check",
                    "image": {"x": x, "y": y},
                    "world": {"x": 10 * x, "z": 10 * y},
                }
                for i, (x, y) in enumerate([*fits, (0.3, 0.3), (0.7, 0.7)])
            ],
        },
        "projection_quality": {"status": "ready"},
    }
    return AppConfig.model_validate(
        {
            "compositions": [
                {
                    "id": "site",
                    "name": "Site",
                    "elements": [
                        {
                            "id": "cam",
                            "type": "com.toposync.cameras.camera",
                            "props": {
                                "camera_id": "camera",
                                "metric_calibrations": [view],
                                "unrelated": "DO_NOT_COPY_THIS_PROPERTY",
                            },
                        },
                        {
                            "id": "wall",
                            "type": "com.toposync.structural.wall",
                            "name": "Wall",
                            "props": {"a": {"x": 5, "z": 1}, "b": {"x": 5, "z": 9}, "openings": []},
                        },
                    ],
                }
            ]
        }
    )


class _Context:
    metrics = SimpleNamespace(unavailable_reason=None)

    async def run_blocking(self, fn, /, *args, **kwargs):
        kwargs.pop("concurrency_key", None)
        return fn(*args, **kwargs)

    async def emit(self, packet, *, port):
        self.passages.append(packet.payload["line_crossing"]["policy"])


def _replay(directory, wire_config, queue):
    """Worker has its own interpreter, data directory, registry and transported config."""

    async def run():
        remote_store = _store(directory)
        assert all(c.id != "site" for c in (await remote_store.get_config()).compositions)
        (pipeline,) = ProcessingConfig.model_validate(wire_config).pipelines
        nodes = {n["operator"]: n["config"] for n in pipeline.graph["nodes"]}
        projected_events = []

        async def deliver(event):
            projected_events.append(event)

        deps = PipelineRuntimeDependencies(
            config_store=remote_store,
            services=ServiceRegistry(),
            processing_emit_projected_event=deliver,
        )
        mapping = CameraMappingRuntime(nodes["camera.camera_mapping"], deps)
        tracking = VisionTrackRuntime(
            {"tracker_id": "byte_world", "default_interval_seconds": 0}, deps
        )
        crossing = LineCrossingRuntime(nodes["camera.line_crossing"], deps)
        ctx = _Context()
        ctx.passages = []
        projector = ProjectToOriginRuntime(
            {"pipeline_name": "remote", "target_node_id": "notify"}, deps
        )
        try:
            for i in range(17):
                x = 0.3 + i * 0.025
                ts = 100 + i * 0.1
                packet = Packet.create(
                    stream_id="stream",
                    payload={
                        "camera_id": "camera",
                        "camera_source_id": "main",
                        "source_stream_id": "stream",
                        "source": {
                            "device_id": "camera",
                            "source_id": "main",
                            "view_id": "fixed",
                            "role": "main",
                        },
                        "media": {"ts": ts, "width": 640, "height": 480},
                        "frame_ts": ts,
                        "frame_width": 640,
                        "frame_height": 480,
                        "capture_evidence": {
                            "capture_instance": "worker",
                            "generation": 1,
                            "sequence": i + 1,
                            "published_at": time.time(),
                        },
                        "vision": {
                            "detections": [
                                {
                                    "label": "person",
                                    "label_id": 1,
                                    "model_id": "test",
                                    "score": 0.95,
                                    "bbox01": [x - 0.08, 0.3, x + 0.08, 0.5],
                                }
                            ]
                        },
                    },
                )
                if nodes["camera.camera_mapping"]["prepared_composition_mapping"]["panorama"]:
                    packet = packet.with_artifact(
                        Artifact(
                            name="main",
                            data=np.zeros((480, 640, 3), dtype=np.uint8),
                            metadata={
                                "image_geometry": image_geometry(
                                    640, 480, packet.payload["capture_evidence"]
                                )
                            },
                        )
                    )
                (mapped,) = await mapping.process_packet(packet, ctx)
                for tracked in await tracking.process_packet(mapped, ctx):
                    for event in await crossing.process_packet(tracked, ctx):
                        await projector.process_packet(event, ctx)
            queue.put((ctx.passages, projected_events))
        finally:
            await tracking.shutdown()

    asyncio.run(run())


@pytest.mark.parametrize(
    "panorama,junction",
    [(False, False), (True, False), (True, True)],
    ids=["metric-ground", "fixed-panorama", "fixed-panorama-joined-walls"],
)
def test_remote_crossing_uses_origin_calibration_and_rejects_retired_barrier(
    tmp_path, panorama, junction
):
    async def scenario():
        origin = _store(tmp_path / "origin")
        configuration = _configuration()
        services = ServiceRegistry()
        if junction:
            wall = configuration.compositions[0].elements[1]
            neighbor = wall.model_copy(deep=True, update={"id": "neighbor"})
            wall.props["b"] = neighbor.props["a"] = {"x": 5, "z": 5}
            configuration.compositions[0].elements.append(neighbor)
        if panorama:
            camera = configuration.compositions[0].elements[0]
            camera.props.pop("metric_calibrations")
            camera.props["panorama_mapping"] = {
                "job_id": "pano",
                "revision": 1,
                "source_id": "main",
                "status": "ready",
            }
            job = {
                "id": "pano",
                "revision": 1,
                "camera_id": "camera",
                "source_id": "main",
                "composition_id": "site",
                "source_panorama": {
                    "id": "original",
                    "geometry": {
                        "projection": "image_plane",
                        "framing": "fixed",
                        "source_size": [640, 480],
                    },
                },
                "solution": estimate_image_plane_mapping(
                    [
                        {
                            "id": str(i),
                            "world_x": x * 10,
                            "world_z": z * 10,
                            "image_u": x,
                            "image_v": z,
                        }
                        for i, (x, z) in enumerate([(0.1, 0.1), (0.9, 0.1), (0.9, 0.9), (0.1, 0.9)])
                    ]
                ),
            }
            services.register(
                "cameras.panorama.get_active", lambda **_: {"applies": True, "job": job}
            )
        await origin.save_config(configuration)
        register_crossing_preparation(
            services, SimpleNamespace(state=SimpleNamespace(config_store=origin))
        )
        editable = Pipeline(
            name="remote",
            processing_server_id="edge",
            graph=build_pipeline_graph_v2(
                graph_uid="remote",
                nodes=[
                    {
                        "id": "source",
                        "operator": "camera.source",
                        "config": {"camera_id": "camera", "source_id": "main"},
                    },
                    {
                        "id": "mapping",
                        "operator": "camera.camera_mapping",
                        "config": {},
                    },
                    {
                        "id": "crossing",
                        "operator": "camera.line_crossing",
                        "config": {"composition_id": "site"},
                    },
                ],
                edges=[
                    {
                        "from": {"node": "source", "port": "out"},
                        "to": {"node": "mapping", "port": "in"},
                    },
                    {
                        "from": {"node": "mapping", "port": "out"},
                        "to": {"node": "crossing", "port": "in"},
                    },
                ],
            ),
        )

        async def replay():
            config = await origin.get_config()
            prepared = await services.call(
                "pipelines.prepare_remote.cameras_crossings",
                pipeline=editable,
                configuration=config,
            )
            payload = _remote_config_payload([prepared], settings_payload={})
            assert "DO_NOT_COPY_THIS_PROPERTY" not in str(payload)
            assert "prepared_barriers" not in editable.graph["nodes"][2]["config"]
            assert prepared.graph["nodes"][2]["config"][
                "prepared_map_revision"
            ] == composition_revision(config.compositions[0])
            process = multiprocessing.get_context("spawn")
            queue = process.Queue()
            worker = process.Process(target=_replay, args=(tmp_path / "worker", payload, queue))
            worker.start()
            try:
                result = queue.get(timeout=25)
                worker.join(10)
                assert worker.exitcode == 0
                return result
            finally:
                if worker.is_alive():
                    worker.kill()
                    worker.join()
                queue.close()
                queue.join_thread()

        inbox = BoundedChannel(name="origin", maxsize=8, drop_policy=DropPolicy.DROP_OLDEST)
        receiver = RemoteSourceRuntime(
            {}, PipelineRuntimeDependencies(services=services, origin_inbox=inbox)
        )
        ctx = SimpleNamespace(cancel_event=asyncio.Event())

        async def receive(wire_event):
            assert (await inbox.put(wire_event, timeout_s=0.1, cancel_event=None)).accepted
            return await receiver.produce(ctx)

        passages, events = await replay()
        assert passages == ["restricted", "restricted"] and len(events) == 2
        received = [await receive(event) for event in events]
        assert [p.lifecycle.value for p in received] == ["open", "close"]
        assert all(p.metadata["dist_target"]["node_id"] == "notify" for p in received)
        assert (
            received[0].payload["composition_evidence"]
            == received[1].payload["composition_evidence"]
        )
        evidence = received[0].payload["composition_evidence"]
        config = (await origin.get_config()).model_copy(deep=True)
        if junction:
            # The same panorama and crossing wall remain valid. Removing only the
            # neighbor makes the crossing an ambiguous free end.
            assert evidence["panorama_revision"] == 1
            assert evidence["map_revision"] == composition_revision(config.compositions[0])
            neighbor = next(
                item
                for item in config.compositions[0].elements
                if item.id in {"wall", "neighbor"} and item.id != evidence["element_id"]
            )
            neighbor.props["crossing_automatic"] = False
            await origin.save_config(config)
            assert await receive(events[0]) is None
            assert await replay() == ([], [])
            return
        config.compositions[0].elements[1].props["crossing_automatic"] = False
        await origin.save_config(config)
        assert not await composition_evidence_current(services, {"composition_evidence": evidence})
        config = (await origin.get_config()).model_copy(deep=True)
        config.compositions[0].elements[1].props["crossing_automatic"] = True
        config.compositions[0].elements[1].props["openings"] = [
            {"id": "gate", "kind": "door", "passage_kind": "gate", "center_m": 4, "width_m": 3},
        ]
        await origin.save_config(config)
        assert await receive(events[0]) is None
        allowed, restricted = await replay()
        assert allowed == ["permitted", "permitted"] and not restricted

    asyncio.run(scenario())


def test_older_processing_server_is_blocked_before_push(monkeypatch):
    from toposync.runtime.pipelines.distributed.transport import (
        HttpProcessingTransport,
        ProcessingTransportError,
    )
    from toposync.runtime.pipelines.operator_registry import OperatorRegistry
    from toposync_ext_cameras.line_crossing import register_line_crossing_operator

    registry = OperatorRegistry()
    register_line_crossing_operator(registry)
    operator = "camera.line_crossing"
    composition = _configuration().compositions[0]
    config = {"composition_id": "site"}
    context = {"compositions": [composition], "processing_server_id": "edge"}
    diagnostics = registry.collect_diagnostics(
        operator, config, {**context, "processing_server_status": {}}
    )
    assert diagnostics[0].code == "processing_operator_incompatible"
    signatures = registry.remote_config_signatures()
    assert not registry.collect_diagnostics(
        operator,
        config,
        {**context, "processing_server_status": {"operator_config_signatures": signatures}},
    )
    graph = build_pipeline_graph_v2(
        graph_uid="remote",
        nodes=[{"id": "cross", "operator": operator, "config": config}],
        edges=[],
    )
    pipeline = Pipeline(name="test", graph=graph)
    wire = _remote_config_payload([pipeline], settings_payload={}, registry=registry)
    assert ProcessingConfig.model_validate(wire).required_operator_configs == signatures

    async def scenario():
        transport = HttpProcessingTransport(base_url="http://processor.invalid")

        async def old_status():
            return {}

        monkeypatch.setattr(transport, "status", old_status)
        with pytest.raises(ProcessingTransportError, match="unavailable or incompatible"):
            await transport.push_config(wire)

    asyncio.run(scenario())


def test_processing_visual_panorama_without_matching_artifact_has_explicit_diagnostic():
    from toposync_ext_cameras.pipelines.postprocess import PreparedCompositionMapping

    capture = {"capture_instance": "worker", "generation": 1, "sequence": 11}
    prepared = PreparedCompositionMapping(
        revision="e" * 64,
        panorama={
            "applies": True,
            "job": {
                "id": "visual",
                "revision": 2,
                "source_id": "main",
                "camera_id": "camera",
                "composition_id": "site",
                "source_panorama": {"id": "required", "geometry": {"model_digest": "origin"}},
                "solution": {"type": "panorama_ray_plane_v1"},
            },
        },
    )
    mapping = CameraMappingRuntime(
        {"camera_id": "camera", "composition_id": "site", "prepared_composition_mapping": prepared},
        PipelineRuntimeDependencies(
            services=ServiceRegistry(), processing_emit_projected_event=lambda event: None
        ),
    )
    packet = Packet.create(
        stream_id="stream",
        payload={
            "source": {"device_id": "camera", "source_id": "main"},
            "capture_evidence": capture,
            "world_anchor": {"x": 1, "z": 1},
        },
    ).with_artifact(
        Artifact(
            name="main",
            data=np.zeros((100, 100, 3), np.uint8),
            metadata={"image_geometry": image_geometry(100, 100, capture)},
        )
    )
    ctx = _Context()
    (result,) = asyncio.run(mapping.process_packet(packet, ctx))
    assert result.payload["mapping"]["reason"] == "panorama_remote_reference_unavailable"
    assert "world_anchor" not in result.payload
    assert (
        ctx.metrics.unavailable_reason
        == "ext.cameras.crossing.panorama_remote_reference_unavailable"
    )
