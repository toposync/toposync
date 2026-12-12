from __future__ import annotations

import asyncio
import logging
from typing import Any
from urllib import parse

from toposync.runtime.config_store import ConfigRevisionConflictError, ConfigStore

from ..api.models import EXTENSION_ID, StreamingExtensionSettings, normalize_server_id, parse_streaming_settings
from .application import StreamingApplication, settings_for_host
from .http_client import request_json


class DistributedSettingsSync:
    def __init__(
        self,
        *,
        config_store: ConfigStore,
        application: StreamingApplication,
        logger: logging.Logger,
        host_server_id: str,
        core_base_url: str,
        poll_interval_s: float = 5.0,
        timeout_s: float = 5.0,
        bearer_token: str = "",
        username: str = "",
        password: str = "",
    ) -> None:
        self._config_store = config_store
        self._application = application
        self._logger = logger
        self._host_server_id = normalize_server_id(host_server_id)
        self._core_base_url = str(core_base_url or "").strip().rstrip("/")
        self._poll_interval_s = max(1.0, float(poll_interval_s))
        self._timeout_s = max(1.0, float(timeout_s))
        self._bearer_token = str(bearer_token or "").strip()
        self._username = str(username or "").strip()
        self._password = str(password or "").strip()
        self._last_error_class: str | None = None
        self._stop_event = asyncio.Event()
        self._task: asyncio.Task[None] | None = None

    @property
    def enabled(self) -> bool:
        return bool(self._core_base_url and self._host_server_id and self._host_server_id != "local")

    async def start(self) -> None:
        if not self.enabled:
            return
        if self._task is not None and not self._task.done():
            return
        self._stop_event.clear()
        self._task = asyncio.create_task(self._run_loop(), name="streaming.distributed_settings_sync")

    async def stop(self) -> None:
        self._stop_event.set()
        task = self._task
        self._task = None
        if task is None:
            return
        task.cancel()
        try:
            await task
        except asyncio.CancelledError:
            pass
        except Exception as exc:
            self._logger.error("Streaming settings sync stopped. error_class=%s", type(exc).__name__)

    async def sync_once(self) -> StreamingExtensionSettings:
        if not self.enabled:
            raise RuntimeError("Distributed settings sync is not enabled")

        # Processing also receives full snapshots from the core. A delayed poll must
        # neither overwrite those newer settings nor repeatedly rewrite other hosts.
        original = await self._config_store.get_config()
        payload = await self._fetch_remote_settings()
        remote = settings_for_host(parse_streaming_settings(payload), self._host_server_id)
        local = settings_for_host(
            parse_streaming_settings(original.settings.extensions.get(EXTENSION_ID)), self._host_server_id,
        )
        if local != remote:
            projection = remote.model_dump(mode="json")
            try:
                await self._config_store.update_extension_settings(
                    EXTENSION_ID, lambda _: projection, expected_config=original,
                )
            except ConfigRevisionConflictError:
                pass  # Apply the winning commit, never the stale network response.

        await self._application.apply()
        return (await self._application.plan()).settings

    async def _run_loop(self) -> None:
        # Startup already performs the first synchronization.
        while not self._stop_event.is_set():
            try:
                await asyncio.wait_for(self._stop_event.wait(), timeout=self._poll_interval_s)
                return
            except TimeoutError:
                pass
            try:
                await self.sync_once()
            except Exception as exc:
                error_class = type(exc).__name__
                if self._last_error_class != error_class:
                    self._logger.warning("Streaming settings sync failed. error_class=%s", error_class)
                    self._last_error_class = error_class
            else:
                if self._last_error_class:
                    self._logger.info("Streaming settings sync recovered.")
                    self._last_error_class = None

    async def _fetch_remote_settings(self) -> dict[str, Any]:
        server_id = parse.quote(self._host_server_id, safe="")
        url = f"{self._core_base_url}/api/streams/distributed/settings/{server_id}"
        try:
            return await request_json(
                url=url,
                timeout_s=self._timeout_s,
                bearer_token=self._bearer_token,
                username=self._username,
                password=self._password,
            )
        except Exception as exc:
            raise RuntimeError("Core sync request failed") from exc
