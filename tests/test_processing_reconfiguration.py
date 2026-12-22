import asyncio
import json
import socket
from contextlib import asynccontextmanager
from types import SimpleNamespace
from urllib.parse import urlsplit

import httpx
import pytest
import uvicorn
from pydantic import BaseModel

from toposync.runtime.config_store import (
    AppSettings,
    ConfigRevisionConflictError,
    ConfigStore,
    ConfigWriteError,
    Pipeline,
    ProcessingServer,
    UserDataPaths,
)
from toposync.runtime.pipelines import (
    OperatorRegistry,
    PipelineGraphCompiler,
    SinkRuntime,
    SourceOperatorRuntime,
    register_builtin_operators,
)
from toposync.runtime.pipelines.distributed import orchestrator, processing_server
from toposync.runtime.pipelines.templates import build_pipeline_graph_v2
from toposync.runtime.services import ServiceRegistry


class ProbeConfig(BaseModel):
    name: str = "A"


def store(path):
    paths = UserDataPaths(data_dir=path, config_path=path / "config.json", files_dir=path / "files")
    return ConfigStore(paths=paths)


def pipeline(name, server="east"):
    graph = build_pipeline_graph_v2(
        graph_uid=name,
        nodes=[
            {"id": "source", "operator": "probe.source", "config": {"name": name}},
            {"id": "sink", "operator": "probe.sink", "config": {"name": name}},
        ],
        edges=[{"from": {"node": "source", "port": "out"}, "to": {"node": "sink", "port": "in"}}],
    )
    return Pipeline(name=name, graph=graph, processing_server_id=server)


def can_share(identifier):
    return identifier == "probe"


class Scenario:
    def __init__(self, *, private=False, registry=None):
        self.fail = True
        self.preparing = asyncio.Event()
        self.release = asyncio.Event()
        self.resources = set()
        self.exclusive_users = set()
        self.exclusive_owner = None
        self.transitions = []
        self.prepared = []
        self.effects = asyncio.Queue()
        self.registry = registry or OperatorRegistry()
        if registry is None:
            register_builtin_operators(self.registry)
        self.compiler = PipelineGraphCompiler(self.registry)
        scene = self

        class Source(SourceOperatorRuntime):
            def __init__(self, config, dependencies):
                self.name = config["name"]
                self.store = dependencies.config_store
                self.emit = dependencies.processing_emit_projected_event

            async def prepare(self, context):
                settings = await self.store.get_extension_settings("probe")
                scene.prepared.append((self.name, settings["revision"]))
                scene.resources.add(self)
                if self.name in scene.exclusive_users:
                    if scene.exclusive_owner is not None:
                        raise RuntimeError("resource still in use")
                    scene.transitions.append(("acquire", self.name))
                    scene.exclusive_owner = self
                if self.name == "B":
                    await self.emit({"pipeline_name": self.name, "target_node_id": "sink", "packet": {}})
                    scene.preparing.set()
                    await scene.release.wait()
                    if scene.fail:
                        raise RuntimeError("B.prepare")

            async def run(self, context):
                await context.cancel_event.wait()

            async def shutdown(self):
                if scene.exclusive_owner is self:
                    scene.transitions.append(("release", self.name))
                    scene.exclusive_owner = None
                scene.resources.discard(self)

        class Sink(SinkRuntime):
            def __init__(self, config, dependencies):
                self.name = config["name"]

            async def process_packet(self, packet, context):
                scene.effects.put_nowait((self.name, packet.payload["marker"]))
                return []

        def source(identifier, *, carries_private_data):
            self.registry.register_operator(
                operator_id=identifier,
                inputs=[],
                outputs=[{"name": "out"}],
                capabilities=["source", "private_data"] if carries_private_data else ["source"],
                config_model=ProbeConfig,
                share_strategy="never",
                state_kind="runtime_resource",
                runtime_factory=Source,
            )

        source("probe.source", carries_private_data=private)
        if private:
            source("probe.public_source", carries_private_data=False)
        self.registry.register_operator(
            operator_id="probe.sink",
            inputs=[{"name": "in", "required": True}],
            outputs=[],
            capabilities=["origin_only", "sink"],
            config_model=ProbeConfig,
            share_strategy="never",
            runtime_factory=Sink,
        )

    def worker(self, path):
        worker = processing_server.ProcessingServerRuntime(
            config_store=store(path),
            services=ServiceRegistry(),
            operator_registry=self.registry,
            compiler=self.compiler,
            can_share_settings=can_share,
        )
        worker.start()
        return worker

    def payload(self, *pipelines, revision=1):
        settings = orchestrator._processing_settings_payload(
            AppSettings(extensions={"probe": {"revision": revision}}),
            can_share_settings=can_share,
            shareable_extension_ids=lambda: {"probe"},
        )
        return orchestrator._remote_config_payload(
            list(pipelines), settings_payload=settings, registry=self.registry
        )


