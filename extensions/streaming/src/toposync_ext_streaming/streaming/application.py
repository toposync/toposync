"""Serialize local MediaMTX changes independently of configuration-file writes."""

from __future__ import annotations

import asyncio
import hashlib
import json
import logging
import time
from collections.abc import Awaitable, Callable
from dataclasses import dataclass, field
from typing import Any

from toposync.runtime.config_store import AppSettings, ConfigStore

from ..api.models import (
    EXTENSION_ID,
    StreamingDestinationStatus,
    StreamingExtensionSettings,
    list_engine_paths_for_host,
    list_path_read_auth_for_host,
    normalize_server_id,
    parse_streaming_settings,
)
from .camera_ingest import (
    CameraIngestDefinition,
    build_camera_ingest_definitions,
    build_camera_ingest_path_auth,
    build_camera_ingest_path_configs,
)
from .engine_manager import MediaMtxEngineManager, MediaMtxEngineStatus, MediaMtxPortResolutionError
from .ingest_auth import CameraIngestCredentialStore
from .mediamtx_config import MediaMTXPathAuth

logger = logging.getLogger(__name__)


class StaleStreamingRevision(RuntimeError):
    """The requested revision no longer represents the desired settings."""


class StreamingApplicationStatus(StreamingDestinationStatus):
    @property
    def confirmed(self) -> bool:
        return (
            self.application_state in ("applied", "stopped")
            and self.desired_revision == self.applied_revision
        )


def settings_for_host(
    settings: StreamingExtensionSettings, host_server_id: str
) -> StreamingExtensionSettings:
    host = normalize_server_id(host_server_id)
    return settings.model_copy(
        update={
            "transmissions": [
                t for t in settings.transmissions if normalize_server_id(t.host_server_id) == host
            ],
            "camera_live_views": [
                v
                for v in settings.camera_live_views
                if normalize_server_id(v.host_server_id) == host
            ],
        }
    )


def streaming_revision(settings: StreamingExtensionSettings, host_server_id: str) -> str:
    host = normalize_server_id(host_server_id)
    projection = settings_for_host(settings, host).model_dump(mode="json")
    canonical = json.dumps([host, projection], sort_keys=True, separators=(",", ":"))
    return hashlib.sha256(canonical.encode()).hexdigest()


@dataclass(frozen=True, slots=True, repr=False)
class StreamingPlan:
    # Input URLs can change outside the streaming extension. Compare them privately.
    revision: str
    ingest: dict[str, CameraIngestDefinition]
    settings: StreamingExtensionSettings = field(compare=False)
    source: AppSettings = field(compare=False)


