from __future__ import annotations

import logging
import os
from functools import partial

from fastapi import FastAPI

from toposync.extensions import BaseExtension, register_extension_shutdown_callback
from toposync.runtime.config_store import ConfigStore
from toposync.runtime.event_bus import EventBus
from toposync.runtime.pipelines.operator_registry import OperatorRegistry
from toposync.runtime.services import ServiceRegistry

from .api.models import EXTENSION_ID, normalize_server_id
from .api.routes import (
    create_streaming_router,
    ensure_streaming_settings_defaults,
    prepare_camera_publications,
    reconcile_streaming_publications_for_app,
)
from .pipelines import register_streaming_pipeline_operators
from .streaming.application import StreamingApplication, application_for
from .streaming.distributed_sync import DistributedSettingsSync
from .streaming.engine_manager import MediaMtxEngineManager
from .streaming.go2rtc_manager import Go2RtcSidecarManager
from .streaming.ingest_auth import CameraIngestCredentialStore
from .streaming.ingest_resolver import CameraIngestResolver, configured_ingest_blocker
from .streaming.jsmpeg_manager import JsmpegSessionManager
from .streaming.playback_events import PlaybackEventStore
from .streaming.publisher_manager import PublisherManager
from .streaming.runtime_state import TransmissionRuntimeState
from .streaming.writer_bridge import StreamWriterBridge

logger = logging.getLogger("toposync.extensions.streaming")


class StreamingExtension(BaseExtension):
    def __init__(self) -> None:
        super().__init__(package="toposync_ext_streaming")

    def settings_authorization_requirements(
        self, *, current_settings: object, proposed_settings: object,
    ) -> list[dict[str, str]]:
        if current_settings == proposed_settings:
            return []
        return [{
            "action": "core:extension:settings:write",
            "resource_type": "core:extension",
            "resource_selector": EXTENSION_ID,
        }]

    def capabilities(self) -> dict[str, object]:
        return {
            "auth": {
                "action": "core:extension:use",
                "resource_type": "core:extension",
                # The core auth guard protects interactive routes for this extension.
                # The `/api/streams/distributed/settings/*` endpoint is used for internal sync (processing -> core)
                # and has dedicated auth (service Basic) in the core, therefore it is excluded from this list.
                "api_prefixes": [
                    "/api/streams/settings",
                    "/api/streams/engine",
                    "/api/streams/mse",
                    "/api/streams/jsmpeg",
                    "/api/streams/transmissions",
                    "/api/streams/runtime",
                    "/api/streams/wizard",
                    "/api/streams/internal",
                ],
            }
        }

    async def setup(self, app: FastAPI, *, bus: EventBus, services: ServiceRegistry) -> None:  # noqa: ARG002
        app.include_router(create_streaming_router())

        runtime_state = None
        config_store = getattr(app.state, "config_store", None)
        if isinstance(config_store, ConfigStore):
            server_id = _resolve_streaming_server_id()
            app.state.streaming_server_id = server_id
            if str(os.getenv("TOPOSYNC_ROLE") or "").strip().lower() == "processing" and server_id == "local":
                logger.warning(
                    "Streaming extension is running on processing role with server_id='local'. "
                    "Set TOPOSYNC_PROCESSING_SERVER_ID to enable distributed host routing."
                )
            await ensure_streaming_settings_defaults(config_store)
            config_store.register_extension_settings_dependency(
                EXTENSION_ID, "com.toposync.cameras",
                partial(prepare_camera_publications, current_server_id=server_id),
            )

            engine_manager = MediaMtxEngineManager(data_dir=config_store.paths.data_dir)
            register_extension_shutdown_callback(app, engine_manager.stop)
            mse_sidecar_manager = Go2RtcSidecarManager(data_dir=config_store.paths.data_dir)
            register_extension_shutdown_callback(app, mse_sidecar_manager.stop)
            ingest_credential_store = CameraIngestCredentialStore(data_dir=config_store.paths.data_dir)
            runtime_state = TransmissionRuntimeState()
            playback_event_store = PlaybackEventStore(retention_seconds=900.0, max_events=500)
            publisher_manager = PublisherManager(data_dir=config_store.paths.data_dir, logger=logger, host_id=server_id)
            app.state.streaming_engine_manager = engine_manager
            app.state.streaming_ingest_credential_store = ingest_credential_store
            application = application_for(app)
            register_extension_shutdown_callback(app, application.close)
            writer_bridge = StreamWriterBridge(
                application=application,
                config_store=config_store,
                engine_manager=engine_manager,
                runtime_state=runtime_state,
                publisher_manager=publisher_manager,
                logger=logger,
                host_server_id=server_id,
                services=services,
            )
            register_extension_shutdown_callback(app, writer_bridge.stop)
            jsmpeg_session_manager = JsmpegSessionManager(
                data_dir=config_store.paths.data_dir,
                runtime_state=runtime_state,
                logger=logger,
            )
            register_extension_shutdown_callback(app, jsmpeg_session_manager.stop_all)

            app.state.streaming_mse_sidecar_manager = mse_sidecar_manager
            app.state.streaming_runtime_state = runtime_state
            app.state.streaming_jsmpeg_session_manager = jsmpeg_session_manager
            app.state.streaming_playback_event_store = playback_event_store
            app.state.streaming_publisher_manager = publisher_manager
            app.state.streaming_writer_bridge = writer_bridge
            app.state.streaming_settings_sync = None

            distributed_sync = _build_distributed_settings_sync(
                config_store=config_store,
                application=application,
                logger=logger,
                server_id=server_id,
            )
            if distributed_sync is not None and distributed_sync.enabled:
                register_extension_shutdown_callback(app, distributed_sync.stop)
                app.state.streaming_settings_sync = distributed_sync
                try:
                    await distributed_sync.sync_once()
                except Exception as exc:
                    logger.warning("Streaming settings sync failed on startup. error_class=%s", type(exc).__name__)
                    await application.apply()
            else:
                await application.apply()

            await writer_bridge.start()

            async def _resolve_camera_ingest_source(
                *,
                camera_id: str,
                source_id: str = "",
                consumer_server_id: str | None = None,
            ) -> dict[str, object] | None:
                cid = str(camera_id or "").strip()
                if not cid:
                    return None
                resolver = CameraIngestResolver(
                    application=application,
                    config_store=config_store,
                    engine_manager=engine_manager,
                    credential_store=ingest_credential_store,
                    host_server_id=server_id,
                    logger=logger,
                )
                resolution = await resolver.resolve(
                    camera_id=cid,
                    source_id=source_id,
                    consumer_server_id=consumer_server_id or server_id,
                )
                return resolution.model_dump(mode="json")

            async def _resolve_camera_ingest_rtsp_url(*, camera_id: str) -> str | None:
                resolution = await _resolve_camera_ingest_source(camera_id=camera_id)
                if not isinstance(resolution, dict):
                    return None
                if resolution.get("blocking_errors"):
                    return None
                resolved_url = str(resolution.get("rtsp_url") or "").strip()
                return resolved_url or None

            async def _streaming_demand_snapshot(
                *,
                transmission_id: str,
                output_id: str = "",
                quality_profile_id: str = "",
            ) -> dict[str, object]:
                return await writer_bridge.get_transmission_demand_snapshot(
                    transmission_id,
                    output_id=output_id,
                    quality_profile_id=quality_profile_id,
                )

            services.register("streaming.ingest.config_blocker", configured_ingest_blocker)
            services.register("streaming.ingest.resolve_camera_source", _resolve_camera_ingest_source)
            services.register("streaming.ingest.resolve_rtsp_url", _resolve_camera_ingest_rtsp_url)
            services.register("streaming.demand.snapshot", _streaming_demand_snapshot)

            if distributed_sync is not None and distributed_sync.enabled:
                await distributed_sync.start()

        async def _reconcile_after_pipeline_change(_payload: object, _context: dict[str, object]) -> None:
            try:
                await reconcile_streaming_publications_for_app(app)
            except Exception as exc:
                logger.warning("Streaming publication reconciliation failed. error_class=%s", type(exc).__name__)

        bus.on("core.pipeline.saved", _reconcile_after_pipeline_change, priority=0)
        bus.on("core.pipeline.deleted", _reconcile_after_pipeline_change, priority=0)

        registry = getattr(app.state, "pipeline_operator_registry", None)
        if isinstance(registry, OperatorRegistry):
            register_streaming_pipeline_operators(registry, runtime_state=runtime_state)


