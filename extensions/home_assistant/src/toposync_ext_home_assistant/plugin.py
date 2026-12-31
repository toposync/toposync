from __future__ import annotations

import asyncio
import logging
import json
import time
from contextlib import suppress
from dataclasses import dataclass
from typing import Any, Awaitable, Callable, TypeVar

import httpx
import websockets
from fastapi import FastAPI, HTTPException, Request
from fastapi.responses import StreamingResponse
from pydantic import BaseModel, Field, ValidationError

from toposync.extensions import BaseExtension, register_extension_shutdown_callback
from toposync.runtime.camera_providers import register_camera_provider
from toposync.runtime.composition_files import ElementFiles, element_files, register_package_element
from toposync.runtime.event_bus import EventBus
from toposync.runtime.config_store import ConfigStore
from toposync.runtime.pipelines.operator_registry import OperatorRegistry
from toposync.runtime.services import ServiceRegistry
from .camera_signals import CameraSignalProvider, camera_binding_changes, validate_camera_bindings
from .state_feed import HTTP_REASONS, StateFeed, Subscription
from .connection import HomeAssistantServer, HomeAssistantServerPublic, resolve_home_assistant_servers
from .pipelines import register_home_assistant_pipeline_operators


EXTENSION_ID = "com.toposync.home_assistant"
logger = logging.getLogger("toposync.ext.home_assistant")
CLIENT_CLOSED_REQUEST_STATUS = 499
HA_SERVERS_READ_CONCURRENCY = 4
HA_REGISTRY_READ_CONCURRENCY = 2
HA_SERVICES_READ_CONCURRENCY = 2
HA_REQUEST_DISCONNECT_POLL_SECONDS = 0.05
_RequestWorkResult = TypeVar("_RequestWorkResult")


class _RequestWorkCancelled(Exception):
    pass


def _client_closed_request_exception() -> HTTPException:
    return HTTPException(status_code=CLIENT_CLOSED_REQUEST_STATUS, detail="Client closed request")


async def _watch_request_disconnect(request: Request, cancel_event: asyncio.Event) -> bool:
    try:
        while not cancel_event.is_set():
            if await request.is_disconnected():
                cancel_event.set()
                return True
            await asyncio.sleep(HA_REQUEST_DISCONNECT_POLL_SECONDS)
    except asyncio.CancelledError:
        raise
    except Exception:
        logger.debug("Failed to monitor Home Assistant request disconnect", exc_info=True)
    return False


async def _run_cancelable_home_assistant_read(
    request: Request,
    work: Callable[[Callable[[], None]], Awaitable[_RequestWorkResult]],
    *,
    limiter: asyncio.Semaphore | None = None,
) -> _RequestWorkResult:
    cancel_event = asyncio.Event()
    limiter_acquired = False
    work_task: asyncio.Task[_RequestWorkResult] | None = None

    def check_cancelled() -> None:
        if cancel_event.is_set():
            raise _RequestWorkCancelled()

    async def run() -> _RequestWorkResult:
        check_cancelled()
        return await work(check_cancelled)

    disconnect_task = asyncio.create_task(
        _watch_request_disconnect(request, cancel_event),
        name="toposync.home-assistant.request.disconnect-watch",
    )

    try:
        if limiter is not None:
            acquire_task = asyncio.create_task(
                limiter.acquire(),
                name="toposync.home-assistant.request.limiter-acquire",
            )
            try:
                done, _pending = await asyncio.wait(
                    {acquire_task, disconnect_task},
                    return_when=asyncio.FIRST_COMPLETED,
                )
                if acquire_task in done:
                    await acquire_task
                    limiter_acquired = True
                    check_cancelled()
                else:
                    disconnected = disconnect_task in done and bool(await disconnect_task)
                    if disconnected:
                        cancel_event.set()
                        raise _client_closed_request_exception()
                    await acquire_task
                    limiter_acquired = True
                    check_cancelled()
            finally:
                if not limiter_acquired and not acquire_task.done():
                    acquire_task.cancel()
                    with suppress(asyncio.CancelledError):
                        await acquire_task

        if await request.is_disconnected():
            cancel_event.set()
            raise _client_closed_request_exception()

        work_task = asyncio.create_task(run(), name="toposync.home-assistant.request.work")
        done, _pending = await asyncio.wait(
            {work_task, disconnect_task},
            return_when=asyncio.FIRST_COMPLETED,
        )
        if work_task in done:
            return await work_task

        disconnected = disconnect_task in done and bool(await disconnect_task)
        if disconnected:
            cancel_event.set()
            if work_task is not None:
                work_task.cancel()
                with suppress(asyncio.CancelledError, _RequestWorkCancelled):
                    await work_task
            raise _client_closed_request_exception()

        return await work_task
    except _RequestWorkCancelled as exc:
        raise _client_closed_request_exception() from exc
    except asyncio.CancelledError:
        cancel_event.set()
        if work_task is not None and not work_task.done():
            work_task.cancel()
            with suppress(asyncio.CancelledError, _RequestWorkCancelled):
                await work_task
        raise
    finally:
        cancel_event.set()
        if limiter_acquired and limiter is not None:
            limiter.release()
        if not disconnect_task.done():
            disconnect_task.cancel()
            with suppress(asyncio.CancelledError):
                await disconnect_task


