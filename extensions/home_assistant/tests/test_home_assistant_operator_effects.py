"""A shared observation must not turn two Home Assistant actions into one."""

import asyncio
import time

import pytest

from toposync.runtime.config_store import Pipeline
from toposync.runtime.pipelines import GraphCompileError, OperatorRegistry, PipelineGraphCompiler
from toposync.runtime.pipelines.execution import BaseOperatorRuntime, PipelineRuntimeDependencies
from toposync.runtime.pipelines.runtime import Lifecycle, Packet
from toposync.runtime.pipelines.shared_runtime import PipelineBundleRuntime
from toposync.runtime.pipelines.templates import build_pipeline_graph_v2
from toposync.runtime.services import ServiceRegistry
from toposync_ext_home_assistant.pipelines import register_home_assistant_pipeline_operators


class Observation(BaseOperatorRuntime):
    async def run(self, context):
        await context.emit(
            Packet.create(
                stream_id="entry",
                lifecycle=Lifecycle.OPEN,
                payload={
                    "event_id": "one",
                    "event_at": time.time(),
                    "subject": {"category": "person"},
                },
            )
        )
        await context.cancel_event.wait()


@pytest.mark.parametrize(
    ("operator", "config"),
    [
        ("home_assistant.notify", {"notify_service": "mobile_app_fixture"}),
        (
            "home_assistant.boolean_state",
            {"managed_entity_key": "entry", "shutdown_behavior": "keep"},
        ),
        (
            "home_assistant.speak",
            {
                "enabled": True,
                "tts_entity_id": "tts.fixture",
                "media_player_entity_id": "media_player.fixture",
            },
        ),
    ],
)
def test_home_assistant_actions_run_per_consumer_and_cannot_be_reused(operator, config):
    registry = OperatorRegistry()
    registry.register_operator(
        operator_id="test.observation",
        inputs=[],
        outputs=[{"name": "out"}],
        produces_payload_keys=["subject"],
        runtime_factory=lambda *_: Observation(),
    )
    register_home_assistant_pipeline_operators(registry)
    compiler = PipelineGraphCompiler(registry)
    pipelines = [
        Pipeline(
            name=name,
            graph=build_pipeline_graph_v2(
                graph_uid=name,
                nodes=[
                    {"id": "source", "operator": "test.observation"},
                    {
                        "id": "action",
                        "operator": operator,
                        "config": {"server_id": "fixture", **config},
                        "state": {"resource_owner": "entry", "resource_partition": "stream"},
                    },
                ],
                edges=[
                    {
                        "from": {"node": "source", "port": "out"},
                        "to": {"node": "action", "port": "in"},
                    }
                ],
            ),
        )
        for name in ("first", "second")
    ]
    report = compiler.compile_many(pipelines)

    async def run():
        calls = []
        delivered = asyncio.Event()

        async def record(**kwargs):
            calls.append(kwargs["server_id"])
            if len(calls) == 2:
                delivered.set()

        services = ServiceRegistry()
        services.register("home_assistant.call_service", record)
        services.register("home_assistant.set_state", record)
        services.register(
            "home_assistant.speech_capabilities",
            lambda **_: {
                "speak": True,
                "engine": {"state": "ready"},
                "player": {"state": "idle", "attributes": {"supported_features": 512}},
            },
        )
        services.register("home_assistant.entity_state", lambda **_: {"state": "playing"})
        runtime = PipelineBundleRuntime(
            report=report,
            registry=registry,
            dependencies=PipelineRuntimeDependencies(services=services),
        )
        nodes = [node.operator_id for node in runtime.plan.merged_pipeline.nodes]
        assert nodes.count("test.observation") == 1
        assert nodes.count(operator) == 2
        try:
            await runtime.start()
            await asyncio.wait_for(delivered.wait(), timeout=3)
        finally:
            await runtime.stop()
        assert calls == ["fixture", "fixture"]

    asyncio.run(run())
    graph = pipelines[0].graph
    output = {
        "key": "entry.result",
        "node_uid": "source",
        "contract": {"version": 1, "payload_keys": ["subject"]},
        "production_scope": "entry",
        "state_owner": "entry",
        "state_partition": "stream",
    }
    graph.setdefault("meta", {})["outputs"] = [output]
    compiler.compile_many([pipelines[0]])
    output["node_uid"] = "action"
    with pytest.raises(GraphCompileError, match="effect"):
        compiler.compile_many([pipelines[0]])