def publish(worker, name, marker):
    worker._publish_processing_event(
        {
            "pipeline_name": name,
            "target_node_id": "sink",
            "packet": {"payload": {"marker": marker}},
        }
    )


@pytest.mark.parametrize(
    "private, cancel, revision",
    [(False, False, 1), (False, False, 2), (True, True, 2)],
    ids=["unchanged-settings", "candidate-settings", "cancel-private"],
)
def test_failed_preparation_preserves_authorized_runtime_and_replay(
    tmp_path, private, cancel, revision
):
    async def run():
        scene = Scenario(private=private)
        worker = scene.worker(tmp_path)
        original = scene.payload(pipeline("A"))
        try:
            await worker.apply_config(original)
            publish(worker, "A", 1)
            initial = worker.status()
            instance, epoch = initial["stream_instance_id"], initial["event_epoch"]
            worker.ack(1, event_epoch=epoch, stream_instance_id=instance)
            publish(worker, "A", 2)
            (source,) = scene.resources

            async def assert_authorized():
                assert await store(tmp_path).get_extension_settings("probe") == {"revision": 1}
                assert await source.store.get_extension_settings("probe") == {"revision": 1}
                assert source in scene.resources
                status = worker.status()
                assert status["pipelines"] == ["A"]
                assert (status["stream_instance_id"], status["event_epoch"]) == (instance, epoch)
                assert (
                    status["last_event_id"],
                    status["last_acked_event_id"],
                    status["replay_events"],
                ) == (2, 1, 1)
                if private:
                    event = json.loads(worker.next_private_event(1, instance))
                else:
                    (event,) = worker.replay_after(1, event_epoch=epoch)
                assert event["packet"]["payload"] == {"marker": 2}

            await worker.apply_config(original)
            await assert_authorized()

            # A candidate sees its own settings, but active operators and disk still serve A.
            request = scene.payload(pipeline("A"), pipeline("B"), revision=revision)
            task = asyncio.create_task(worker.apply_config(request))
            await asyncio.wait_for(scene.preparing.wait(), 3)

            try:
                assert ("B", revision) in scene.prepared
                await asyncio.wait_for(assert_authorized(), 3)
            finally:
                if cancel:
                    task.cancel()
                else:
                    scene.release.set()
                with pytest.raises(asyncio.CancelledError if cancel else RuntimeError):
                    await asyncio.wait_for(task, 3)
            await assert_authorized()
            assert scene.resources == {source}
            if revision == 1:
                assert scene.prepared == [("A", 1), ("B", 1)]
        finally:
            await worker.stop()
            assert not scene.resources

    asyncio.run(run())


