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
from toposync.runtime.composition_files import ElementFiles, element_files, register_package_element
from toposync.runtime.event_bus import EventBus
from toposync.runtime.config_store import ConfigStore
from toposync.runtime.pipelines.operator_registry import OperatorRegistry
from toposync.runtime.services import ServiceRegistry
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
    entity_ids: list[str] = Field(default_factory=list)


class ServiceCallRequest(BaseModel):
    server_id: str
    domain: str
    service: str
    data: dict[str, Any] = Field(default_factory=dict)


class PrimaryActionRequest(BaseModel):
    server_id: str
    entity_id: str


class HomeAssistantServicePublic(BaseModel):
    domain: str
    service: str
    name: str = ""
    description: str = ""


@dataclass(slots=True)
class _RegistryCacheEntry:
    at: float
    data: RegistryResponse


@dataclass(slots=True, eq=False)
class _StateSubscriber:
    queue: asyncio.Queue[dict[str, Any]]
    entity_ids: set[str]


@dataclass(slots=True)
class _HaStateEnvelope:
    entity_id: str
    state: dict[str, Any]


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
        self._state_cache: dict[str, dict[str, dict[str, Any]]] = {}
        self._state_cache_at: dict[str, dict[str, float]] = {}
        self._state_tasks: dict[str, asyncio.Task[None]] = {}
        self._state_subscribers: dict[str, set[_StateSubscriber]] = {}
        self._state_lock = asyncio.Lock()
        self._state_tracked: dict[str, set[str]] = {}
        self._state_stop: dict[str, asyncio.Event] = {}
        self._state_server_sig: dict[str, tuple[str, str, str]] = {}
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
        state_cache_ttl_s = 1.5
        register_extension_shutdown_callback(app, self.shutdown)

        def _config_store() -> ConfigStore:
            store = getattr(app.state, "config_store", None)
            if store is None:
                raise RuntimeError("Toposync config_store not available")
            return store

        async def list_servers() -> list[HomeAssistantServer]:
            settings = await _config_store().get_settings()
            ext = settings.extensions.get(EXTENSION_ID, {})
            ext_settings = ext if isinstance(ext, dict) else {}
            return resolve_home_assistant_servers(ext_settings)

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
            ids = [i.strip() for i in body.entity_ids if i.strip()]
            if not ids:
                return {}
            client = self._http
            if client is None:
                raise HTTPException(status_code=500, detail="HA client not ready")

            async def _fetch_one(entity_id: str) -> tuple[str, Any | None]:
                try:
                    url = f"{server.apiBase}/states/{entity_id}"
                    res = await client.get(url, headers={"Authorization": f"Bearer {server.apiKey}"})
                    if res.status_code >= 400:
                        return entity_id, None
                    data = res.json()
                    return entity_id, data
                except Exception:  # noqa: BLE001
                    return entity_id, None

            cache = self._state_cache.setdefault(server.id, {})
            cache_at = self._state_cache_at.setdefault(server.id, {})
            out: dict[str, Any] = {}
            missing: list[str] = []
            now = time.monotonic()
            for eid in ids:
                cached = cache.get(eid)
                if isinstance(cached, dict):
                    out[eid] = cached
                    if now - cache_at.get(eid, 0.0) >= state_cache_ttl_s:
                        missing.append(eid)
                    continue
                missing.append(eid)

            if missing:
                pairs = await asyncio.gather(*(_fetch_one(eid) for eid in missing))
                fetched_at = time.monotonic()
                for eid, data in pairs:
                    if data is None:
                        continue
                    if isinstance(data, dict):
                        cache[eid] = data
                        cache_at[eid] = fetched_at
                    out[eid] = data

            return out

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
            if res.status_code == 401:
                raise HTTPException(status_code=401, detail="HA auth failed")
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

            res = await client.post(
                f"{server.apiBase}/states/{normalized_entity_id}",
                headers={"Authorization": f"Bearer {server.apiKey}"},
                json={"state": normalized_state, "attributes": dict(attributes or {})},
            )
            if res.status_code == 401:
                raise HTTPException(status_code=401, detail="HA auth failed")
            if res.status_code >= 400:
                raise HTTPException(status_code=502, detail=f"HA set state failed: {res.status_code}")
            try:
                payload = res.json()
            except Exception:  # noqa: BLE001
                payload = None
            if isinstance(payload, dict):
                self._state_cache.setdefault(server.id, {})[normalized_entity_id] = payload
                self._state_cache_at.setdefault(server.id, {})[normalized_entity_id] = time.monotonic()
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
            client = self._http
            if client is None:
                raise HTTPException(status_code=500, detail="HA client not ready")
            url = f"{server.apiBase}/states/{entity_id}"
            try:
                res = await client.get(url, headers={"Authorization": f"Bearer {server.apiKey}"})
                if res.status_code == 401:
                    raise HTTPException(status_code=401, detail="HA auth failed")
                if res.status_code >= 400:
                    return None
                payload = res.json()
                return payload if isinstance(payload, dict) else None
            except HTTPException:
                raise
            except Exception:  # noqa: BLE001
                return None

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
            server: HomeAssistantServer,
            entity_id: str,
            *,
            prev_state: str,
            timeout_s: float = 4.0,
        ) -> dict[str, Any] | None:
            prev = prev_state.strip().lower()
            deadline = time.monotonic() + max(0.1, timeout_s)
            delay = 0.18
            last: dict[str, Any] | None = None
            while time.monotonic() < deadline:
                st = await _fetch_state(server, entity_id)
                if isinstance(st, dict):
                    last = st
                    next_state = str(st.get("state", "")).strip().lower()
                    if next_state and next_state not in {"unknown", "unavailable"} and next_state != prev:
                        return st
                await asyncio.sleep(delay)
                delay = min(delay * 1.4, 0.9)
            return last

        async def _ensure_state_listener(server: HomeAssistantServer) -> None:
            async with self._state_lock:
                sig = server.cache_signature()
                prev_sig = self._state_server_sig.get(server.id)
                task = self._state_tasks.get(server.id)
                if task and not task.done() and prev_sig == sig:
                    return

                if task and not task.done() and prev_sig != sig:
                    stop = self._state_stop.get(server.id)
                    if stop is not None:
                        stop.set()
                    try:
                        task.cancel()
                    except Exception:  # noqa: BLE001
                        pass
                    self._state_tasks.pop(server.id, None)
                    self._state_stop.pop(server.id, None)
                    self._state_cache.pop(server.id, None)
                    self._state_cache_at.pop(server.id, None)
                    self._state_tracked.pop(server.id, None)
                    self._state_subscribers.pop(server.id, None)
                    self._state_server_sig.pop(server.id, None)
                stop = self._state_stop.get(server.id)
                if stop is None:
                    stop = asyncio.Event()
                    self._state_stop[server.id] = stop

                self._state_server_sig[server.id] = sig
                self._state_tasks[server.id] = asyncio.create_task(_state_listener(server, stop))

        async def _state_listener(server: HomeAssistantServer, stop: asyncio.Event) -> None:
            backoff = 1.0
            ws_url = server.websocketUrl
            while not stop.is_set():
                try:
                    async with websockets.connect(
                        ws_url,
                        open_timeout=8,
                        close_timeout=2,
                        max_size=2**23,
                        ping_interval=20,
                        ping_timeout=20,
                    ) as ws:
                        hello_raw = await asyncio.wait_for(ws.recv(), timeout=8)
                        if not isinstance(hello_raw, str):
                            raise RuntimeError("HA websocket error")
                        hello = json.loads(hello_raw)
                        if not isinstance(hello, dict) or hello.get("type") != "auth_required":
                            raise RuntimeError("HA websocket auth error")

                        await ws.send(json.dumps({"type": "auth", "access_token": server.apiKey}))
                        auth_raw = await asyncio.wait_for(ws.recv(), timeout=8)
                        if not isinstance(auth_raw, str):
                            raise RuntimeError("HA websocket auth error")
                        auth = json.loads(auth_raw)
                        if not isinstance(auth, dict) or auth.get("type") != "auth_ok":
                            raise RuntimeError("HA websocket auth failed")

                        await ws.send(json.dumps({"id": 1, "type": "subscribe_events", "event_type": "state_changed"}))

                        # Drain the subscription ack (best-effort).
                        for _ in range(6):
                            msg_raw = await asyncio.wait_for(ws.recv(), timeout=8)
                            if not isinstance(msg_raw, str):
                                continue
                            msg = json.loads(msg_raw)
                            if isinstance(msg, dict) and msg.get("type") == "result" and msg.get("id") == 1:
                                break

                        backoff = 1.0
                        while not stop.is_set():
                            try:
                                msg_raw = await asyncio.wait_for(ws.recv(), timeout=30)
                            except asyncio.TimeoutError:
                                continue
                            if not isinstance(msg_raw, str):
                                continue
                            try:
                                msg_obj = json.loads(msg_raw)
                            except Exception:  # noqa: BLE001
                                continue
                            if not isinstance(msg_obj, dict) or msg_obj.get("type") != "event":
                                continue
                            event = msg_obj.get("event")
                            if not isinstance(event, dict) or event.get("event_type") != "state_changed":
                                continue
                            data = event.get("data")
                            if not isinstance(data, dict):
                                continue
                            entity_id = str(data.get("entity_id", "")).strip()
                            if not entity_id:
                                continue
                            new_state = data.get("new_state")
                            if not isinstance(new_state, dict):
                                continue

                            envelope = _HaStateEnvelope(entity_id=entity_id, state=new_state)
                            tracked = self._state_tracked.get(server.id, set())
                            if entity_id not in tracked:
                                continue

                            self._state_cache.setdefault(server.id, {})[entity_id] = new_state
                            self._state_cache_at.setdefault(server.id, {})[entity_id] = time.monotonic()

                            subs = self._state_subscribers.get(server.id)
                            if not subs:
                                continue
                            payload = {"entity_id": envelope.entity_id, "state": envelope.state}
                            for sub in list(subs):
                                if entity_id not in sub.entity_ids:
                                    continue
                                try:
                                    sub.queue.put_nowait(payload)
                                except asyncio.QueueFull:
                                    try:
                                        sub.queue.get_nowait()
                                    except asyncio.QueueEmpty:
                                        pass
                                    try:
                                        sub.queue.put_nowait(payload)
                                    except asyncio.QueueFull:
                                        pass
                except Exception:  # noqa: BLE001
                    await asyncio.sleep(backoff)
                    backoff = min(backoff * 2.0, 30.0)

        async def _track_entities(server: HomeAssistantServer, entity_ids: set[str]) -> dict[str, dict[str, Any]]:
            await _ensure_state_listener(server)
            async with self._state_lock:
                tracked = self._state_tracked.setdefault(server.id, set())
                tracked.update(entity_ids)

                cache = self._state_cache.setdefault(server.id, {})
                cache_at = self._state_cache_at.setdefault(server.id, {})

            now = time.monotonic()
            missing = [eid for eid in entity_ids if eid not in cache or now - cache_at.get(eid, 0.0) >= state_cache_ttl_s]
            if missing:
                results = await asyncio.gather(*(_fetch_state(server, eid) for eid in missing))
                async with self._state_lock:
                    fetched_at = time.monotonic()
                    for eid, st in zip(missing, results, strict=False):
                        if isinstance(st, dict):
                            cache[eid] = st
                            cache_at[eid] = fetched_at

            return {eid: cache[eid] for eid in entity_ids if eid in cache}

        async def _register_subscriber(server: HomeAssistantServer, entity_ids: set[str]) -> _StateSubscriber:
            sub = _StateSubscriber(queue=asyncio.Queue(maxsize=250), entity_ids=set(entity_ids))
            async with self._state_lock:
                self._state_subscribers.setdefault(server.id, set()).add(sub)
                self._state_tracked.setdefault(server.id, set()).update(entity_ids)
            return sub

        async def _unregister_subscriber(server_id: str, sub: _StateSubscriber) -> None:
            async with self._state_lock:
                subs = self._state_subscribers.get(server_id)
                if subs:
                    subs.discard(sub)

                remaining = subs or set()
                tracked: set[str] = set()
                for s in remaining:
                    tracked.update(s.entity_ids)
                self._state_tracked[server_id] = tracked

                cache = self._state_cache.get(server_id)
                if cache is not None:
                    for key in list(cache.keys()):
                        if key not in tracked:
                            cache.pop(key, None)

                cache_at = self._state_cache_at.get(server_id)
                if cache_at is not None:
                    for key in list(cache_at.keys()):
                        if key not in tracked:
                            cache_at.pop(key, None)

                if not remaining:
                    stop = self._state_stop.get(server_id)
                    if stop is not None:
                        stop.set()
                    task = self._state_tasks.get(server_id)
                    if task is not None:
                        try:
                            task.cancel()
                        except Exception:  # noqa: BLE001
                            pass
                    self._state_tasks.pop(server_id, None)
                    self._state_stop.pop(server_id, None)
                    self._state_server_sig.pop(server_id, None)
                    self._state_cache.pop(server_id, None)
                    self._state_cache_at.pop(server_id, None)
                    self._state_tracked.pop(server_id, None)
                    self._state_subscribers.pop(server_id, None)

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

            current_state_obj = self._state_cache.get(server.id, {}).get(entity_id)
            if not isinstance(current_state_obj, dict):
                current_state_obj = await _fetch_state(server, entity_id)
                if isinstance(current_state_obj, dict):
                    self._state_cache.setdefault(server.id, {})[entity_id] = current_state_obj

            current_state = str(current_state_obj.get("state", "")).strip() if isinstance(current_state_obj, dict) else ""
            current_state_lower = current_state.lower()
            is_locked = current_state_lower == "locked"
            is_cover_open = current_state_lower not in {"", "unknown", "unavailable", "closed", "closing"}
            is_climate_on = current_state_lower not in {"", "unknown", "unavailable", "off"}

            async def _toggle() -> Any:
                if domain == "lock":
                    if is_locked:
                        return await _call_service(server, "lock", "unlock", {"entity_id": entity_id})
                    return await _call_service(server, "lock", "lock", {"entity_id": entity_id})
                if domain == "cover":
                    if is_cover_open:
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
            except HTTPException:
                data = await _call_service(server, "homeassistant", "toggle", {"entity_id": entity_id})

            updated = await _fetch_state_until_changed(server, entity_id, prev_state=current_state_lower)
            if isinstance(updated, dict):
                self._state_cache.setdefault(server.id, {})[entity_id] = updated
                self._state_cache_at.setdefault(server.id, {})[entity_id] = time.monotonic()

            state_raw = updated.get("state") if isinstance(updated, dict) else None
            state = str(state_raw) if state_raw is not None else None

            from toposync.runtime.event_bus import EventOutcome

            return EventOutcome(
                result={"entity_id": entity_id, "state": state, "raw": data},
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

            snapshot = await _track_entities(server, ids_set)
            sub = await _register_subscriber(server, ids_set)

            async def gen():
                yield _sse("snapshot", snapshot)
                last_ping = time.time()
                try:
                    while True:
                        if await request.is_disconnected():
                            break
                        try:
                            msg = await asyncio.wait_for(sub.queue.get(), timeout=15)
                            yield _sse("state_changed", msg)
                            last_ping = time.time()
                        except asyncio.TimeoutError:
                            now = time.time()
                            if now - last_ping >= 10:
                                yield ": ping\n\n"
                                last_ping = now
                finally:
                    await _unregister_subscriber(server.id, sub)

            return StreamingResponse(
                gen(),
                media_type="text/event-stream",
                headers={"Cache-Control": "no-cache", "X-Accel-Buffering": "no"},
            )

        return None

    async def shutdown(self) -> None:
        for stop in self._state_stop.values():
            stop.set()
        for task in self._state_tasks.values():
            try:
                task.cancel()
            except Exception:  # noqa: BLE001
                pass
        self._state_tasks.clear()
        self._state_stop.clear()
        self._state_server_sig.clear()
        self._state_cache.clear()
        self._state_cache_at.clear()
        self._state_subscribers.clear()
        self._state_tracked.clear()

        if self._http is not None:
            try:
                await self._http.aclose()
            except Exception:  # noqa: BLE001
                pass
            self._http = None
        return None