def _resolve_streaming_server_id() -> str:
    role = str(os.getenv("TOPOSYNC_ROLE") or "").strip().lower()
    if role == "processing":
        return normalize_server_id(
            os.getenv("TOPOSYNC_PROCESSING_SERVER_ID"),
            fallback="local",
        )
    return "local"


def _build_distributed_settings_sync(
    *,
    config_store: ConfigStore,
    application: StreamingApplication,
    logger: logging.Logger,
    server_id: str,
) -> DistributedSettingsSync | None:
    core_url = str(
        os.getenv("TOPOSYNC_STREAMING_SYNC_CORE_URL")
        or os.getenv("TOPOSYNC_CORE_URL")
        or ""
    ).strip()
    if not core_url:
        return None

    poll_interval_s = _env_float("TOPOSYNC_STREAMING_SYNC_INTERVAL_SECONDS", 5.0)
    timeout_s = _env_float("TOPOSYNC_STREAMING_SYNC_TIMEOUT_SECONDS", 5.0)
    bearer_token = str(os.getenv("TOPOSYNC_STREAMING_SYNC_BEARER_TOKEN") or "").strip()
    username = str(os.getenv("TOPOSYNC_STREAMING_SYNC_USERNAME") or "").strip()
    password = str(os.getenv("TOPOSYNC_STREAMING_SYNC_PASSWORD") or "").strip()

    return DistributedSettingsSync(
        config_store=config_store,
        application=application,
        logger=logger,
        host_server_id=server_id,
        core_base_url=core_url,
        poll_interval_s=poll_interval_s,
        timeout_s=timeout_s,
        bearer_token=bearer_token,
        username=username,
        password=password,
    )


def _env_float(name: str, default: float) -> float:
    raw = str(os.getenv(name) or "").strip()
    if not raw:
        return float(default)
    try:
        return float(raw)
    except Exception:
        return float(default)
