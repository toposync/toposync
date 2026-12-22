from __future__ import annotations

import logging
from typing import Any

from homeassistant.components.camera import Camera, CameraEntityFeature, WebRTCAnswer, WebRTCSendMessage
from homeassistant.config_entries import ConfigEntry
from homeassistant.core import HomeAssistant
from homeassistant.helpers.entity_platform import AddEntitiesCallback

from .api import ToposyncApiError, ToposyncClient
from .const import CONF_ENABLE_NATIVE_WEBRTC, DATA_CLIENT, DATA_MANIFEST_CACHE, DOMAIN
from .manifest import ToposyncManifestCache, camera_unique_id

_LOGGER = logging.getLogger(__name__)


async def async_setup_entry(
    hass: HomeAssistant,
    entry: ConfigEntry,
    async_add_entities: AddEntitiesCallback,
) -> None:
    data = hass.data[DOMAIN][entry.entry_id]
    client: ToposyncClient = data[DATA_CLIENT]
    manifest_cache: ToposyncManifestCache = data[DATA_MANIFEST_CACHE]
    enable_native_webrtc = bool(entry.data.get(CONF_ENABLE_NATIVE_WEBRTC, False))
    known: dict[str, ToposyncCamera] = {}

    def discover() -> None:
        cameras = manifest_cache.cameras
        for identifier, entity in known.items():
            entity.update_camera(cameras.get(identifier), manifest_cache.error)
        added = {}
        for identifier, item in cameras.items():
            if identifier not in known:
                camera_type = ToposyncCameraWebRTC if enable_native_webrtc and item.get("webrtc_offer_url") else ToposyncCamera
                added[identifier] = camera_type(client, manifest_cache, item)
        if added:
            async_add_entities(list(added.values()))
            known.update(added)

    manifest_cache.start(hass, discover)
    entry.async_on_unload(manifest_cache.stop)


class ToposyncCamera(Camera):
    _attr_should_poll = False

    def __init__(
        self,
        client: ToposyncClient,
        manifest_cache: ToposyncManifestCache,
        camera: dict[str, Any],
    ) -> None:
        super().__init__()
        self._client = client
        self._manifest_cache = manifest_cache
        self._camera_id = camera["id"]
        self._attr_unique_id = camera_unique_id(self._camera_id)
        self._camera: dict[str, Any] | None = None
        self._reason: str | None = None
        self.update_camera(camera, None)

    def update_camera(self, camera: dict[str, Any] | None, error: str | None) -> None:
        reason = error
        if camera is None:
            reason = error or "removed"
        elif camera.get("blocking_errors"):
            reason = "blocked"
        if self._camera == camera and self._reason == reason:
            return
        self._camera, self._reason = camera, reason
        if camera:
            self._attr_name = camera.get("name") or self._camera_id
        self._attr_available = reason is None
        self._attr_extra_state_attributes = {"camera_status": reason or "available"}
        has_stream = self._attr_available and bool(camera and (camera.get("rtsp_url") or "").strip())
        self._attr_is_streaming = has_stream
        self._attr_supported_features = CameraEntityFeature.STREAM if has_stream else CameraEntityFeature(0)
        if self.hass is not None and self.entity_id is not None:
            self.async_write_ha_state()

    async def _refresh_camera(self) -> dict[str, Any] | None:
        camera = await self._manifest_cache.get_camera(self._camera_id)
        return camera if camera and not camera.get("blocking_errors") else None

    async def stream_source(self) -> str | None:
        camera = await self._refresh_camera()
        if camera is None:
            return None
        try:
            await self._client.heartbeat(camera)
        except ToposyncApiError as exc:
            _LOGGER.warning("Failed to renew Toposync heartbeat for camera %s: %s", self._camera_id, exc)
        rtsp_url = str(camera.get("rtsp_url") or "").strip()
        return rtsp_url or None

    async def async_camera_image(self, width: int | None = None, height: int | None = None) -> bytes | None:
        camera = await self._refresh_camera()
        if camera is None:
            return None
        try:
            return await self._client.get_still(camera)
        except ToposyncApiError as exc:
            _LOGGER.warning("Failed to fetch Toposync still for camera %s: %s", self._camera_id, exc)
            return None


class ToposyncCameraWebRTC(ToposyncCamera):
    async def async_handle_async_webrtc_offer(
        self,
        offer_sdp: str,
        session_id: str,
        send_message: WebRTCSendMessage,
    ) -> None:
        camera = await self._refresh_camera()
        if camera is None or not camera.get("webrtc_offer_url"):
            return
        await self._client.heartbeat(camera)
        answer_sdp = await self._client.webrtc_offer(camera, offer_sdp)
        send_message(WebRTCAnswer(answer_sdp))

    async def async_on_webrtc_candidate(self, session_id: str, candidate: Any) -> None:
        return None