def test_revoked_private_pipeline_is_retired_before_failed_replacement(tmp_path):
    async def run():
        scene = Scenario(private=True)
        worker = scene.worker(tmp_path)
        try:
            await worker.apply_config(scene.payload(pipeline("A")))
            publish(worker, "A", 1)
            instance = worker.status()["stream_instance_id"]
            assert worker.next_private_event(0, instance)
            task = asyncio.create_task(worker.apply_config(scene.payload(pipeline("B"))))
            await asyncio.wait_for(scene.preparing.wait(), 3)
            try:
                assert {item.name for item in scene.resources} == {"B"}
                assert worker.status()["stream_instance_id"] != instance
                assert worker.status()["replay_events"] == 0
                with pytest.raises(processing_server.ProcessingContinuityError):
                    worker.next_private_event(0, instance)
            finally:
                scene.release.set()
                with pytest.raises(RuntimeError, match="B.prepare"):
                    await asyncio.wait_for(task, 3)
            assert worker.status()["pipelines"] == []
            assert not scene.resources
        finally:
            await worker.stop()

    asyncio.run(run())


@pytest.mark.parametrize("revoke", [False, True])
def test_origin_retains_only_authorized_consumers_across_servers(tmp_path, monkeypatch, revoke):
    async def run():
        scene = Scenario()
        workers = {name: scene.worker(tmp_path / name) for name in ("east", "west")}
        closed = []
        legacy = set()
        pushes = []

        # Keep compilation, projection, acknowledgement and sink execution real on both sides.
        class LocalTransport:
            def __init__(self, *, base_url, **kwargs):
                self.name = urlsplit(base_url).hostname.removesuffix(".invalid")
                self.worker = workers[self.name]

            async def push_config(self, payload):
                pushes.append(self.name)
                return await self.worker.apply_config(payload)

            async def status(self):
                status = self.worker.status()
                if self.name in legacy:
                    for key in ("configuration_protocol", "confirmed_request", "applied_revision"):
                        status.pop(key)
                return status

            async def stream_events(self, **cursor):
                queue = self.worker.broadcaster.subscribe()
                try:
                    yield self.worker.ready_event()
                    for event in self.worker.replay_after(**cursor):
                        yield event
                    while True:
                        yield await queue.get()
                finally:
                    self.worker.broadcaster.unsubscribe(queue)

            async def ack(self, identifier, **kwargs):
                self.worker.ack(identifier, **kwargs)

            async def close(self):
                closed.append(self.name)

            async def release_config(self):
                await self.worker.release_config(self.worker.status()["stream_instance_id"])

        monkeypatch.setattr(orchestrator, "HttpProcessingTransport", LocalTransport)
        config = store(tmp_path / "origin")
        await config.replace_settings(AppSettings(extensions={"probe": {"revision": 1}}))
        for name in workers:
            await config.upsert_processing_server(
                ProcessingServer(id=name, name=name, kind="http", url=f"http://{name}.invalid")
            )
        for item in (pipeline("A"), pipeline("C", "west")):
            await config.create_pipeline(item)
        owner = orchestrator.PipelinesOrchestrator(
            config_store=config,
            operator_registry=scene.registry,
            compiler=scene.compiler,
            notifications=SimpleNamespace(upsert=lambda **kwargs: None),
            files_dir=config.paths.files_dir,
            can_share_settings=can_share,
            shareable_extension_ids=lambda: {"probe"},
        )

        async def deliver(names, marker):
            for name in names:
                publish(workers["west" if name == "C" else "east"], name, marker)
                assert await asyncio.wait_for(scene.effects.get(), 3) == (name, marker)

        try:
            await asyncio.wait_for(owner._reconcile(), 3)
            await deliver(("A", "C"), 1)
            originals = {name: handle.runtime for name, handle in owner._pipelines.items()}
            queues = dict(owner._inboxes)
            if revoke:
                await config.delete_pipeline("A")
            await config.create_pipeline(pipeline("B"))
            task = asyncio.create_task(owner._reconcile())
            await asyncio.wait_for(scene.preparing.wait(), 3)
            expected = ("C",) if revoke else ("A", "C")

            def assert_continuity():
                assert set(owner._pipelines) == set(owner._inboxes) == set(expected)
                for name in expected:
                    assert owner._pipelines[name].runtime is originals[name]
                    assert owner._inboxes[name] is queues[name]
                assert "west" not in closed

            try:
                assert_continuity()
                await deliver(expected, 2)
            finally:
                scene.release.set()
                await asyncio.wait_for(task, 3)
            assert_continuity()
            await deliver(expected, 3)
            assert owner.status()["last_error"]
            if not revoke:
                # An old processor may serve the existing plan. Never risk
                # dropping A to add B when transactional updates are unavailable.
                legacy.add("east")
                previous = list(pushes)
                await owner._reconcile()
                assert pushes == previous
                assert "Upgrade" in owner.status()["last_error"]
                assert_continuity()
                legacy.clear()

            scene.fail = False
            await asyncio.wait_for(owner._reconcile(), 3)
            assert not owner.status()["last_error"]
            assert set(owner._pipelines) == set(expected) | {"B"}
            assert pushes.count("west") == 1
            for name in expected:
                assert owner._pipelines[name].runtime is originals[name]
                assert owner._inboxes[name] is queues[name]
            await deliver((*expected, "B"), 4)

            west = workers["west"]
            await west.apply_config(scene.payload(pipeline("C", "west"), revision=3))
            await owner._reconcile()
            assert pushes.count("west") == 2
            assert await west._config_store.get_extension_settings("probe") == {"revision": 1}
            await west.apply_config(scene.payload(pipeline("C", "west"), pipeline("X", "west")))
            await owner._reconcile()
            assert pushes.count("west") == 3
            assert west.status()["pipelines"] == ["C"]
        finally:
            await owner.stop()
            for worker in workers.values():
                await worker.stop()
            assert not scene.resources
            assert scene.effects.empty()

    asyncio.run(run())