class RegistryResponse(BaseModel):
    entities: list[dict[str, Any]] = Field(default_factory=list)
    devices: list[dict[str, Any]] = Field(default_factory=list)
    device_entities: dict[str, list[str]] = Field(default_factory=dict)


class StatesRequest(BaseModel):
    renew: bool = False
    entity_ids: list[str] = Field(default_factory=list)


class ServiceCallRequest(BaseModel):
    server_id: str
    domain: str
    service: str
    data: dict[str, Any] = Field(default_factory=dict)


class PrimaryActionRequest(BaseModel):
    server_id: str
    entity_id: str
    expected_state: str | None = None


class HomeAssistantServicePublic(BaseModel):
    domain: str
    service: str
    name: str = ""
    description: str = ""


@dataclass(slots=True)
class _RegistryCacheEntry:
    at: float
    data: RegistryResponse


def _domain_from_entity_id(entity_id: str) -> str:
    return entity_id.split(".", 1)[0] if "." in entity_id else ""


def _bool_state_for_domain(domain: str, state: str) -> bool | None:
    d = domain.lower()
    s = state.lower()
    if s in {"unknown", "unavailable", ""}:
        return None
    if d in {"light", "switch", "fan", "input_boolean", "humidifier"}:
        return s == "on"
    if d == "lock":
        return s == "locked"
    if d == "cover":
        return s in {"closed", "closing"}
    if d == "climate":
        return s != "off"
    return s == "on"


def _sse(event: str, data: Any) -> str:
    return f"event: {event}\ndata: {json.dumps(data, ensure_ascii=False)}\n\n"


