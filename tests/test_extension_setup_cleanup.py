"""Exercise partial extension startup without opening cameras, sockets or models."""

import asyncio
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock

import pytest
from fastapi import FastAPI

from toposync.extensions import run_extension_shutdown_callbacks
from toposync.extensions.setup import extension_setup
from toposync.runtime.config_store import ConfigStore, UserDataPaths
from toposync.runtime.event_bus import EventBus
from toposync.runtime.pipelines.operator_registry import OperatorRegistry
from toposync.runtime.pipelines.runtime import Lifecycle, Packet
from toposync.runtime.services import ServiceRegistry
from toposync_ext_streaming import plugin as streaming
from toposync_ext_vision import plugin as vision
from toposync_ext_vision.visual_state import preview, publication


def configured_app(directory):
    app = FastAPI()
    app.state.config_store = ConfigStore(paths=UserDataPaths(
        data_dir=directory, config_path=directory / "config.json", files_dir=directory / "files",
    ))
    app.state.pipeline_operator_registry = OperatorRegistry()
    return app


def test_vision_releases_preview_even_if_another_cleanup_fails(monkeypatch):
    async def scenario():
        app = FastAPI()
        runner = SimpleNamespace(shutdown=AsyncMock())
        states = SimpleNamespace(close=Mock(side_effect=RuntimeError("simulated cleanup failure")))
        monkeypatch.setattr(preview, "VisualStatePreviewRunner", lambda: runner)
        monkeypatch.setattr(publication, "VisualStatePublication", lambda: states)
        services = ServiceRegistry()
        services.register("vision.visual_states", lambda: "existing")
        with pytest.raises(ValueError, match="vision.visual_states"):
            async with extension_setup(app, vision.EXTENSION_ID) as staged:
                await vision.VisionExtension().setup(staged, bus=EventBus(), services=services)
        assert await services.call("vision.visual_states") == "existing"
        await run_extension_shutdown_callbacks(app)
        states.close.assert_called_once_with()
        runner.shutdown.assert_awaited_once_with()

    asyncio.run(scenario())


@pytest.mark.parametrize("retention", [False, True])
@pytest.mark.parametrize("replace_callback", [False, True])
def test_vision_releases_only_its_own_notification_hook(tmp_path, retention, replace_callback):
    async def scenario():
        app = configured_app(tmp_path)
        previous = AsyncMock()
        notifications = SimpleNamespace(invalidate_occurrence_derivatives=previous)
        app.state.notifications = notifications
        services, bus = ServiceRegistry(), EventBus()
        expected = AsyncMock() if replace_callback else previous
        with pytest.raises(RuntimeError, match="late setup failure"):
            async with extension_setup(app, vision.EXTENSION_ID, retention=retention) as staged:
                extension = vision.VisionExtension()
                if retention:
                    await extension.setup_retention(staged)
                else:
                    await extension.setup(staged, bus=bus, services=services)
                task = extension._identity_maintenance_task
                assert not task.done()
                assert notifications.invalidate_occurrence_derivatives is not previous
                if replace_callback:
                    notifications.invalidate_occurrence_derivatives = expected
                raise RuntimeError("late setup failure")
        assert task.done()
        assert notifications.invalidate_occurrence_derivatives is expected
        assert services.list_ids() == []

        # The failed attempt must not leave the resource guard or the gallery worker installed.
        recovered = vision.VisionExtension()
        async with extension_setup(app, vision.EXTENSION_ID, retention=retention) as staged:
            if retention:
                await recovered.setup_retention(staged)
            else:
                await recovered.setup(staged, bus=bus, services=services)
        active = recovered._identity_maintenance_task
        assert not active.done()
        assert ("vision.visual_states" in services.list_ids()) is not retention
        await run_extension_shutdown_callbacks(app)
        assert active.done()
        assert notifications.invalidate_occurrence_derivatives is expected

    asyncio.run(scenario())


