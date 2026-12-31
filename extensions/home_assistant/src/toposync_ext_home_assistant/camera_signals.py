"""Project explicitly bound binary sensors as camera event signals."""
from __future__ import annotations

import asyncio
import time
from datetime import datetime
from typing import Annotated, Any, Awaitable, Callable

from pydantic import BaseModel, ConfigDict, Field, TypeAdapter, model_validator

from toposync.runtime.services import ServiceRegistry

from .connection import HomeAssistantServer, resolve_home_assistant_servers
from .state_feed import ACCESS_FAILURES, StateFeed


_Identifier = Annotated[str, Field(min_length=1, max_length=256, pattern=r"^[^\s*]+$")]


class CameraEventSensor(BaseModel):
    model_config = ConfigDict(extra="forbid", str_strip_whitespace=True)

    kind: str = Field(pattern=r"^[a-z][a-z0-9_]{0,63}$")
    entity_id: str = Field(pattern=r"^binary_sensor\.[a-z0-9_]+$", max_length=255)


class CameraEventBinding(BaseModel):
    model_config = ConfigDict(extra="forbid", str_strip_whitespace=True)

    id: _Identifier
    camera_id: _Identifier
    source_id: _Identifier
    server_id: _Identifier
    sensors: list[CameraEventSensor] = Field(min_length=1, max_length=32)
    active_max_age_seconds: float = Field(default=300.0, gt=0, allow_inf_nan=False)

    @model_validator(mode="after")
    def _validate_sensors(self) -> CameraEventBinding:
        if len({sensor.kind for sensor in self.sensors}) != len(self.sensors):
            raise ValueError("Duplicate signal kind")
        if len({sensor.entity_id for sensor in self.sensors}) != len(self.sensors):
            raise ValueError("Duplicate sensor")
        return self


_binding_list = TypeAdapter(list[CameraEventBinding])


def validate_camera_bindings(settings: dict[str, Any]) -> None:
    bindings = _binding_list.validate_python(settings.get("camera_event_bindings", []))
    if not bindings:
        return
    if len({binding.id for binding in bindings}) != len(bindings):
        raise ValueError("Duplicate camera binding identifier")
    server_ids = [server.id for server in resolve_home_assistant_servers(settings)]
    if any(server_ids.count(binding.server_id) != 1 for binding in bindings):
        raise ValueError("Missing or ambiguous camera sensor server")


def _bindings(settings: Any) -> list[dict[str, Any]]:
    bindings = settings.get("camera_event_bindings") if isinstance(settings, dict) else None
    return [binding for binding in bindings if isinstance(binding, dict)] if isinstance(bindings, list) else []


def camera_binding_changes(current_settings: Any, proposed_settings: Any) -> list[str]:
    """Protect both ends of a reassignment, including changes to the bound server."""
    def by_camera(settings: Any) -> dict[str, list]:
        result: dict[str, list] = {}
        servers = settings.get("servers", []) if isinstance(settings, dict) else []
        for item in _bindings(settings):
            camera_id = str(item.get("camera_id") or "").strip()
            server_id = str(item.get("server_id") or "").strip()
            matching = [server for server in servers if isinstance(server, dict)
                        and str(server.get("id") or "").strip() == server_id] if isinstance(servers, list) else []
            if camera_id:
                result.setdefault(camera_id, []).append((item, matching))
        return result

    current, proposed = by_camera(current_settings), by_camera(proposed_settings)
    return sorted(key for key in current.keys() | proposed.keys() if current.get(key) != proposed.get(key))


def _signal(
    sensor: CameraEventSensor, state: dict[str, Any], *, now: float, max_age: float,
) -> dict[str, Any]:
    metadata = state["toposync"]
    reason = metadata["reason"]
    if reason in ACCESS_FAILURES or reason == "removed":
        raise ValueError("Sensor access is not available")

    changed_at = None
    if metadata["status"] == "current":
        try:
            timestamp = datetime.fromisoformat(state["last_changed"])
            if timestamp.tzinfo is not None:
                changed_at = timestamp.timestamp()
        except (KeyError, TypeError, ValueError, OverflowError):
            pass
        if state["state"] not in {"on", "off"}:
            reason = "invalid_state"
        elif changed_at is None or changed_at > now + 2:
            reason = "invalid_timestamp"
        elif state["state"] == "on" and now - changed_at >= max_age:
            reason = "expired"
    return {
        "kind": sensor.kind,
        "value": None if reason else state["state"] == "on",
        "changed_at": changed_at,
        "reason": reason or "current",
    }


class CameraSignalProvider:
    def __init__(
        self,
        services: ServiceRegistry,
        configuration: Callable[[], Awaitable[tuple[dict[str, Any], list[HomeAssistantServer]]]],
        state_feed: Callable[[HomeAssistantServer], StateFeed],
    ) -> None:
        self._services = services
        self._configuration = configuration
        self._state_feed = state_feed
        self._sessions: dict[str, tuple[CameraEventBinding, int, int]] = {}

    async def _resolve(
        self, camera_id: str, source_id: str, binding_id: str,
    ) -> tuple[CameraEventBinding, HomeAssistantServer]:
        settings, servers = await self._configuration()
        candidates = [item for item in _bindings(settings) if str(item.get("id") or "").strip() == binding_id]
        if not binding_id or len(candidates) != 1:
            raise ValueError("Unknown camera binding")
        binding = CameraEventBinding.model_validate(candidates[0])
        matching = [server for server in servers if server.id == binding.server_id]
        if (binding.camera_id, binding.source_id) != (camera_id, source_id) or len(matching) != 1:
            raise ValueError("Camera binding mismatch")
        if not self._services.has("cameras.catalog.list"):
            raise ValueError("Camera catalog unavailable")
        catalog = await self._services.call("cameras.catalog.list")
        if not any(
            camera.get("id") == camera_id and camera.get("enabled", True)
            and source.get("id") == source_id and source.get("enabled", True)
            for camera in catalog.get("cameras", [])
            for source in camera.get("sources", [])
        ):
            raise ValueError("Unknown or disabled camera source")
        return binding, matching[0]

    async def validate_binding(
        self, *, camera_id: str, source_id: str, binding_id: str, capability: str,
    ) -> bool:
        if capability != "read_signal":
            return False
        try:
            await self._resolve(camera_id, source_id, binding_id)
        except ValueError:
            return False
        return True

    async def read_signal(self, *, camera_id: str, source_id: str, binding_id: str) -> dict[str, Any]:
        binding, server = await self._resolve(camera_id, source_id, binding_id)
        feed = self._state_feed(server)
        if feed.server.cache_signature() != server.cache_signature():
            raise ValueError("Camera sensor server changed")
        generation = feed.generation
        await asyncio.gather(*(feed.refresh_shared(sensor.entity_id) for sensor in binding.sensors))

        # A settings write or reconnect may have overtaken the network read.
        current, active = await self._resolve(camera_id, source_id, binding_id)
        if current != binding or active.cache_signature() != server.cache_signature() or feed.closed:
            raise ValueError("Camera binding changed")
        if feed.generation != generation:
            raise RuntimeError("State feed changed")
        session = self._sessions.get(binding_id)
        if session is None or session[:2] != (binding, generation):
            session = self._sessions[binding_id] = (binding, generation, time.time_ns() // 1000)

        now = time.time()
        return {
            "generation": session[2],
            "signals": [
                _signal(sensor, feed.project(sensor.entity_id), now=now, max_age=binding.active_max_age_seconds)
                for sensor in binding.sensors
            ],
        }
