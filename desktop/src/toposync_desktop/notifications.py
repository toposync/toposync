"""Local Desktop delivery bound to a browser session opened by the controller."""
import asyncio
from hashlib import sha256
import logging
import os
import socket
import time
from typing import Literal

from fastapi import HTTPException, Request
from pydantic import BaseModel, ConfigDict, StrictBool
from toposync.runtime.auth import AuthContext
from toposync.runtime.notifications.access import can_read_notification

from .alerts import LEVELS, sign, verify


class Preferences(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)
    enabled: StrictBool = True
    minimum_priority: Literal["low", "medium", "high"] = "high"
    revision: int = 0


class Binding(BaseModel):
    proof: str


class DesktopNotifications:
    def __init__(self, root, address):
        port, secret = address.split(":")
        self.port = int(port)
        self.key = bytes.fromhex(secret)
        self.root = root
        self.session = None
        self.last_open = 0
        self.last_test = float("-inf")
        self.preferences = Preferences()
        self.queue = asyncio.Queue(maxsize=64)
        self.worker = None
        self.recent = {}

    def send(self, action):
        with socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as sender:
            sender.setblocking(False)
            sender.sendto(sign(self.key, action).encode(), ("127.0.0.1", self.port))

    def enqueue(self, identifier):
        if not self.session or not self.preferences.enabled:
            return
        now = time.time()
        self.recent = {key: stamp for key, stamp in self.recent.items() if 0 <= now - stamp < 30}
        if identifier in self.recent:
            return
        if len(self.recent) >= self.queue.maxsize:
            del self.recent[next(iter(self.recent))]
        self.recent[identifier] = now
        if self.queue.full():
            self.queue.get_nowait()
            logging.warning("Desktop notification queue full")
        self.queue.put_nowait((now, identifier, self.last_open, self.preferences))
        if self.worker is None or self.worker.done():
            self.worker = asyncio.create_task(self.drain())

    def resolve(self, identifier, session_id):
        auth = self.state.auth
        session = auth.store.current_session(session_id)
        if not session:
            return
        context = AuthContext(auth._principal_from_user(session.user), auth.mode, False)
        notice = self.state.notifications.get_sync(
            identifier, read_filter=lambda payload: can_read_notification(auth, context, payload)
        )
        if notice:
            return notice["priority"]

    async def drain(self):
        while not self.queue.empty():
            start, identifier, generation, prefs = self.queue.get_nowait()
            try:
                if generation != self.last_open or prefs is not self.preferences:
                    continue
                level = await asyncio.to_thread(self.resolve, identifier, self.session.token_id)
                if (generation == self.last_open and prefs is self.preferences
                        and 0 <= time.time() - start < 30 and level in LEVELS
                        and LEVELS.index(level) >= LEVELS.index(prefs.minimum_priority)):
                    self.send(level)
            except Exception:
                logging.warning("Desktop notification unavailable", exc_info=True)

    def install(self, app, port):
        from .identity import HOST

        self.state = app.state
        authority = f"{HOST}:{port}"
        path = "/api/desktop/notifications"

        def authorize(request, *, bind=False):
            auth = self.state.auth
            context = request.state.auth_context
            if (request.headers.get("host") != authority or context.agent_token
                    or request.headers.get("x-toposync-desktop") != "1"
                    or (request.method != "GET" and request.headers.get("origin") != "http://" + authority)):
                raise HTTPException(403)
            principal = auth.authorize(context=context, action="core:notifications:read")
            raw = context.cookies_to_set[1] if context.cookies_to_set else request.cookies.get(auth.refresh_cookie_name)
            session = auth.store.get_refresh_session(raw) if raw else None
            if not session or session.user.id != principal.user_id:
                raise HTTPException(403)
            if not bind:
                active = self.session and auth.store.current_session(self.session.token_id)
                if not active or active.token_id != session.token_id:
                    raise HTTPException(403)
                self.session = active
            return session

        @app.post(path + "/bind")
        async def bind(request: Request, data: Binding):
            session = authorize(request, bind=True)
            proof = verify(self.key, data.proof, 300, self.last_open)
            if not proof or proof[1] != "bind":
                raise HTTPException(403)
            self.last_open = proof[0]
            self.recent.clear()
            self.session = session
            self.file = self.root / ("notifications-" + sha256(session.user.id.encode()).hexdigest() + ".json")
            try:
                self.preferences = Preferences.model_validate_json(self.file.read_bytes())
            except FileNotFoundError:
                self.preferences = Preferences()
            except (OSError, ValueError):
                self.preferences = Preferences(enabled=False)
                raise HTTPException(503, "Preferences unavailable") from None
            self.state.notifications.on_live_notification = self.enqueue
            return self.preferences

        @app.get(path)
        async def settings(request: Request):
            authorize(request)
            return self.preferences

        @app.put(path)
        async def change(request: Request, data: Preferences):
            authorize(request)
            if data.revision != self.preferences.revision:
                raise HTTPException(409)
            data.revision += 1
            temporary = self.file.with_suffix(".tmp")
            try:
                temporary.write_text(data.model_dump_json(), encoding="utf8")
                os.replace(temporary, self.file)
            except OSError:
                raise HTTPException(503) from None
            self.preferences = data
            return data

        @app.post(path + "/test")
        async def test(request: Request):
            authorize(request)
            if not self.preferences.enabled:
                raise HTTPException(409)
            if time.monotonic() - self.last_test < 5:
                raise HTTPException(429)
            self.last_test = time.monotonic()
            try:
                self.send("test")
            except OSError:
                raise HTTPException(503) from None
            return {"requested": True}
