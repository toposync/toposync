import asyncio

import pytest

from toposync.runtime.config_store import Pipeline
from toposync.runtime.pipelines import OperatorRegistry, Packet, PipelineGraphCompiler
from toposync.runtime.pipelines.distributed import build_distributed_graphs
from toposync.runtime.pipelines.execution import BaseOperatorRuntime
from toposync.runtime.pipelines.shared_runtime import PipelineBundleRuntime
from toposync.runtime.pipelines.templates import build_pipeline_graph_v2


OWNER_ONLY = {"resource_owner": "analysis"}
PARTITION_ONLY = {"resource_partition": "stream"}
SCOPE = OWNER_ONLY | PARTITION_ONLY
STATEFUL = {"state_kind": "stateful_per_stream", "share_strategy": "never"}
STATEFUL_EFFECT = {**STATEFUL, "capabilities": ["side_effect"]}


def _pipeline(registry, name, server_id, scope):
    graph = build_pipeline_graph_v2(
        graph_uid=name,
        nodes=[
            {"id": "source", "operator": "test.source"},
            {"id": "target", "operator": "test.target", "state": scope},
        ],
        edges=[{"from": {"node": "source", "port": "out"}, "to": {"node": "target", "port": "in"}}],
    )
    pipeline = Pipeline(name=name, processing_server_id=server_id, graph=graph)
    if server_id:
        parts = build_distributed_graphs(pipeline, registry)
        assert parts.processing_graph and not parts.origin_graph and not parts.cross_edges
        pipeline.graph = parts.processing_graph
    return pipeline


@pytest.mark.parametrize("server_id", [None, "worker"], ids=["local", "processing"])
@pytest.mark.parametrize(
    ("declaration", "first_scope", "second_scope", "expected"),
    [
        pytest.param({}, {}, {}, 1, id="pure"),
        pytest.param({"state_kind": "external_side_effect"}, {}, {}, 2, id="external"),
        pytest.param({"capabilities": ["side_effect"]}, {}, {}, 2, id="explicit-effect"),
        pytest.param(STATEFUL, SCOPE, SCOPE, 1, id="same-owner-and-partition"),
        pytest.param(STATEFUL, SCOPE, dict(SCOPE, resource_owner="other"), 2, id="other-owner"),
        pytest.param(
            STATEFUL, SCOPE, dict(SCOPE, resource_partition="other"), 2, id="other-partition"
        ),
        pytest.param(STATEFUL, {}, {}, 2, id="unowned"),
        pytest.param(STATEFUL, OWNER_ONLY, OWNER_ONLY, 2, id="missing-partition"),
        pytest.param(STATEFUL, PARTITION_ONLY, PARTITION_ONLY, 2, id="missing-owner"),
        pytest.param(STATEFUL_EFFECT, SCOPE, SCOPE, 2, id="effect-with-matching-scope"),
        pytest.param(
            STATEFUL_EFFECT,
            SCOPE,
            dict(SCOPE, resource_owner="other"),
            2,
            id="effect-with-other-owner",
        ),
    ],
)
def test_shared_source_delivers_once_per_target(
    server_id, declaration, first_scope, second_scope, expected
):
    async def scenario():
        deliveries = []
        calls = asyncio.Queue()

        class Source(BaseOperatorRuntime):
            async def run(self, context):
                packet = Packet.create(stream_id="fixture", packet_id="one")
                deliveries.append(await context.emit(packet))

        class Target(BaseOperatorRuntime):
            async def run(self, context):
                packet = await context.read(timeout_s=2)
                calls.put_nowait((context.node_id, packet.packet_id if packet else None))

        registry = OperatorRegistry()
        registry.register_operator(operator_id="test.source", runtime_factory=lambda *_: Source())
        registry.register_operator(
            operator_id="test.target",
            inputs=[{"name": "in", "required": True}],
            outputs=[],
            runtime_factory=lambda *_: Target(),
            **declaration,
        )
        pipelines = [
            _pipeline(registry, "first", server_id, first_scope),
            _pipeline(registry, "second", server_id, second_scope),
        ]
        report = PipelineGraphCompiler(registry).compile_many(pipelines)
        bundle = PipelineBundleRuntime(report=report, registry=registry)
        mapping = bundle.plan.occurrence_to_merged_node_id
        assert mapping["first", "source"] == mapping["second", "source"]
        targets = {mapping["first", "target"], mapping["second", "target"]}
        try:
            await bundle.start()
            async with asyncio.timeout(3):
                observed = [await calls.get() for _ in targets]
        finally:
            await bundle.stop()
        assert sorted(observed) == [(node_id, "one") for node_id in sorted(targets)]
        assert calls.empty()
        assert len(targets) == expected
        assert deliveries == [expected]

    asyncio.run(scenario())