@pytest.mark.parametrize("initial", [True, False])
def test_cancel_during_publication_finishes_the_same_revision(tmp_path, monkeypatch, initial):
    async def run():
        scene = Scenario()
        worker = scene.worker(tmp_path)
        entered = asyncio.Event()
        release = asyncio.Event()
        try:
            if not initial:
                await worker.apply_config(scene.payload(pipeline("A")))
            # First boot creates an empty installation before any requested configuration.
            await worker._config_store.get_config()
            persist = worker._config_store._persist_locked

            async def persist_once(candidate):
                entered.set()
                await release.wait()
                return await persist(candidate)

            monkeypatch.setattr(worker._config_store, "_persist_locked", persist_once)
            payload = scene.payload(pipeline("A"), pipeline("C"), revision=2)
            request = asyncio.create_task(worker.apply_config(payload))
            await asyncio.wait_for(entered.wait(), 2)
            for _ in range(2):
                request.cancel()
                await asyncio.sleep(0)
            release.set()
            with pytest.raises(asyncio.CancelledError):
                await asyncio.wait_for(request, 2)
            status = worker.status()
            assert status["pipelines"] == ["A", "C"]
            assert status["applied_revision"]
            assert await store(tmp_path).get_extension_settings("probe") == {"revision": 2}
            confirmation = await worker.apply_config(payload)
            assert confirmation["applied_revision"] == status["applied_revision"]
            assert confirmation["stream_instance_id"] == status["stream_instance_id"]
            assert sorted(item.name for item in scene.resources) == ["A", "C"]
            assert len(scene.prepared) == 2
        finally:
            release.set()
            await worker.stop()
            assert not scene.resources

    asyncio.run(run())


