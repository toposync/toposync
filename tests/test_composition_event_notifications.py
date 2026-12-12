import asyncio
from types import SimpleNamespace

import pytest

from toposync.runtime.config_store import Pipeline
from toposync.runtime.notifications import NotificationsRuntime
from toposync.runtime.pipelines import (
    OperatorRegistry, PipelineGraphCompiler, PipelineRuntimeDependencies,
    SourceOperatorRuntime, register_builtin_operators,
)
from toposync.runtime.pipelines.demands import DemandRequest, ResourceDemandRegistry
from toposync.runtime.pipelines.shared_runtime import PipelineBundleRuntime
from toposync.runtime.pipelines.operators_sinks import NotifyRuntime
from toposync.runtime.pipelines.result_references import ResultContract
from toposync.runtime.pipelines.runtime import Lifecycle, Packet
from toposync.runtime.pipelines.templates import build_pipeline_graph_v2
from toposync.runtime.services import ServiceRegistry


VALIDATOR = "composition_evidence.validate.fixture"
CONFIG = {"dedupe_by_occurrence": True, "include_payload_paths": ["passage"],
          "title": "{{payload.passage.name}}", "localized_text_path": "passage.text"}
CONTEXT = SimpleNamespace(pipeline_name="manual", node_id="notice")


def observation(episode, lifecycle):
    return Packet.create(stream_id="front-main", packet_id=f"{episode}-{lifecycle.value}", lifecycle=lifecycle, payload={
        "subject": {"type": "event", "id": episode, "category": "person",
                    "world_anchor": {"x": 2, "z": 3, "composition_id": "yard"}},
        "correlation_id": episode, "camera_id": "front", "frame_ts": 10,
        "source": {"source_id": "main"}, "passage": {"name": "Muro lateral <B>", "text": {
            "en": {"title": "Side wall", "description": "Crossing"}, "pt-BR": {"title": "Muro lateral <B>"}}},
        "access_scope": {"requires_composition_read": True},
        "composition_evidence": {"validator": VALIDATOR, "composition_id": "yard", "revision": "r1"},
    })


@pytest.mark.parametrize("cleanup", ["redelivery", "shutdown"])
def test_failed_terminal_write_is_visible_and_recovers_all_evidence(tmp_path, cleanup):
    async def run():
        history = NotificationsRuntime(data_dir=tmp_path)
        services = ServiceRegistry()
        services.register(VALIDATOR, lambda **_: True)
        fail_once = True

        async def write(**values):
            nonlocal fail_once
            if fail_once and values["payload"]["status"] == "closed":
                fail_once = False
                raise OSError("storage interrupted")
            return await history.upsert(**values)

        runtime = NotifyRuntime(CONFIG, PipelineRuntimeDependencies(notifications_upsert=write, services=services))
        await runtime.process_packet(observation("once", Lifecycle.OPEN), CONTEXT)
        with pytest.raises(OSError, match="storage interrupted"):
            await runtime.process_packet(observation("once", Lifecycle.CLOSE), CONTEXT)
        if cleanup == "redelivery":
            await runtime.process_packet(observation("once", Lifecycle.CLOSE), CONTEXT)
        await runtime.shutdown()
        records, _ = history.store.list(query="Side wall")
        assert len(records) == 1
        assert records[0].payload["status"] == "closed"
        assert records[0].payload["localized_text"]["en"]["title"] == "Side wall"
        assert records[0].payload["data"]["passage"]["name"] == "Muro lateral <B>"
        assert records[0].payload["access_scope"]["requires_composition_read"]
        assert records[0].payload["event"]["duration_seconds"] == 0
        assert not runtime._state

    asyncio.run(run())


def test_obsolete_revision_can_only_finish_the_previous_accepted_observation(tmp_path):
    async def run():
        services = ServiceRegistry()
        history = NotificationsRuntime(data_dir=tmp_path)
        revision = "r1"
        services.register(VALIDATOR, lambda evidence: evidence["revision"] == revision)
        runtime = NotifyRuntime(CONFIG, PipelineRuntimeDependencies(notifications_upsert=history.upsert, services=services))
        await runtime.process_packet(observation("before-edit", Lifecycle.OPEN), CONTEXT)
        revision = "r2"
        stale_close = observation("before-edit", Lifecycle.CLOSE)
        stale_close.payload["passage"]["name"] = "Unverified"
        await runtime.process_packet(stale_close, CONTEXT)
        for phase in (Lifecycle.OPEN, Lifecycle.CLOSE):
            await runtime.process_packet(observation("after-edit", phase), CONTEXT)
        await runtime.shutdown()
        records, _ = history.store.list()
        assert len(records) == 1
        assert records[0].payload["status"] == "closed"
        assert records[0].title == "Muro lateral <B>"
        assert records[0].payload["access_scope"]["requires_composition_read"]

    asyncio.run(run())


