from __future__ import annotations

import asyncio
import logging
from pathlib import Path
from types import SimpleNamespace

import pytest

from toposync.extensions.base import run_extension_shutdown_callbacks
from toposync.runtime.config_store import ConfigStore, UserDataPaths
from toposync.runtime.services import ServiceRegistry
from toposync_ext_streaming import plugin
from toposync_ext_streaming.api.models import EXTENSION_ID, StreamingExtensionSettings
from toposync_ext_streaming.streaming.application import (
    StaleStreamingRevision,
    application_for,
    streaming_revision,
)
from toposync_ext_streaming.streaming.distributed_sync import DistributedSettingsSync
from toposync_ext_streaming.streaming.engine_manager import MediaMtxPortResolutionError
from toposync_ext_streaming.streaming.writer_bridge import StreamWriterBridge


class Engine:
    def __init__(self):
        self.running = False
        self.blocked = False
        self.waiting = False
        self.entered = asyncio.Event()
        self.release = asyncio.Event()
        self.release.set()
        self.commands = []
        self.busy = False

    async def stop(self):
        self.running = False

    async def get_status(self):
        return SimpleNamespace(running=self.running)

    async def command(self, name, settings, **options):
        assert not self.busy
        self.busy = True
        self.commands.append((name, settings.preferred_ports.rtsp))
        self.entered.set()
        try:
            await self.release.wait()
            if self.blocked:
                raise MediaMtxPortResolutionError(("private diagnostics",))
            self.running = settings.enabled and not self.waiting
            return await self.get_status()
        finally:
            self.busy = False

    async def ensure_running(self, settings, **options):
        return await self.command("ensure", settings, **options)

    async def apply_settings(self, settings, **options):
        return await self.command("apply", settings, **options)

    async def restart(self, settings, **options):
        return await self.command("restart", settings, **options)


def make_app(tmp_path: Path):
    paths = UserDataPaths(
        data_dir=tmp_path, config_path=tmp_path / "config.json", files_dir=tmp_path / "files"
    )
    store = ConfigStore(paths=paths)
    engine = Engine()
    app = SimpleNamespace(
        state=SimpleNamespace(config_store=store, streaming_engine_manager=engine)
    )
    return app, store, engine


async def configure(store, *, port=8554, enabled=True):
    data = {"engine": {"enabled": enabled, "preferred_ports": {"rtsp": port}}}
    await store.patch_extension_settings(EXTENSION_ID, data)
    return streaming_revision(StreamingExtensionSettings.model_validate(data), "local")


def test_superseded_application_converges_before_confirming_and_serializes_restart(tmp_path: Path):
    async def run():
        app, store, engine = make_app(tmp_path)
        application = application_for(app)
        assert application_for(app) is application
        first_revision = await configure(store)
        engine.release.clear()
        first = asyncio.create_task(application.apply())
        await asyncio.wait_for(engine.entered.wait(), 2)
        latest = await asyncio.wait_for(configure(store, port=8555), 2)
        assert latest != first_revision
        second = asyncio.create_task(application.apply())
        restarting = asyncio.create_task(application.apply(force_restart=True))
        pending = await asyncio.wait_for(application.status(), 2)
        assert pending.application_reason == "applying"
        assert pending.desired_revision == latest and not pending.confirmed
        engine.release.set()
        for result in await asyncio.gather(first, second, restarting):
            assert result.confirmed and result.applied_revision == latest
        assert engine.commands == [("ensure", 8554), ("apply", 8555), ("restart", 8555)]
        with pytest.raises(StaleStreamingRevision):
            await application.apply(expected_revision=first_revision)
        assert (await application.apply(expected_revision=latest)).confirmed
        assert len(engine.commands) == 3
        await application.close()

    asyncio.run(run())


def test_backoff_and_failed_revision_require_real_confirmation(tmp_path: Path, caplog):
    async def run():
        app, store, engine = make_app(tmp_path)
        application = application_for(app)
        await configure(store)
        engine.waiting = True
        result = await application.apply()
        assert not result.confirmed and result.application_reason == "waiting_recovery"
        engine.waiting = False
        assert (await application.apply()).confirmed
        engine.blocked = True
        latest = await configure(store, port=8555)
        for _ in range(2):
            assert not (await application.apply()).confirmed
        failed = await application.status()
        assert engine.running and failed.application_state == "failed"
        assert failed.application_reason == "port_blocked" and failed.applied_revision != latest
        engine.blocked = False
        assert (await application.apply(expected_revision=latest)).confirmed
        engine.running = False
        assert not (await application.status()).confirmed
        assert (await application.apply()).confirmed
        await configure(store, enabled=False)
        stopped = await application.apply()
        assert stopped.confirmed and stopped.application_state == "stopped" and not engine.running
        assert "private diagnostics" not in caplog.text
        assert caplog.text.count("port_blocked") == 1

    with caplog.at_level(logging.INFO):
        asyncio.run(run())


