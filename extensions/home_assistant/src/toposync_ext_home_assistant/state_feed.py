"""Order HA observations at their source, then project them at delivery time."""
from __future__ import annotations

import asyncio
from dataclasses import dataclass, field
from time import monotonic, time_ns
from typing import Any

import httpx

from .connection import HomeAssistantServer

TTL_MS = 1500
ACCESS_FAILURES = {"unauthorized", "forbidden", "configuration_changed"}
HTTP_REASONS = {401: "unauthorized", 403: "forbidden", 404: "removed"}
_generation = 0


def _next_generation() -> int:
    global _generation
    _generation = max(_generation + 1, time_ns() // 1000)
    return _generation


@dataclass(slots=True)
class Observation:
    sequence: int
    reason: str | None = None
    value: dict[str, Any] | None = None
    observed_at: float | None = None
    last_known_state: str | None = None
    requires_permission: bool = False


@dataclass(eq=False)
class Subscription:
    entity_ids: set[str]
    pending: set[str] = field(default_factory=set)
    changed: asyncio.Event = field(default_factory=asyncio.Event)


class StateFeed:
    def __init__(self, server: HomeAssistantServer, client: httpx.AsyncClient) -> None:
        self.server = server
        self.client = client
        self.generation = _next_generation()
        self._sequence = 0
        self._records: dict[str, Observation] = {}
        self._refresh_locks: dict[str, asyncio.Lock] = {}
        self.subscribers: set[Subscription] = set()
        self.listener: asyncio.Task | None = None
        self.closed = False

    def tracked(self) -> set[str]:
        return {key for sub in self.subscribers for key in sub.entity_ids}

    def reserve(self) -> tuple[int, int]:
        self._sequence += 1
        return self.generation, self._sequence

    def publish(
        self, entity_id: str, ticket: tuple[int, int], value: Any = None, reason: str | None = None,
    ) -> None:
        previous = self._records.get(entity_id)
        generation, sequence = ticket
        if self.closed or generation != self.generation or (previous and sequence <= previous.sequence):
            return
        if not reason:
            state = value.get("state") if isinstance(value, dict) else None
            if not isinstance(state, str) or not state.strip() or value.get("entity_id", entity_id) != entity_id:
                reason = "invalid_response"
            elif state.strip().lower() == "unavailable":
                reason = "unavailable"
            elif state.strip().lower() == "unknown" and not entity_id.startswith("tts."):
                # TTS reports the last synthesis time, which can be unknown until the first request.
                reason = "unknown"
        record = Observation(sequence, reason)
        if reason:
            record.requires_permission = reason in ACCESS_FAILURES or bool(previous and previous.requires_permission)
        if not reason:
            record.value = value
            record.observed_at = monotonic()
            record.last_known_state = state
        elif previous and reason != "removed" and reason not in ACCESS_FAILURES:
            record.observed_at = previous.observed_at
            record.last_known_state = previous.last_known_state
        self._records[entity_id] = record
        for sub in self.subscribers:
            if entity_id in sub.entity_ids:
                sub.pending.add(entity_id)
                sub.changed.set()

    def invalidate(self, reason: str) -> None:
        self.generation = _next_generation()
        for entity_id in self.tracked().union(self._records):
            self.publish(entity_id, self.reserve(), reason=reason)

    def close(self) -> None:
        self.invalidate("configuration_changed")
        self.closed = True
        if self.listener:
            self.listener.cancel()

    def project(self, entity_id: str) -> dict[str, Any]:
        record = self._records.get(entity_id, Observation(0, "pending"))
        age = None if record.observed_at is None else max(0, int((monotonic() - record.observed_at) * 1000))
        remaining = max(0, TTL_MS - age) if record.value and age is not None else 0
        reason = record.reason or (None if remaining else "expired")
        status = "current" if not reason else reason if reason in {"removed", "expired"} else "unavailable"
        meta = {"generation": self.generation, "sequence": record.sequence, "status": status,
                "reason": reason, "age_ms": age, "valid_for_ms": remaining}
        if reason and record.last_known_state is not None:
            meta["last_known_state"] = record.last_known_state
        payload = record.value if remaining else {"state": "unavailable"}
        return {**payload, "entity_id": entity_id, "toposync": meta}

    async def refresh_shared(self, entity_id: str) -> None:
        # Concurrent bindings share the same ordered observation, including failures.
        lock = self._refresh_locks.setdefault(entity_id, asyncio.Lock())
        sequence = self.project(entity_id)["toposync"]["sequence"]
        async with lock:
            if self.project(entity_id)["toposync"]["sequence"] == sequence:
                ticket = self.reserve()
                try:
                    await asyncio.wait_for(self._refresh(entity_id, ticket, renew=True), timeout=2.5)
                except TimeoutError:
                    self.publish(entity_id, ticket, reason="request_failed")

    def refresh(self, entity_id: str, *, force: bool = False, renew: bool = False):
        return self._refresh(entity_id, self.reserve(), force=force, renew=renew)

    async def _refresh(self, entity_id: str, ticket: tuple[int, int], *, force: bool = False, renew: bool = False) -> None:
        # A polling client can renew shortly before expiry. A cache hit never renews the observation.
        if self.closed or (not force and self.project(entity_id)["toposync"]["valid_for_ms"] > (650 if renew else 0)):
            return
        try:
            response = await self.client.get(
                f"{self.server.apiBase}/states/{entity_id}", headers={"Authorization": f"Bearer {self.server.apiKey}"},
            )
            if response.status_code != 200:
                self.publish(entity_id, ticket, reason=HTTP_REASONS.get(response.status_code, "request_failed"))
            else:
                self.publish(entity_id, ticket, response.json())
        except httpx.HTTPError:
            self.publish(entity_id, ticket, reason="request_failed")
        except ValueError:
            self.publish(entity_id, ticket, reason="invalid_response")

    def snapshot(self, ids: set[str], **options: bool):
        tickets = {key: self.reserve() for key in ids}

        async def collect() -> dict[str, Any]:
            await asyncio.gather(*(self._refresh(key, ticket, **options) for key, ticket in tickets.items()))
            return {key: self.project(key) for key in ids}

        return collect()

    def event(self, data: dict[str, Any]) -> None:
        entity_id = data.get("entity_id")
        if not isinstance(entity_id, str) or "new_state" not in data or entity_id not in self.tracked():
            return
        current = self._records.get(entity_id)
        if current and current.requires_permission:
            return  # Require confirmation from a permitted entity read first.
        value = data["new_state"]
        self.publish(entity_id, self.reserve(), value, "removed" if value is None else None)