def test_concurrent_local_edit_wins_over_an_unpublished_candidate(tmp_path):
    async def run():
        scene = Scenario()
        scene.fail = False
        worker = scene.worker(tmp_path)
        try:
            await worker.apply_config(scene.payload(pipeline("A")))
            original = worker.status()
            request = asyncio.create_task(worker.apply_config(
                scene.payload(pipeline("A"), pipeline("B"), revision=2)
            ))
            await asyncio.wait_for(scene.preparing.wait(), 2)
            await store(tmp_path).patch_extension_settings("probe", {"revision": 3})
            scene.release.set()
            with pytest.raises(ConfigRevisionConflictError):
                await asyncio.wait_for(request, 2)
            assert await store(tmp_path).get_extension_settings("probe") == {"revision": 3}
            assert worker.status()["pipelines"] == ["A"]
            assert worker.status()["last_event_id"] == 0
            assert worker.status()["applied_revision"] == original["applied_revision"]
            assert [item.name for item in scene.resources] == ["A"]
        finally:
            await worker.stop()

    asyncio.run(run())


@pytest.mark.parametrize("superseded", [False, True])
def test_lost_http_response_needs_confirmation_of_this_request(tmp_path, superseded):
    async def run():
        scene = Scenario()
        worker = scene.worker(tmp_path)
        attempts = []

        async def respond(request):
            if request.method == "GET":
                return httpx.Response(200, json=worker.status())
            attempts.append(request)
            await worker.apply_config(json.loads(request.content))
            if superseded:
                await worker.apply_config(scene.payload(pipeline("A"), revision=3))
            raise httpx.ReadError("lost response")

        transport = orchestrator.HttpProcessingTransport(base_url="http://127.0.0.1")
        transport._client = httpx.AsyncClient(transport=httpx.MockTransport(respond))
        try:
            payload = scene.payload(pipeline("A"))
            if superseded:
                with pytest.raises(httpx.ReadError):
                    await transport.push_config(payload)
            else:
                result = await transport.push_config(payload)
                assert result["applied_revision"] == worker.status()["applied_revision"]
                assert result["confirmed_request"] == json.loads(attempts[0].content)["config_request_id"]
            assert len(attempts) == 1
            assert scene.prepared == [("A", 1)]
        finally:
            await transport.close()
            await worker.stop()

    asyncio.run(run())


@pytest.mark.parametrize("private", [False, True])
def test_partial_revocation_clears_replay_and_keeps_the_authorized_source(tmp_path, private):
    async def run():
        scene = Scenario(private=private)
        worker = scene.worker(tmp_path)
        try:
            original = await worker.apply_config(scene.payload(pipeline("A"), pipeline("C")))
            first = next(source for source in scene.resources if source.name == "A")
            publish(worker, "C", 1)
            reordered = await worker.apply_config(scene.payload(pipeline("C"), pipeline("A")))
            assert original == reordered
            assert worker.status()["replay_events"] == 1

            request = asyncio.create_task(worker.apply_config(scene.payload(pipeline("A"), pipeline("B"))))
            await asyncio.wait_for(scene.preparing.wait(), 2)
            try:
                status = worker.status()
                assert status["pipelines"] == ["A"]
                assert status["stream_instance_id"] != original["stream_instance_id"]
                assert status["replay_events"] == 0
                assert status["private_stream"]["replay_bytes"] == 0
                assert {source.name for source in scene.resources} == {"A", "B"}
                publish(worker, "A", 2)
            finally:
                scene.release.set()
                with pytest.raises(RuntimeError, match="B.prepare"):
                    await asyncio.wait_for(request, 2)
            assert scene.resources == {first}
            assert worker.status()["replay_events"] == 1
            if private:
                with pytest.raises(processing_server.ProcessingContinuityError):
                    worker.next_private_event(0, original["stream_instance_id"])
                event = json.loads(worker.next_private_event(0, status["stream_instance_id"]))
            else:
                (event,) = worker.replay_after(0, event_epoch=status["event_epoch"])
            assert event["packet"]["payload"] == {"marker": 2}
        finally:
            await worker.stop()
            assert not scene.resources

    asyncio.run(run())