class HomeAssistantExtension(BaseExtension):
    def __init__(self) -> None:
        super().__init__(package="toposync_ext_home_assistant")
        self._http: httpx.AsyncClient | None = None
        self._registry_cache: dict[str, _RegistryCacheEntry] = {}
        self._feeds: dict[str, StateFeed] = {}
        self._servers_read_limiter = asyncio.Semaphore(HA_SERVERS_READ_CONCURRENCY)
        self._registry_read_limiter = asyncio.Semaphore(HA_REGISTRY_READ_CONCURRENCY)
        self._services_read_limiter = asyncio.Semaphore(HA_SERVICES_READ_CONCURRENCY)

    def capabilities(self) -> dict[str, Any]:
        return {
            "auth": {
                "action": "core:extension:use",
                "resource_type": "core:extension",
                "api_prefixes": ["/api/home_assistant"],
            }
        }

    def settings_authorization_requirements(
        self, *, current_settings: Any, proposed_settings: Any,
    ) -> list[dict[str, str]]:
        return [
            {
                "action": "core:camera:configure",
                "resource_type": "core:camera",
                "resource_selector": camera_id,
            }
            for camera_id in camera_binding_changes(current_settings, proposed_settings)
        ]

    async def setup(self, app: FastAPI, *, bus: EventBus, services: ServiceRegistry) -> None:  # noqa: ARG002
        async def item_files(props, read):
            model = props.get("model3d")
            if model is None or model == {}:
                return ElementFiles()
            if not isinstance(model, dict):
                raise ValueError("invalid_item_model")
            return await element_files(
                services, "com.toposync.models.gltf", model, read, required_extension="com.toposync.models",
            )

        register_package_element(
            services, owner=EXTENSION_ID, element_type="com.toposync.home_assistant.item", resolve=item_files,
        )
        self._http = httpx.AsyncClient(timeout=httpx.Timeout(12.0, connect=8.0))
        register_extension_shutdown_callback(app, self.shutdown)

        def _config_store() -> ConfigStore:
            store = getattr(app.state, "config_store", None)
            if store is None:
                raise RuntimeError("Toposync config_store not available")
            return store

        def validate_settings(current: dict[str, Any], proposed: dict[str, Any]) -> dict[str, Any]:
            if current.get("camera_event_bindings") != proposed.get("camera_event_bindings") or (
                current.get("servers") != proposed.get("servers") and proposed.get("camera_event_bindings")
            ):
                try:
                    validate_camera_bindings(proposed)
                except ValueError as error:
                    raise HTTPException(status_code=422, detail="Invalid camera sensor binding") from error
            return proposed

        store = getattr(app.state, "config_store", None)
        if isinstance(store, ConfigStore):
            store.register_extension_settings_patch_filter(EXTENSION_ID, validate_settings)

        async def configuration() -> tuple[dict[str, Any], list[HomeAssistantServer]]:
            settings = await _config_store().get_settings()
            ext = settings.extensions.get(EXTENSION_ID, {})
            ext_settings = ext if isinstance(ext, dict) else {}
            servers = resolve_home_assistant_servers(ext_settings)
            signatures = {server.id: server.cache_signature() for server in servers}
            for key, feed in list(self._feeds.items()):
                if signatures.get(key) != feed.server.cache_signature():
                    self._feeds.pop(key).close()
                    self._registry_cache.pop(key, None)
            return ext_settings, servers

        async def list_servers() -> list[HomeAssistantServer]:
            _, servers = await configuration()
            return servers

        def state_feed(server: HomeAssistantServer) -> StateFeed:
            if self._http is None:
                raise HTTPException(status_code=500, detail="HA client not ready")
            if server.id not in self._feeds:
                self._feeds[server.id] = StateFeed(server, self._http)
            return self._feeds[server.id]

        camera_signals = CameraSignalProvider(services, configuration, state_feed)
        register_camera_provider(
            services, provider_id=EXTENSION_ID,
            read_signal=camera_signals.read_signal,
            validate_binding=camera_signals.validate_binding,
        )

        async def get_server(server_id: str) -> HomeAssistantServer:
            for s in await list_servers():
                if s.id == server_id:
                    return s
            raise HTTPException(status_code=404, detail="Unknown Home Assistant server")

        async def fetch_registry(
            server: HomeAssistantServer,
            check_cancelled: Callable[[], None] | None = None,
        ) -> RegistryResponse:
            def _check_cancelled() -> None:
                if check_cancelled is not None:
                    check_cancelled()

            now = time.time()
            cached = self._registry_cache.get(server.id)
            if cached and now - cached.at < 10:
                return cached.data

            _check_cancelled()
            ws_url = server.websocketUrl
            try:
                async with websockets.connect(ws_url, open_timeout=8, close_timeout=2, max_size=2**23) as ws:
                    hello_raw = await asyncio.wait_for(ws.recv(), timeout=8)
                    _check_cancelled()
                    if not isinstance(hello_raw, str):
                        raise HTTPException(status_code=502, detail="HA websocket error")
                    try:
                        hello = json.loads(hello_raw)
                    except Exception as exc:  # noqa: BLE001
                        raise HTTPException(status_code=502, detail="HA websocket error") from exc
                    if not isinstance(hello, dict) or hello.get("type") != "auth_required":
                        raise HTTPException(status_code=502, detail="HA websocket error")

                    await ws.send(json.dumps({"type": "auth", "access_token": server.apiKey}))
                    _check_cancelled()

                    auth_reply_raw = await asyncio.wait_for(ws.recv(), timeout=8)
                    _check_cancelled()
                    if not isinstance(auth_reply_raw, str):
                        raise HTTPException(status_code=502, detail="HA websocket auth error")
                    try:
                        auth_reply = json.loads(auth_reply_raw)
                    except Exception as exc:  # noqa: BLE001
                        raise HTTPException(status_code=502, detail="HA websocket auth error") from exc
                    if not isinstance(auth_reply, dict) or auth_reply.get("type") != "auth_ok":
                        raise HTTPException(status_code=401, detail="HA auth failed")

                    await ws.send(json.dumps({"id": 1, "type": "config/entity_registry/list"}))
                    await ws.send(json.dumps({"id": 2, "type": "config/device_registry/list"}))
                    _check_cancelled()

                    entities: list[dict[str, Any]] | None = None
                    devices: list[dict[str, Any]] | None = None

                    for _ in range(50):
                        msg_raw = await asyncio.wait_for(ws.recv(), timeout=10)
                        _check_cancelled()
                        if not isinstance(msg_raw, str):
                            continue
                        try:
                            msg_obj = json.loads(msg_raw)
                        except Exception:  # noqa: BLE001
                            continue
                        if not isinstance(msg_obj, dict):
                            continue
                        if msg_obj.get("type") != "result" or msg_obj.get("success") is not True:
                            continue
                        if msg_obj.get("id") == 1:
                            entities = msg_obj.get("result") if isinstance(msg_obj.get("result"), list) else []
                        if msg_obj.get("id") == 2:
                            devices = msg_obj.get("result") if isinstance(msg_obj.get("result"), list) else []
                        if entities is not None and devices is not None:
                            break

                    if entities is None or devices is None:
                        raise HTTPException(status_code=502, detail="HA registry timeout")
            except _RequestWorkCancelled:
                raise
            except HTTPException:
                raise
            except Exception as exc:  # noqa: BLE001
                raise HTTPException(status_code=502, detail="HA websocket error") from exc

            out_entities: list[dict[str, Any]] = []
            device_entities: dict[str, list[str]] = {}
            for e in entities:
                _check_cancelled()
                if not isinstance(e, dict):
                    continue
                entity_id = str(e.get("entity_id") or "").strip()
                if not entity_id:
                    continue
                device_id = str(e.get("device_id", "")).strip() if e.get("device_id") else ""
                domain = entity_id.split(".", 1)[0] if "." in entity_id else ""
                name = (
                    str(e.get("name") or "").strip()
                    or str(e.get("original_name") or "").strip()
                    or entity_id
                )
                icon = str(e.get("icon") or "").strip() or str(e.get("original_icon") or "").strip()
                out_entities.append(
                    {
                        "entity_id": entity_id,
                        "name": name,
                        "icon": icon,
                        "domain": domain,
                        "device_id": device_id,
                    }
                )
                if device_id:
                    device_entities.setdefault(device_id, []).append(entity_id)

            out_devices: list[dict[str, Any]] = []
            for d in devices:
                _check_cancelled()
                if not isinstance(d, dict):
                    continue
                did = str(d.get("id") or "").strip()
                if not did:
                    continue
                name = str(d.get("name_by_user") or "").strip() or str(d.get("name") or "").strip() or did
                out_devices.append({"id": did, "name": name})

            resp = RegistryResponse(entities=out_entities, devices=out_devices, device_entities=device_entities)
            self._registry_cache[server.id] = _RegistryCacheEntry(at=now, data=resp)
            return resp

        @app.get("/api/home_assistant/servers", response_model=list[HomeAssistantServerPublic])
        async def ha_servers(request: Request) -> list[HomeAssistantServerPublic]:
            async def _work(check_cancelled: Callable[[], None]) -> list[HomeAssistantServerPublic]:
                check_cancelled()
                servers = await list_servers()
                check_cancelled()
                return [s.public() for s in servers]

            return await _run_cancelable_home_assistant_read(
                request,
                _work,
                limiter=self._servers_read_limiter,
            )

        @app.get("/api/home_assistant/{server_id}/registry", response_model=RegistryResponse)
        async def ha_registry(request: Request, server_id: str) -> RegistryResponse:
            async def _work(check_cancelled: Callable[[], None]) -> RegistryResponse:
                check_cancelled()
                server = await get_server(server_id)
                check_cancelled()
                return await fetch_registry(server, check_cancelled)

            return await _run_cancelable_home_assistant_read(
                request,
                _work,
                limiter=self._registry_read_limiter,
            )

        @app.post("/api/home_assistant/{server_id}/states")
        async def ha_states(server_id: str, body: StatesRequest) -> dict[str, Any]:
            server = await get_server(server_id)
            ids = {i.strip() for i in body.entity_ids if i.strip()}
            return await state_feed(server).snapshot(ids, renew=body.renew)

        async def _list_services(
            server_id: str, domain: str = "", check_cancelled: Callable[[], None] = lambda: None,
        ) -> list[HomeAssistantServicePublic]:
            check_cancelled()
            server = await get_server(server_id)
            client = self._http
            if client is None:
                raise HTTPException(status_code=500, detail="HA client not ready")
            check_cancelled()
            try:
                res = await client.get(
                    f"{server.apiBase}/services",
                    headers={"Authorization": f"Bearer {server.apiKey}"},
                )
            except Exception as exc:  # noqa: BLE001
                raise HTTPException(status_code=502, detail="HA services request failed") from exc
            check_cancelled()
            if res.status_code == 401:
                raise HTTPException(status_code=401, detail="HA auth failed")
            if res.status_code >= 400:
                raise HTTPException(status_code=502, detail=f"HA services request failed: {res.status_code}")
            try:
                payload = res.json()
            except Exception as exc:  # noqa: BLE001
                raise HTTPException(status_code=502, detail="HA services response invalid") from exc
            if not isinstance(payload, list):
                return []

            domain_filter = str(domain or "").strip().lower()
            services_out: list[HomeAssistantServicePublic] = []
            for block in payload:
                check_cancelled()
                if not isinstance(block, dict):
                    continue
                domain_name = str(block.get("domain", "")).strip().lower()
                if not domain_name:
                    continue
                if domain_filter and domain_name != domain_filter:
                    continue
                raw_services = block.get("services")
                if not isinstance(raw_services, dict):
                    continue
                for service_name_raw, meta_raw in raw_services.items():
                    check_cancelled()
                    service_name = str(service_name_raw or "").strip()
                    if not service_name:
                        continue
                    meta = meta_raw if isinstance(meta_raw, dict) else {}
                    services_out.append(
                        HomeAssistantServicePublic(
                            domain=domain_name,
                            service=service_name,
                            name=str(meta.get("name", "")).strip(),
                            description=str(meta.get("description", "")).strip(),
                        )
                    )

            services_out.sort(key=lambda item: ((item.name or item.service).lower(), item.service.lower()))
            return services_out

        @app.get("/api/home_assistant/{server_id}/services", response_model=list[HomeAssistantServicePublic])
        async def ha_services(
            request: Request,
            server_id: str,
            domain: str = "",
        ) -> list[HomeAssistantServicePublic]:
            async def _work(check_cancelled: Callable[[], None]) -> list[HomeAssistantServicePublic]:
                return await _list_services(server_id, domain, check_cancelled)

            return await _run_cancelable_home_assistant_read(
                request,
                _work,
                limiter=self._services_read_limiter,
            )

        async def _call_service(server: HomeAssistantServer, domain: str, service: str, data: dict[str, Any]) -> Any:
            client = self._http
            if client is None:
                raise RuntimeError("HA client not ready")
            url = f"{server.apiBase}/services/{domain}/{service}"
            res = await client.post(
                url,
                headers={"Authorization": f"Bearer {server.apiKey}"},
                json=data,
            )
            if res.status_code in {401, 403}:
                raise HTTPException(status_code=res.status_code, detail="HA access denied")
            if res.status_code >= 400:
                raise HTTPException(status_code=502, detail=f"HA service call failed: {res.status_code}")
            try:
                return res.json()
            except Exception:  # noqa: BLE001
                return None

        async def _set_state(
            server: HomeAssistantServer,
            entity_id: str,
            state: str,
            attributes: dict[str, Any] | None = None,
        ) -> Any:
            client = self._http
            if client is None:
                raise RuntimeError("HA client not ready")
            normalized_entity_id = str(entity_id or "").strip()
            normalized_state = str(state or "").strip()
            if not normalized_entity_id or any(ch.isspace() for ch in normalized_entity_id) or "/" in normalized_entity_id:
                raise HTTPException(status_code=400, detail="Invalid HA entity id")
            if not normalized_state:
                raise HTTPException(status_code=400, detail="Invalid HA state")

            feed = state_feed(server)
            ticket = feed.reserve()
            res = await client.post(
                f"{server.apiBase}/states/{normalized_entity_id}",
                headers={"Authorization": f"Bearer {server.apiKey}"},
                json={"state": normalized_state, "attributes": dict(attributes or {})},
            )
            if res.status_code in HTTP_REASONS:
                feed.publish(normalized_entity_id, ticket, reason=HTTP_REASONS[res.status_code])
            if res.status_code == 401:
                raise HTTPException(status_code=401, detail="HA auth failed")
            if res.status_code >= 400:
                raise HTTPException(status_code=502, detail=f"HA set state failed: {res.status_code}")
            try:
                payload = res.json()
            except Exception:  # noqa: BLE001
                payload = None
            feed.publish(normalized_entity_id, ticket, payload)
            return payload

        async def _service_call_service(
            *,
            server_id: str,
            domain: str,
            service_name: str,
            data: dict[str, Any] | None = None,
        ) -> Any:
            server = await get_server(server_id)
            return await _call_service(server, domain, service_name, dict(data or {}))

        services.register("home_assistant.call_service", _service_call_service)
        from .automatic import register_automatic_capabilities

        register_automatic_capabilities(services)

        async def _set_state_service(
            *,
            server_id: str,
            entity_id: str,
            state: str,
            attributes: dict[str, Any] | None = None,
        ) -> Any:
            server = await get_server(server_id)
            return await _set_state(server, entity_id, state, attributes)

        services.register("home_assistant.set_state", _set_state_service)

        async def _fetch_state(server: HomeAssistantServer, entity_id: str) -> dict[str, Any] | None:
            feed = state_feed(server)
            await feed.refresh(entity_id, force=True)
            result = feed.project(entity_id)
            if result["toposync"]["reason"] == "unauthorized":
                raise HTTPException(status_code=401, detail="HA auth failed")
            return result if result["toposync"]["status"] == "current" else None

        async def _speech_capabilities(*, server_id: str, tts_entity_id: str, media_player_entity_id: str) -> dict[str, Any]:
            server = await get_server(server_id)
            available = await _list_services(server_id)
            engine, player = await asyncio.gather(
                _fetch_state(server, tts_entity_id), _fetch_state(server, media_player_entity_id),
            )
            actions = {f"{item.domain}.{item.service}" for item in available}
            return {
                "speak": "tts.speak" in actions,
                "stop": "media_player.media_stop" in actions,
                "engine": engine,
                "player": player,
            }

        services.register("home_assistant.speech_capabilities", _speech_capabilities)

        async def _entity_state(*, server_id: str, entity_id: str) -> dict[str, Any] | None:
            return await _fetch_state(await get_server(server_id), entity_id)

        services.register("home_assistant.entity_state", _entity_state)

        async def _fetch_state_until_changed(
            feed: StateFeed,
            entity_id: str,
            *,
            prev_state: str,
            timeout_s: float = 4.0,
        ) -> dict[str, Any]:
            prev = prev_state.strip().lower()
            deadline = time.monotonic() + max(0.1, timeout_s)
            delay = 0.18
            while time.monotonic() < deadline and not feed.closed:
                await feed.refresh(entity_id, force=True)
                state = feed.project(entity_id)
                if state["state"].strip().lower() != prev:
                    return state
                await asyncio.sleep(delay)
                delay = min(delay * 1.4, 0.9)
            return feed.project(entity_id)

        async def _state_listener(feed: StateFeed) -> None:
            backoff = 1.0
            server = feed.server
            while not feed.closed:
                try:
                    async with websockets.connect(
                        server.websocketUrl, open_timeout=8, close_timeout=2, max_size=2**23,
                        ping_interval=20, ping_timeout=20,
                    ) as ws:
                        async def receive():
                            return json.loads(await asyncio.wait_for(ws.recv(), timeout=8))

                        if (await receive()).get("type") != "auth_required":
                            raise ValueError("Missing HA authentication request")
                        await ws.send(json.dumps({"type": "auth", "access_token": server.apiKey}))
                        if (await receive()).get("type") != "auth_ok":
                            raise PermissionError
                        await ws.send(json.dumps({"id": 1, "type": "subscribe_events", "event_type": "state_changed"}))
                        ack = await receive()
                        if ack.get("type") != "result" or ack.get("id") != 1 or not ack.get("success"):
                            raise PermissionError
                        backoff = 1.0
                        # Reserve reads before processing events. A newer event wins even during resync.
                        resync = asyncio.create_task(feed.snapshot(feed.tracked(), force=True))
                        try:
                            async for raw in ws:
                                message = json.loads(raw)
                                event = message.get("event") if isinstance(message, dict) else None
                                if isinstance(event, dict) and event.get("event_type") == "state_changed":
                                    data = event.get("data")
                                    if isinstance(data, dict):
                                        feed.event(data)
                        finally:
                            resync.cancel()
                            await asyncio.gather(resync, return_exceptions=True)
                        raise ConnectionError
                except Exception as error:
                    if feed.closed:
                        return
                    reason = "unauthorized" if isinstance(error, PermissionError) else "disconnected"
                    feed.invalidate(reason)
                    logger.warning("Home Assistant state stream %s. Retrying in %s seconds", reason, backoff)
                    await asyncio.sleep(backoff)
                    backoff = min(backoff * 2.0, 30.0)

        async def _handle_service_call(payload: Any, ctx: dict[str, Any]) -> Any:  # noqa: ARG001
            if not isinstance(payload, dict):
                raise HTTPException(status_code=400, detail="payload must be an object")
            try:
                body = ServiceCallRequest.model_validate(payload)
            except ValidationError as exc:
                raise HTTPException(status_code=400, detail=str(exc)) from exc
            server = await get_server(body.server_id)
            data = await _call_service(server, body.domain, body.service, body.data)
            from toposync.runtime.event_bus import EventOutcome

            return EventOutcome(result=data, stop_propagation=True, prevent_default=True)

        async def _handle_primary_action(payload: Any, ctx: dict[str, Any]) -> Any:  # noqa: ARG001
            if not isinstance(payload, dict):
                raise HTTPException(status_code=400, detail="payload must be an object")
            try:
                body = PrimaryActionRequest.model_validate(payload)
            except ValidationError as exc:
                raise HTTPException(status_code=400, detail=str(exc)) from exc
            server = await get_server(body.server_id)
            entity_id = body.entity_id
            domain = _domain_from_entity_id(entity_id)

            feed = state_feed(server)
            current_state_obj = await _fetch_state(server, entity_id)
            if current_state_obj is None:
                raise HTTPException(status_code=503, detail="Home Assistant state unavailable")
            current_state_lower = current_state_obj["state"].strip().lower()
            if domain in {"cover", "lock"}:
                stable_states = {"open", "closed"} if domain == "cover" else {"locked", "unlocked"}
                if current_state_lower not in stable_states or (
                    body.expected_state is not None and body.expected_state != current_state_lower
                ):
                    raise HTTPException(status_code=409, detail="Home Assistant state changed or is not stable")
            is_climate_on = current_state_lower not in {"", "unknown", "unavailable", "off"}

            async def _toggle() -> Any:
                if domain == "lock":
                    if current_state_lower == "locked":
                        return await _call_service(server, "lock", "unlock", {"entity_id": entity_id})
                    return await _call_service(server, "lock", "lock", {"entity_id": entity_id})
                if domain == "cover":
                    if current_state_lower == "open":
                        return await _call_service(server, "cover", "close_cover", {"entity_id": entity_id})
                    return await _call_service(server, "cover", "open_cover", {"entity_id": entity_id})
                if domain == "climate":
                    if is_climate_on:
                        return await _call_service(server, "climate", "turn_off", {"entity_id": entity_id})
                    return await _call_service(server, "climate", "turn_on", {"entity_id": entity_id})
                if domain in {"light", "switch", "fan", "input_boolean", "humidifier"}:
                    return await _call_service(server, domain, "toggle", {"entity_id": entity_id})
                return await _call_service(server, "homeassistant", "toggle", {"entity_id": entity_id})

            try:
                data = await _toggle()
            except HTTPException as error:
                if error.status_code in {401, 403}:
                    feed.publish(entity_id, feed.reserve(), reason=HTTP_REASONS[error.status_code])
                raise
            updated = await _fetch_state_until_changed(feed, entity_id, prev_state=current_state_lower)
            state = updated["state"]

            from toposync.runtime.event_bus import EventOutcome

            return EventOutcome(
                result={"entity_id": entity_id, "state": state, "live_state": updated, "raw": data},
                stop_propagation=True,
                prevent_default=True,
            )

        bus.on("home_assistant.service_call", _handle_service_call, priority=50)
        bus.on("home_assistant.primary_action_requested", _handle_primary_action, priority=50)

        registry = getattr(app.state, "pipeline_operator_registry", None)
        if isinstance(registry, OperatorRegistry):
            register_home_assistant_pipeline_operators(registry)

        @app.get("/api/home_assistant/{server_id}/stream")
        async def ha_stream(request: Request, server_id: str, entity_ids: str = "") -> StreamingResponse:
            server = await get_server(server_id)
            ids = [s.strip() for s in entity_ids.split(",") if s.strip()]
            ids = ids[:300]
            if not ids:
                raise HTTPException(status_code=400, detail="entity_ids is required")
            ids_set = set(ids)

            feed = state_feed(server)

            async def gen():
                sub = Subscription(ids_set)
                feed.subscribers.add(sub)
                if feed.listener is None or feed.listener.done():
                    feed.listener = asyncio.create_task(_state_listener(feed))
                try:
                    snapshot = await feed.snapshot(ids_set)
                    sub.pending.clear()
                    sub.changed.clear()
                    yield _sse("snapshot", snapshot)
                    while (sub.pending or not feed.closed) and not await request.is_disconnected():
                        try:
                            await asyncio.wait_for(sub.changed.wait(), timeout=10)
                        except TimeoutError:
                            yield ": ping\n\n"
                        await list_servers()
                        sub.changed.clear()
                        while sub.pending:
                            key = sub.pending.pop()
                            yield _sse("state_changed", {"entity_id": key, "state": feed.project(key)})
                finally:
                    feed.subscribers.discard(sub)
                    if not feed.subscribers and feed.listener:
                        listener, feed.listener = feed.listener, None
                        listener.cancel()
                        await asyncio.gather(listener, return_exceptions=True)

            return StreamingResponse(
                gen(),
                media_type="text/event-stream",
                headers={"Cache-Control": "no-cache", "X-Accel-Buffering": "no"},
            )

        return None

    async def shutdown(self) -> None:
        listeners = [feed.listener for feed in self._feeds.values() if feed.listener]
        for feed in self._feeds.values():
            feed.close()
        self._feeds.clear()
        await asyncio.gather(*listeners, return_exceptions=True)

        if self._http is not None:
            try:
                await self._http.aclose()
            except Exception:  # noqa: BLE001
                pass
            self._http = None
        return None
