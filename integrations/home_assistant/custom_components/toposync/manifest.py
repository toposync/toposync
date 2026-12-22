"""One camera snapshot and refresh schedule per configuration entry."""

from __future__ import annotations

import asyncio
import logging
import time
from collections.abc import Callable
from typing import Any

from .api import ToposyncApiError, ToposyncClient

MANIFEST_TTL_SECONDS = 8.0
_ACCESS_ERRORS = {401: "authentication_failed", 403: "permission_denied", 404: "not_supported", 405: "not_supported"}


def camera_unique_id(identifier: str) -> str:
    return "toposync_" + identifier.replace(":", "_")


def _cameras(manifest: Any) -> dict[str, dict[str, Any]]:
    if not isinstance(manifest, dict) or not isinstance(manifest.get("cameras"), list):
        raise ValueError("Invalid camera list")
    result = {}
    unique_ids = set()
    for item in manifest["cameras"]:
        identifier = item.get("id") if isinstance(item, dict) else None
        if not isinstance(identifier, str) or not identifier.strip() or camera_unique_id(identifier.strip()) in unique_ids:
            raise ValueError("Invalid or duplicate camera identifier")
        if any(item.get(key) is not None and not isinstance(item[key], str)
               for key in ("rtsp_url", "webrtc_offer_url", "name", "still_url", "transmission_id")):
            raise ValueError("Invalid camera metadata")
        if not isinstance(item.get("blocking_errors", []), list):
            raise ValueError("Invalid camera availability")
        unique_ids.add(camera_unique_id(identifier.strip()))
        result[identifier.strip()] = {**item, "id": identifier.strip()}
    return result


class ToposyncManifestCache:
    def __init__(
        self,
        client: ToposyncClient,
        *,
        manifest: dict[str, Any] | None = None,
        ttl_seconds: float = MANIFEST_TTL_SECONDS,
        logger: logging.Logger | None = None,
    ) -> None:
        self._client = client
        self._ttl_seconds = max(1.0, float(ttl_seconds))
        self._logger = logger or logging.getLogger(__name__)
        self._lock = asyncio.Lock()
        self._cameras = _cameras(manifest) if manifest is not None else {}
        self._next_refresh = time.monotonic() + self._ttl_seconds if manifest is not None else 0.0
        self._failures = 0
        self._closed = False
        self._request: asyncio.Task | None = None
        self._worker: asyncio.Task | None = None
        self._listener: Callable[[], None] | None = None
        self.error: str | None = None

    @property
    def cameras(self) -> dict[str, dict[str, Any]]:
        return {} if self.error or self._closed else self._cameras

    def start(self, hass, listener: Callable[[], None]) -> None:
        if self._closed or self._worker is not None:
            raise RuntimeError("Camera discovery is already started or stopped")
        self._listener = listener
        listener()
        self._worker = hass.async_create_background_task(self._poll(), "Toposync camera discovery")

    async def _poll(self) -> None:
        while not self._closed:
            await asyncio.sleep(max(0, self._next_refresh - time.monotonic()))
            await self.refresh()

    async def _fetch(self):
        async with asyncio.timeout(5):
            return _cameras(await self._client.get_cameras_manifest())

    async def refresh(self, *, force: bool = False) -> None:
        async with self._lock:
            if self._closed or (not force and time.monotonic() < self._next_refresh):
                return
            previous = self.error
            self._request = asyncio.create_task(self._fetch())
            try:
                cameras = await self._request
            except ToposyncApiError as exc:
                self.error = _ACCESS_ERRORS.get(exc.status, "temporary_failure")
            except TimeoutError:
                self.error = "temporary_failure"
            except ValueError:
                self.error = "invalid_manifest"
            else:
                if self._closed:
                    return
                self._cameras = cameras
                self.error = None
            finally:
                self._request = None
            if self._closed:
                return
            if self.error:
                self._failures = min(self._failures + 1, 4)
                delay = 60 if self.error in _ACCESS_ERRORS.values() else min(60, self._ttl_seconds * 2 ** (self._failures - 1))
                if self.error != previous:
                    self._logger.warning("Camera discovery unavailable (%s). Retrying in %s seconds", self.error, delay)
                if self.error in _ACCESS_ERRORS.values():
                    self._cameras = {}
            else:
                self._failures = 0
                delay = self._ttl_seconds
                if previous:
                    self._logger.info("Toposync camera discovery recovered")
            self._next_refresh = time.monotonic() + delay
            if self._listener:
                try:
                    self._listener()
                except Exception:
                    self._logger.exception("Camera reconciliation failed. Retrying on next refresh")

    async def get_camera(self, camera_id: str, *, force: bool = False) -> dict[str, Any] | None:
        await self.refresh(force=force)
        camera = self.cameras.get(camera_id.strip())
        return dict(camera) if camera else None

    def stop(self) -> None:
        self._closed = True
        self._listener = None
        for task in (self._worker, self._request):
            if task is not None and not task.cancelling():
                task.cancel()

    async def async_shutdown(self) -> None:
        self.stop()
        pending = [task for task in (self._worker, self._request) if task is not None]
        await asyncio.gather(*pending, return_exceptions=True)
        self._worker = None
        self._cameras.clear()