@pytest.mark.parametrize("check", ["apply", "status"])
def test_health_check_cannot_confirm_revision_replaced_during_probe(tmp_path, check):
    async def run():
        app, store, engine = make_app(tmp_path)
        await configure(store)
        service = application_for(app)
        assert (await service.apply()).confirmed
        entered, release = asyncio.Event(), asyncio.Event()
        get_status = engine.get_status

        async def delayed_status():
            engine.get_status = get_status
            entered.set()
            await release.wait()
            return await get_status()

        engine.get_status = delayed_status
        probe = asyncio.create_task(getattr(service, check)())
        await asyncio.wait_for(entered.wait(), 2)
        latest = await configure(store, port=8556)
        if check == "status":
            assert (await service.apply()).confirmed
        release.set()
        result = await probe
        assert result.desired_revision == latest
        assert not result.confirmed or result.applied_revision == latest
        assert (await service.status()).applied_revision == latest

    asyncio.run(run())


def test_maintenance_is_exclusive_and_reads_latest_settings_before_start(tmp_path):
    async def run():
        app, store, engine = make_app(tmp_path)
        await configure(store)
        service = application_for(app)
        assert (await service.apply()).confirmed
        cleaning, release = asyncio.Event(), asyncio.Event()

        async def clean():
            await engine.stop()
            cleaning.set()
            await release.wait()

        reclaim = asyncio.create_task(service.apply(before_apply=clean))
        await asyncio.wait_for(cleaning.wait(), 2)
        latest = await configure(store, port=8556)
        writer = asyncio.create_task(service.apply())
        await asyncio.sleep(0)
        assert not engine.running and not writer.done()
        release.set()
        assert all(
            result.applied_revision == latest for result in await asyncio.gather(reclaim, writer)
        )
        assert engine.commands == [("ensure", 8554), ("apply", 8556)]

    asyncio.run(run())


def test_processing_sync_discards_delayed_response_and_keeps_newer_commit(tmp_path):
    async def run():
        app, store, engine = make_app(tmp_path)
        app.state.streaming_server_id = "edge"
        service = application_for(app)
        sync = DistributedSettingsSync(
            config_store=store,
            application=service,
            logger=logging.getLogger(__name__),
            host_server_id="edge",
            core_base_url="http://core.invalid",
        )
        await configure(store)

        async def delayed_settings():
            await configure(store, port=8666)
            return {"engine": {"enabled": True, "preferred_ports": {"rtsp": 8444}}}

        sync._fetch_remote_settings = delayed_settings
        result = await sync.sync_once()
        assert result.engine.preferred_ports.rtsp == 8666
        assert engine.commands == [("ensure", 8666)]
        assert (await service.status()).host_server_id == "edge"
        assert (await ConfigStore(paths=store.paths).get_extension_settings(EXTENSION_ID))[
            "engine"
        ]["preferred_ports"]["rtsp"] == 8666

    asyncio.run(run())


def test_processing_startup_and_writer_share_one_application_and_refresh_cache(
    tmp_path, monkeypatch
):
    from fastapi import FastAPI

    async def scenario():
        _, store, engine = make_app(tmp_path)
        app = FastAPI()
        app.state.config_store = store
        payload = {
            "engine": {"enabled": True},
            "transmissions": [
                {"id": "front", "path": "front", "host_server_id": "edge"},
                {"id": "elsewhere", "path": "elsewhere", "host_server_id": "local"},
            ],
        }

        async def get_settings(_self):
            return payload

        async def skip_background_task(_self):
            return None

        monkeypatch.setenv("TOPOSYNC_ROLE", "processing")
        monkeypatch.setenv("TOPOSYNC_PROCESSING_SERVER_ID", "edge")
        monkeypatch.setenv("TOPOSYNC_STREAMING_SYNC_CORE_URL", "http://core.invalid")
        monkeypatch.setattr(plugin, "MediaMtxEngineManager", lambda **kwargs: engine)
        monkeypatch.setattr(DistributedSettingsSync, "_fetch_remote_settings", get_settings)
        monkeypatch.setattr(DistributedSettingsSync, "start", skip_background_task)
        monkeypatch.setattr(StreamWriterBridge, "start", skip_background_task)
        bus = SimpleNamespace(on=lambda *args, **kwargs: None)
        await plugin.StreamingExtension().setup(app, bus=bus, services=ServiceRegistry())
        try:
            writer = app.state.streaming_writer_bridge
            sync = app.state.streaming_settings_sync
            service = application_for(app)
            assert writer._application is sync._application is service
            assert engine.commands == [("ensure", 8554)]
            writer._monotonic = lambda: 100.0
            assert {row["transmission_id"] for row in (await writer.snapshot())["targets"]} == {
                "front"
            }
            before = store.paths.config_path.stat().st_mtime_ns
            await sync.sync_once()
            assert store.paths.config_path.stat().st_mtime_ns == before
            assert len(engine.commands) == 1
            payload["transmissions"] = []
            await sync.sync_once()
            assert (await writer.snapshot())["targets"] == []
            assert len(engine.commands) == 2
            assert (await service.status()).confirmed
        finally:
            await run_extension_shutdown_callbacks(app)
        assert not engine.running
        assert not (await service.apply()).confirmed

    asyncio.run(scenario())