def test_disk_failure_disposes_only_the_candidate_and_allows_retry(tmp_path, monkeypatch):
    async def run():
        scene = Scenario()
        worker = scene.worker(tmp_path)
        try:
            original = await worker.apply_config(scene.payload(pipeline("A")))
            (first,) = scene.resources
            payload = scene.payload(pipeline("A"), pipeline("C"), revision=2)

            async def fail_write(candidate):
                raise ConfigWriteError()

            with monkeypatch.context() as write:
                write.setattr(worker._config_store, "_persist_locked", fail_write)
                with pytest.raises(ConfigWriteError):
                    await worker.apply_config(payload)
            assert await store(tmp_path).get_extension_settings("probe") == {"revision": 1}
            assert worker.status()["applied_revision"] == original["applied_revision"]
            assert scene.resources == {first}
            response = await worker.apply_config(payload)
            assert response["applied_revision"] != original["applied_revision"]
            assert await first.store.get_extension_settings("probe") == {"revision": 2}
            assert worker.status()["pipelines"] == ["A", "C"]
            assert len(scene.resources) == 2
        finally:
            await worker.stop()
            assert not scene.resources

    asyncio.run(run())


@asynccontextmanager
async def live_origin(tmp_path, monkeypatch):
    """Use the real authenticated configuration, stream and ACK routes on one event loop."""
    monkeypatch.setenv("TOPOSYNC_DATA_DIR", str(tmp_path / "worker"))
    monkeypatch.setenv("TOPOSYNC_PROCESSING_USERNAME", "test")
    monkeypatch.setenv("TOPOSYNC_PROCESSING_PASSWORD", "fixture-password")
    constructor = processing_server.ProcessingServerRuntime
    instances = []

    def initialize(**kwargs):
        scene = Scenario(private=True, registry=kwargs["operator_registry"])
        runtime = constructor(**{**kwargs, "can_share_settings": can_share})
        instances.append((scene, runtime))
        return runtime

    async def diagnostics(**kwargs):
        return {}

    monkeypatch.setattr(processing_server, "ProcessingServerRuntime", initialize)
    monkeypatch.setattr(processing_server, "collect_processing_server_diagnostics", diagnostics)
    app = processing_server.create_processing_app()
    ((scene, worker),) = instances
    worker.start()
    config = store(tmp_path / "origin")
    await config.replace_settings(AppSettings(extensions={"probe": {"revision": 1}}))
    owner = orchestrator.PipelinesOrchestrator(
        config_store=config,
        operator_registry=scene.registry,
        compiler=scene.compiler,
        notifications=SimpleNamespace(upsert=lambda **kwargs: None),
        files_dir=config.paths.files_dir,
        can_share_settings=can_share,
        shareable_extension_ids=lambda: {"probe"},
    )
    with socket.socket() as sock:
        sock.bind(("127.0.0.1", 0))
        await config.upsert_processing_server(ProcessingServer(
            id="east", name="East", kind="http", url=f"http://127.0.0.1:{sock.getsockname()[1]}",
            username="test", password="fixture-password",
        ))
        server = uvicorn.Server(uvicorn.Config(
            app, lifespan="off", access_log=False, log_level="warning", timeout_graceful_shutdown=2,
        ))
        task = asyncio.create_task(server.serve(sockets=[sock]))
        try:
            async with asyncio.timeout(4):
                while not server.started:
                    if task.done():
                        task.result()
                        raise RuntimeError("processing fixture did not start")
                    await asyncio.sleep(0.01)
            yield scene, worker, owner, config
        finally:
            scene.release.set()
            await owner.stop()
            server.should_exit = True
            await asyncio.wait_for(task, 5)
            await worker.stop()
            assert not scene.resources
            assert not worker.status()["private_stream"]["connections"]
            assert scene.effects.empty()