def test_slow_notification_consumer_and_recreated_demand_preserve_every_pulse(tmp_path):
    async def run():
        history = NotificationsRuntime(data_dir=tmp_path)
        services = ServiceRegistry()
        services.register(VALIDATOR, lambda **_: True)
        operators = OperatorRegistry()
        register_builtin_operators(operators)
        total = 32
        keys = list(observation("one", Lifecycle.OPEN).payload)

        class Source(SourceOperatorRuntime):
            async def run(self, context):
                for index in range(total):
                    for phase in (Lifecycle.OPEN, Lifecycle.CLOSE):
                        await context.emit(observation(str(index), phase))
                await context.cancel_event.wait()

        operators.register_operator(operator_id="test.pulses", inputs=[], outputs=[{"name": "out"}],
            produces_payload_keys=keys, runtime_factory=lambda *_: Source())
        contract = ResultContract(version=1, payload_keys=keys)
        producer = Pipeline(name="fixture", enabled=False, graph=build_pipeline_graph_v2(graph_uid="fixture",
            nodes=[{"id": "events", "operator": "test.pulses"}], edges=[], meta={"outputs": [
                {"key": "fixture.crossings", "node_uid": "events", "contract": contract.model_dump(),
                 "production_scope": "fixture"}]}))
        compiler = PipelineGraphCompiler(operators)
        demands = ResourceDemandRegistry(lambda *_: True, compiler=compiler)
        demands.bind([producer])
        request = DemandRequest(consumer_id="automatic:yard", purpose="automatic", result_key="fixture.crossings",
            production_revision=demands.outputs["fixture.crossings"][2], contract=contract,
            payload_keys=[key for key in keys if key not in {"access_scope", "composition_evidence"}])
        live = history.broadcaster.subscribe()
        try:
            for _ in range(2):
                demand = demands.open("owner", request)
                demand.consequence = {"operator": "core.notify", "config": CONFIG}
                closed = 0
                completed = asyncio.Event()

                async def write(**values):
                    nonlocal closed
                    await asyncio.sleep(.001)
                    await history.upsert(**values)
                    if values["payload"]["status"] == "closed":
                        closed += 1
                        if closed == total:
                            completed.set()

                bundle = PipelineBundleRuntime(compiler.compile_many(demands.pipelines(), catalog=[producer]), operators,
                    PipelineRuntimeDependencies(services=services, demand_registry=demands, notifications_upsert=write))
                await bundle.start()
                try:
                    await asyncio.wait_for(completed.wait(), 6)
                finally:
                    demands.release(demand.id)
                    await bundle.stop()
                    await bundle.dependencies.execution_scheduler.shutdown()
            records, _ = history.store.list(limit=100)
            assert len(records) == total
            assert all(record.payload["status"] == "closed" and
                       record.payload["access_scope"]["requires_composition_read"] for record in records)
            operations = [live.get_nowait()["op"] for _ in range(live.qsize())]
            assert operations.count("insert") == operations.count("update") == total
        finally:
            history.broadcaster.unsubscribe(live)

    asyncio.run(run())


def test_revoked_demand_during_revision_validation_does_not_persist(tmp_path):
    async def run():
        history = NotificationsRuntime(data_dir=tmp_path)
        services = ServiceRegistry()
        grants = {"lease"}

        async def validate(evidence):
            grants.clear()
            return True

        services.register(VALIDATOR, validate)
        runtime = NotifyRuntime(CONFIG, PipelineRuntimeDependencies(notifications_upsert=history.upsert,
            services=services, demand_registry=SimpleNamespace(allowed=grants.__contains__)))
        notice = observation("revoked", Lifecycle.OPEN)
        notice.metadata["notification_demand_id"] = "lease"
        await runtime.process_packet(notice, CONTEXT)
        await runtime.shutdown()
        assert history.store.list()[0] == []

    asyncio.run(run())