@pytest.fixture
def streaming_app(tmp_path, monkeypatch):
    monkeypatch.setattr(streaming, "ensure_streaming_settings_defaults", AsyncMock())
    monkeypatch.setattr(streaming, "CameraIngestCredentialStore", Mock())
    monkeypatch.setattr(streaming, "MediaMtxEngineManager", Mock(return_value=AsyncMock()))
    monkeypatch.setattr(streaming, "Go2RtcSidecarManager", Mock(return_value=AsyncMock()))
    monkeypatch.setattr(streaming, "JsmpegSessionManager", Mock(return_value=AsyncMock()))
    monkeypatch.setattr(streaming, "StreamWriterBridge", Mock(return_value=AsyncMock()))
    monkeypatch.setattr(streaming, "application_for", Mock(return_value=AsyncMock()))
    sync = SimpleNamespace(enabled=True, sync_once=AsyncMock(), start=AsyncMock(), stop=AsyncMock())
    monkeypatch.setattr(streaming, "_build_distributed_settings_sync", Mock(return_value=sync))
    return lambda: configured_app(tmp_path)


@pytest.mark.parametrize("failure", ["apply", "writer", "service", "sync"])
def test_streaming_stops_started_components_after_partial_setup(streaming_app, failure):
    async def scenario():
        app = streaming_app()
        writer = streaming.StreamWriterBridge.return_value
        sync = streaming._build_distributed_settings_sync.return_value
        services = ServiceRegistry()
        if failure == "apply":
            sync.sync_once.side_effect = RuntimeError("simulated synchronization failure")
            streaming.application_for.return_value.apply.side_effect = ValueError("simulated apply failure")
        elif failure == "writer":
            writer.start.side_effect = ValueError("simulated writer failure")
        elif failure == "service":
            services.register("streaming.demand.snapshot", lambda: "existing")
        else:
            sync.start.side_effect = ValueError("simulated sync failure")
            sync.stop.side_effect = RuntimeError("simulated cleanup failure")
        original = services.list_ids()
        with pytest.raises(ValueError, match="simulated .* failure|streaming.demand.snapshot"):
            async with extension_setup(app, "com.toposync.streaming") as staged:
                await streaming.StreamingExtension().setup(staged, bus=EventBus(), services=services)
        assert services.list_ids() == original
        assert not hasattr(app.state, "streaming_runtime_state")
        await run_extension_shutdown_callbacks(app)
        sync.stop.assert_awaited_once_with()
        writer.stop.assert_awaited_once_with()
        streaming.application_for.return_value.close.assert_awaited_once_with()
        streaming.JsmpegSessionManager.return_value.stop_all.assert_awaited_once_with()
        streaming.Go2RtcSidecarManager.return_value.stop.assert_awaited_once_with()
        streaming.MediaMtxEngineManager.return_value.stop.assert_awaited_once_with()

    asyncio.run(scenario())


def test_streaming_publishers_belong_to_their_own_application(streaming_app):
    async def scenario():
        first, second = streaming_app(), streaming_app()
        for app in (first, second):
            async with extension_setup(app, "com.toposync.streaming") as staged:
                await streaming.StreamingExtension().setup(staged, bus=EventBus(), services=ServiceRegistry())
            app.state.streaming_runtime_state.close_writer = AsyncMock()
        try:
            operator = first.state.pipeline_operator_registry.get("stream.publish_video")
            publisher = operator.runtime_factory({"transmission_id": "test"}, None)
            await publisher.process_packet(
                Packet.create(stream_id="synthetic", lifecycle=Lifecycle.CLOSE),
                SimpleNamespace(pipeline_name="test", node_id="publish"),
            )
            first.state.streaming_runtime_state.close_writer.assert_awaited_once_with(
                transmission_id="test", writer_id="test:publish"
            )
            second.state.streaming_runtime_state.close_writer.assert_not_awaited()
        finally:
            await run_extension_shutdown_callbacks(second)
            await run_extension_shutdown_callbacks(first)

    asyncio.run(scenario())