class StreamingApplication:
    def __init__(
        self,
        *,
        config_store: ConfigStore,
        engine_manager: MediaMtxEngineManager | None,
        host_server_id: str,
        credential_store: CameraIngestCredentialStore | None = None,
    ) -> None:
        self._store = config_store
        self._engine = engine_manager
        self._credentials = credential_store
        self._host = normalize_server_id(host_server_id)
        self._lock = asyncio.Lock()
        self._closed = False
        self._cached: StreamingPlan | None = None
        self._attempted: StreamingPlan | None = None
        self._result: StreamingApplicationStatus | None = None
        self._attempt = 0
        self._last_failure: str | None = None

    async def plan(self, *, runtime: bool = False) -> StreamingPlan:
        if runtime and isinstance(self._store, ConfigStore):
            source = (await self._store.get_runtime_snapshot()).settings
        else:
            source = await self._store.get_settings()
        if self._cached is None or self._cached.source is not source:
            settings = parse_streaming_settings(source.extensions.get(EXTENSION_ID))
            self._cached = StreamingPlan(
                revision=streaming_revision(settings, self._host),
                settings=settings_for_host(settings, self._host),
                source=source,
                ingest=build_camera_ingest_definitions(
                    app_settings=source,
                    ingest_settings=settings.camera_ingest,
                    host_server_id=self._host,
                ),
            )
        return self._cached

    def _pending(self, plan: StreamingPlan, reason: str) -> StreamingApplicationStatus:
        return StreamingApplicationStatus(
            host_server_id=self._host,
            desired_revision=plan.revision,
            applied_revision=None,
            application_state="pending",
            application_reason=reason,
        )

    def confirmed_for(self, plan: StreamingPlan) -> bool:
        return (
            not self._closed
            and not self._lock.locked()
            and self._attempted == plan
            and self._result is not None
            and self._result.confirmed
        )

    async def status(self) -> StreamingApplicationStatus:
        plan = await self.plan()
        if self._lock.locked():
            return self._pending(plan, "applying")
        if self._closed or self._engine is None:
            return self._pending(plan, "engine_unavailable")
        result = self._result
        if result is None or self._attempted != plan:
            return self._pending(plan, "unconfirmed")
        if result.confirmed:
            try:
                status = await self._engine.get_status()
            except Exception:
                return self._pending(await self.plan(), "engine_unavailable")
            current = await self.plan()
            if self._lock.locked():
                return self._pending(current, "applying")
            if result is not self._result or current != plan:
                return self._pending(current, "unconfirmed")
            if status.running != plan.settings.engine.enabled:
                return self._pending(plan, "waiting_recovery")
        return result

    async def apply(
        self,
        *,
        expected_revision: str | None = None,
        force_restart: bool = False,
        before_apply: Callable[[], Awaitable[object]] | None = None,
    ) -> StreamingApplicationStatus:
        joined = self._lock.locked()
        async with self._lock:
            plan = await self.plan()
            if expected_revision is not None and expected_revision != plan.revision:
                raise StaleStreamingRevision()
            if self._engine is None or self._closed:
                return self._pending(plan, "engine_unavailable")

            if (
                not force_restart
                and before_apply is None
                and self._attempted == plan
                and self._result
            ):
                if joined:
                    return self._result
                if self._result.confirmed:
                    try:
                        actual = await self._engine.get_status()
                    except Exception:
                        actual = None
                    current = await self.plan()
                    if expected_revision is not None and expected_revision != current.revision:
                        raise StaleStreamingRevision()
                    if (
                        current == plan
                        and actual is not None
                        and actual.running == plan.settings.engine.enabled
                    ):
                        return self._result
                    plan = current

            # Bound convergence under continuous writes. The next bridge tick can resume it.
            for _ in range(3):
                previous = self._attempted
                self._attempted = plan
                self._result = None
                self._attempt += 1
                started = time.monotonic()
                error = None
                try:
                    if before_apply is not None:
                        await before_apply()
                        plan = await self.plan()
                        self._attempted = plan
                    status = await self._apply_engine(plan, previous, force_restart=force_restart)
                    if status.running == plan.settings.engine.enabled:
                        result = StreamingApplicationStatus(
                            host_server_id=self._host,
                            desired_revision=plan.revision,
                            applied_revision=plan.revision,
                            application_state="applied" if status.running else "stopped",
                        )
                    else:
                        result = self._pending(plan, "waiting_recovery")
                except Exception as exc:
                    error = type(exc).__name__
                    if isinstance(exc, MediaMtxPortResolutionError):
                        reason = "port_blocked"
                    elif isinstance(exc, FileNotFoundError):
                        reason = "engine_unavailable"
                    else:
                        reason = "apply_failed"
                    result = StreamingApplicationStatus(
                        host_server_id=self._host,
                        desired_revision=plan.revision,
                        applied_revision=None,
                        application_state="failed",
                        application_reason=reason,
                    )

                try:
                    current = await self.plan()
                except (ValueError, RuntimeError):
                    return self._pending(plan, "unconfirmed")
                if current == plan:
                    self._result = result
                    self._log_result(result, started, error)
                    if expected_revision is not None and expected_revision != current.revision:
                        raise StaleStreamingRevision()
                    return result
                # A newer save won. Neither the success nor the error belongs to it.
                plan = current
                force_restart = False
                before_apply = None
            return self._pending(plan, "unconfirmed")

    async def _apply_engine(
        self,
        plan: StreamingPlan,
        previous: StreamingPlan | None,
        *,
        force_restart: bool,
    ) -> MediaMtxEngineStatus:
        assert self._engine is not None
        settings = plan.settings
        if not settings.engine.enabled and previous is None and not force_restart:
            status = await self._engine.get_status()
            if not status.running:
                return status
        paths = list_engine_paths_for_host(settings, host_server_id=self._host)
        auth: dict[str, tuple[str, str] | MediaMTXPathAuth] = dict(
            list_path_read_auth_for_host(settings, host_server_id=self._host)
        )
        if plan.ingest:
            if self._credentials is None:
                self._credentials = CameraIngestCredentialStore(data_dir=self._store.paths.data_dir)
            paths.extend(item.path_slug for item in plan.ingest.values())
            auth.update(
                build_camera_ingest_path_auth(
                    plan.ingest,
                    credentials=self._credentials.load_or_create(),
                    ingest_settings=settings.camera_ingest,
                )
            )
        options = dict(
            engine_paths=paths,
            path_auth=auth,
            path_configs=build_camera_ingest_path_configs(plan.ingest),
        )
        if force_restart:
            status = await self._engine.restart(settings.engine, **options)
        elif previous and previous.settings.engine != settings.engine:
            status = await self._engine.apply_settings(
                settings.engine, previous_engine_settings=previous.settings.engine, **options
            )
        else:
            status = await self._engine.ensure_running(settings.engine, **options)
        return status if status is not None else await self._engine.get_status()

    def _log_result(
        self, result: StreamingApplicationStatus, started: float, error: str | None
    ) -> None:
        reason = result.application_reason
        if reason and reason == self._last_failure:
            return
        recovered = self._last_failure and result.confirmed
        self._last_failure = reason
        logger.log(
            logging.WARNING if reason else logging.INFO,
            "Streaming engine apply revision=%s attempt=%d duration_ms=%.1f result=%s error_class=%s",
            result.desired_revision[:16],
            self._attempt,
            (time.monotonic() - started) * 1000,
            "recovered" if recovered else reason or result.application_state,
            error or "-",
        )

    async def close(self) -> None:
        self._closed = True
        async with self._lock:
            self._result = None
            self._cached = None
            self._attempted = None


def application_for(app: Any) -> StreamingApplication:
    state = app.state
    application = getattr(state, "streaming_application", None)
    manager = getattr(state, "streaming_engine_manager", None)
    if application is None or application._engine is not manager:
        credentials = getattr(state, "streaming_ingest_credential_store", None)
        if credentials is None:
            credentials = CameraIngestCredentialStore(data_dir=state.config_store.paths.data_dir)
            state.streaming_ingest_credential_store = credentials
        application = StreamingApplication(
            config_store=state.config_store,
            engine_manager=manager,
            host_server_id=getattr(state, "streaming_server_id", "local"),
            credential_store=credentials,
        )
        state.streaming_application = application
    return application