def test_private_partial_cutover_keeps_authorized_producer_and_delivery(tmp_path, monkeypatch):
    async def run():
        async with live_origin(tmp_path, monkeypatch) as (scene, worker, owner, config):
            for name in ("A", "C"):
                await config.create_pipeline(pipeline(name))
            await owner._reconcile()
            publish(worker, "A", 1)
            assert await asyncio.wait_for(scene.effects.get(), 2) == ("A", 1)
            original = next(item for item in scene.resources if item.name == "A")
            consumer = owner._pipelines["A"].runtime
            revoked = owner._inboxes["C"]
            previous = worker.status()["stream_instance_id"]
            await config.delete_pipeline("C")
            await config.create_pipeline(pipeline("B"))
            change = asyncio.create_task(owner._reconcile())
            try:
                await asyncio.wait_for(scene.preparing.wait(), 3)
                assert original in scene.resources
                assert worker.status()["pipelines"] == ["A"]
                assert worker.status()["stream_instance_id"] != previous
                with pytest.raises(processing_server.ProcessingContinuityError):
                    worker.next_private_event(0, previous)
                assert set(owner._inboxes) == {"A"}
                assert owner._pipelines["A"].runtime is consumer
                assert not (await revoked.put({"packet": {}}, timeout_s=0)).accepted
                publish(worker, "A", 2)
                assert await asyncio.wait_for(scene.effects.get(), 2) == ("A", 2)
            finally:
                scene.release.set()
                await asyncio.wait_for(change, 3)
            assert scene.resources == {original}
            assert owner.status()["servers"][0]["configuration_issue"] == "activation_failed"
            assert owner.status()["servers"][0]["affected_pipelines"] == ["B"]
            assert not owner._servers["east"].pump_task.done()
            publish(worker, "A", 3)
            assert await asyncio.wait_for(scene.effects.get(), 2) == ("A", 3)
            scene.fail = False
            await owner._reconcile()
            assert not owner.status()["last_error"]
            assert set(owner._inboxes) == {"A", "B"}
            assert scene.prepared.count(("A", 1)) == 1
            publish(worker, "B", 4)
            assert await asyncio.wait_for(scene.effects.get(), 2) == ("B", 4)

    asyncio.run(run())


def test_private_upgrade_preserves_live_public_stream_until_confirmed(tmp_path, monkeypatch):
    async def run():
        async with live_origin(tmp_path, monkeypatch) as (scene, worker, owner, config):
            public = pipeline("A")
            public.graph["nodes"][0]["operator"] = "probe.public_source"
            await config.create_pipeline(public)
            await owner._reconcile()
            publish(worker, "A", 1)
            assert await asyncio.wait_for(scene.effects.get(), 2) == ("A", 1)
            original, = scene.resources
            consumer = owner._pipelines["A"].runtime
            previous = worker.status()["stream_instance_id"]
            assert not worker.status()["private_stream"]["enabled"]
            await config.create_pipeline(pipeline("B"))
            change = asyncio.create_task(owner._reconcile())
            try:
                await asyncio.wait_for(scene.preparing.wait(), 3)
                assert worker.status()["stream_instance_id"] == previous
                assert original in scene.resources
                assert owner._pipelines["A"].runtime is consumer
                publish(worker, "A", 2)
                assert await asyncio.wait_for(scene.effects.get(), 2) == ("A", 2)
            finally:
                scene.release.set()
                await asyncio.wait_for(change, 3)
            assert scene.resources == {original}
            assert worker.status()["stream_instance_id"] == previous
            assert owner.status()["servers"][0]["configuration_issue"] == "activation_failed"
            assert owner.status()["servers"][0]["affected_pipelines"] == ["B"]

            scene.fail = False
            await asyncio.wait_for(owner._reconcile(), 3)
            assert not owner.status()["last_error"]
            assert worker.status()["private_stream"]["enabled"]
            assert worker.status()["stream_instance_id"] != previous
            for name in ("A", "B"):
                publish(worker, name, 3)
                assert await asyncio.wait_for(scene.effects.get(), 2) == (name, 3)
            assert worker.status()["private_stream"]["connections"] == 1

            await config.delete_pipeline("B")
            await asyncio.wait_for(owner._reconcile(), 3)
            assert not worker.status()["private_stream"]["enabled"]
            assert scene.resources == {original}
            publish(worker, "A", 4)
            assert await asyncio.wait_for(scene.effects.get(), 2) == ("A", 4)
            assert scene.prepared.count(("A", 1)) == 1

    asyncio.run(run())


