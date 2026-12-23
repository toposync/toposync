"""One temporal policy for individual subjects and associated camera observations.

Callers qualify positions and reject stale captures. Media time measures observed
duration. The monotonic clock only expires evidence during silence.
"""
from __future__ import annotations

from dataclasses import dataclass, field, replace
from math import inf, isfinite
from typing import Literal

from toposync.runtime.pipelines.runtime import Lifecycle, Packet


def continuity_window(evidence_timeout_seconds: float = 5.0) -> float:
    return max(30.0, evidence_timeout_seconds)


@dataclass(slots=True)
class Inventory:
    """One startup window per view, even if there are no subjects at first."""

    start: float | None = None
    finished: bool = False

    def observe(self, timestamp: float, timeout: float, packet: Packet) -> bool:
        if self.finished:
            return False
        if self.start is None:
            first = packet.metadata.get("tracking_started_at")
            self.start = first if type(first) in (float, int) and isfinite(first) and first <= timestamp else timestamp
        # Idle periods between subjects cannot rearm a restored consumer.
        self.finished = not 0 <= timestamp - self.start <= timeout
        return not self.finished


@dataclass(frozen=True, slots=True)
class VisitEvent:
    packet: Packet
    lifecycle: Lifecycle
    reason: str
    started_at: float
    fields: dict


@dataclass(slots=True)
class Visit:
    mode: Literal["presence", "entry"]
    minimum_duration_seconds: float
    evidence_timeout_seconds: float
    visit_continuity_seconds: float | None
    update_interval_seconds: float = 0.0
    last_timestamp: float = field(default=-inf, init=False)
    last_seen: float = field(default=-inf, init=False)
    last_packet: Packet | None = field(default=None, init=False)
    inside: bool | None = field(default=None, init=False)
    started_at: float | None = field(default=None, init=False)
    opened: bool = field(default=False, init=False)
    interrupted: bool = field(default=False, init=False)
    observed_entry: bool = field(default=False, init=False)
    _initial_inventory: bool = field(default=False, init=False)
    _uncertain: bool = field(default=False, init=False)
    _uncertainty: float = field(default=0.0, init=False)
    _gap: bool = field(default=False, init=False)
    _last_emitted_at: float = field(default=-inf, init=False)
    _sequence: int = field(default=0, init=False)

    def _event(self, lifecycle: Lifecycle, reason: str, packet: Packet | None = None) -> VisitEvent:
        assert self.last_packet is not None and self.started_at is not None
        self._sequence += 1
        return VisitEvent(packet or self.last_packet, lifecycle, reason, self.started_at, {
            "visit_update_sequence": self._sequence,
            "observation_state": "interrupted" if self.interrupted else "observing",
            "initial_inventory": self._initial_inventory,
            "continuity_uncertain": self._uncertain,
            "gap": self._gap,
            "duration_seconds": None if self._gap else self.last_timestamp - self.started_at,
            "last_evidence_at": self.last_timestamp,
        })

    def control(self, reason: str) -> list[VisitEvent]:
        return [self._event(Lifecycle.UPDATE, reason)] if self.opened else []

    def interrupt(self, reason: str) -> list[VisitEvent]:
        if self.visit_continuity_seconds is None:
            return self.close(reason)
        self.inside = None
        if not self.opened:
            self.started_at = self.last_packet = None
            self.observed_entry = False
            return []
        if self.interrupted:
            return []
        # A throttled confirmation must precede any control referring to it.
        outputs = []
        if self.last_timestamp > self._last_emitted_at:
            outputs.extend(self.control("confirmed"))
            self._last_emitted_at = self.last_timestamp
        self.interrupted = self._gap = True
        return outputs + self.control(reason)

    def close(self, reason: str) -> list[VisitEvent]:
        output = [self._event(Lifecycle.CLOSE, reason)] if self.opened else []
        self.started_at = self.last_packet = self.inside = None
        self.opened = self.interrupted = self.observed_entry = self._gap = False
        self._sequence = 0
        self._last_emitted_at = -inf
        return output

    def _advance(self, age: float) -> list[VisitEvent]:
        if self.visit_continuity_seconds is None:
            return self.close("evidence_gap") if age > self.evidence_timeout_seconds else []
        if age > self.visit_continuity_seconds:
            self._gap = self.interrupted = self.opened
            return self.close("inconclusive")
        if age > self.evidence_timeout_seconds:
            return self.interrupt("evidence_gap")
        return []

    def expire(self, now: float) -> list[VisitEvent]:
        if self.visit_continuity_seconds is None and now - self.last_seen > self.evidence_timeout_seconds:
            return self.close("evidence_timeout")
        return self._advance(now - self.last_seen)

    def observe(self, packet: Packet, *, inside: bool | None, timestamp: float, seen: float,
                gap: bool = False, initial_inventory: bool = False,
                uncertainty: float = 0.0, continuity_uncertain: bool = False,
                at_boundary: bool = False) -> list[VisitEvent]:
        if timestamp < self.last_timestamp:
            return []
        elapsed = timestamp - self.last_timestamp
        if self.visit_continuity_seconds is not None:
            elapsed = max(elapsed, seen - self.last_seen)
        outputs = self._advance(elapsed)
        if gap or inside is None:
            # A candidate still needs a fresh, uninterrupted confirmation interval.
            # Keep its witnessed approach from outside until the evidence expires.
            previous_side = False if self.observed_entry and not self.opened else self.inside
            outputs.extend(self.interrupt("evidence_gap" if gap else "unconfirmed"))
            if at_boundary and not gap and self.visit_continuity_seconds is not None:
                # A measured boundary can bridge a crossing, never extend the evidence clock.
                self.inside = previous_side
        if inside is None:
            return outputs
        previous = self.inside
        if not inside:
            # The outside sample establishes a boundary, never extra time inside.
            outputs.extend(self.close("left_area" if previous is True else "inconclusive"))
            self.inside = False
            self.last_seen, self.last_timestamp = seen, timestamp
            return outputs
        self.inside = True
        self.last_seen, self.last_timestamp = max(seen, self.last_seen), timestamp
        if self.started_at is None:
            if self.mode == "entry" and previous is not False:
                return outputs
            self.started_at = timestamp
            self._uncertainty = uncertainty
            self.observed_entry = previous is False
            self._initial_inventory = initial_inventory and not self.observed_entry
            self._uncertain = not self.observed_entry and (continuity_uncertain or any(
                event.reason == "inconclusive" for event in outputs))
        # Retain only the provenance of the last positive observation for controls.
        self.last_packet = replace(packet, artifacts={}) if self.visit_continuity_seconds else packet
        if not self.opened:
            if max(0.0, timestamp - self.started_at - self._uncertainty - uncertainty) < self.minimum_duration_seconds:
                return outputs
            lifecycle, reason = Lifecycle.OPEN, "confirmed"
        else:
            if not self.interrupted and timestamp - self._last_emitted_at < self.update_interval_seconds:
                return outputs
            lifecycle, reason = Lifecycle.UPDATE, "resumed" if self.interrupted else "confirmed"
        self.opened, self.interrupted = True, False
        self._last_emitted_at = timestamp
        outputs.append(self._event(lifecycle, reason, packet))
        return outputs