@pytest.mark.parametrize("disable", [False, True])
def test_superseded_pending_flow_never_receives_packets(tmp_path, monkeypatch, disable):
    async def run():
        async with live_origin(tmp_path, monkeypatch) as (scene, worker, owner, config):
            scene.fail = False
            await config.create_pipeline(pipeline("A"))
            await owner._reconcile()
            first, = scene.resources
            original = owner._pipelines["A"].runtime
            await config.create_pipeline(pipeline("B"))
            admitted = []
            publish_origin = owner._publish_origin

            def observe(origin):
                admitted.append(origin.pipeline)
                publish_origin(origin)

            monkeypatch.setattr(owner, "_publish_origin", observe)
            change = asyncio.create_task(owner._reconcile())
            try:
                await asyncio.wait_for(scene.preparing.wait(), 3)
                updated = pipeline("B")
                updated.enabled = not disable
                updated.graph["nodes"][0]["config"]["name"] = "new-source"
                updated.graph["nodes"][1]["config"]["name"] = "new-target"
                await config.replace_pipeline("B", updated)
            finally:
                scene.release.set()
                await asyncio.wait_for(change, 4)

            assert admitted == ([] if disable else [updated])
            assert owner._pipelines["A"].runtime is original
            assert first in scene.resources
            assert worker.status()["pipelines"] == (["A"] if disable else ["A", "B"])
            assert {item.name for item in scene.resources} == ({"A"} if disable else {"A", "new-source"})
            assert not owner.status()["last_error"]
            publish(worker, "A", 12)
            assert await asyncio.wait_for(scene.effects.get(), 2) == ("A", 12)
            if not disable:
                publish(worker, "B", 13)
                assert await asyncio.wait_for(scene.effects.get(), 2) == ("new-target", 13)

    asyncio.run(run())


def test_late_exclusive_acquisition_failure_only_marks_the_unavailable_flow(tmp_path, monkeypatch):
    async def run():
        async with live_origin(tmp_path, monkeypatch) as (scene, worker, owner, config):
            scene.exclusive_users = {"C", "B"}
            for name in ("A", "C"):
                await config.create_pipeline(pipeline(name))
            await owner._reconcile()
            first = next(item for item in scene.resources if item.name == "A")
            await config.delete_pipeline("C")
            await config.create_pipeline(pipeline("B"))

            async def validate(item, snapshot):
                if item.name == "B":
                    scene.transitions.append(("validate", item.name))

            config.register_pipeline_activation_validator(validate)
            scene.release.set()
            await owner._reconcile()
            assert scene.transitions == [
                ("acquire", "C"), ("validate", "B"), ("release", "C"), ("acquire", "B"), ("release", "B"),
            ]
            assert scene.exclusive_owner is None
            assert scene.resources == {first}
            assert worker.status()["pipelines"] == ["A"]
            server = owner.status()["servers"][0]
            assert server["configuration_issue"] == "activation_failed"
            assert server["affected_pipelines"] == ["B"]
            assert "B.prepare" not in json.dumps(owner.status())
            publish(worker, "A", 12)
            assert await asyncio.wait_for(scene.effects.get(), 2) == ("A", 12)
            scene.fail = False
            await owner._reconcile()
            assert scene.exclusive_owner.name == "B"
            assert first in scene.resources
            assert not owner.status()["last_error"]
            assert owner.status()["servers"][0]["affected_pipelines"] == []
        assert scene.exclusive_owner is None

    asyncio.run(run())
