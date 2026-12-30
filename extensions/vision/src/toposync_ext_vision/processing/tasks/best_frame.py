"""Select whole observations on a cadence, or improve a single tracked event's image."""

from __future__ import annotations

import time
from copy import deepcopy
from dataclasses import dataclass, replace
from typing import Any

from toposync.runtime.pipelines.execution import TransformOperatorRuntime
from toposync.runtime.pipelines.images import resolve_image_artifact_for_data
from toposync.runtime.pipelines.packet_contract import (
    resolve_frame_freshness,
    resolve_source_device_id,
    resolve_source_id,
)
from toposync.runtime.pipelines.runtime import Lifecycle, Packet
from toposync.runtime.pipelines.subject_lifecycle import ClosedSubjectLedger

from ...pipelines.schemas import BestFrameConfig, selection_budget_ms
from ..artifact_helpers import read_frame_crop_bbox01, read_frame_warp
from ..frame_quality import (
    QualityResult,
    crop_eligibility_problem,
    evaluate_frame,
    image_provenance_problem,
)

_MAX_SOURCES = 32
_MAX_EVENTS = 256
_MAX_RETAINED_BYTES = 64 * 1024 * 1024
_INACTIVE_SECONDS = 1800


@dataclass(slots=True)
class _Candidate:
    packet: Packet
    result: QualityResult
    arrived: float
    size: int


@dataclass(slots=True)
class _Window:
    last_seen: float
    available_at: float = 0
    received: int = 0
    winner: _Candidate | None = None
    gray: Any = None
    plane: tuple | None = None
    capture: tuple | None = None

    def clear_images(self) -> None:
        self.winner = self.gray = None
        self.received = 0


@dataclass(slots=True)
class _Passage:
    last_seen: float
    best: float | None = None
    received: int = 0
    domain: tuple | None = None
    sequence: int = 0
    timestamp_ms: int = -1


def _mapping(value):
    return value if isinstance(value, dict) else {}


def _record(context, **values) -> None:
    observe = getattr(context, "observe_telemetry_numeric", None)
    if observe:
        for metric, value in values.items():
            if value is not None:
                try:
                    observe(f"best_frame.{metric}", float(value), now_s=time.time())
                except Exception:
                    # Observability outages must not suppress a lifecycle packet.
                    continue


def _inspect(context, packet, reason):
    inspect = getattr(context, "inspect", None)
    if not inspect:
        return
    if reason == "pending":
        # A candidate might still win. Don't count it as a discarded input.
        if hasattr(context, "inspection_filter_reason"):
            context.inspection_filter_reason = reason
        inspect("waiting", packet, reason=reason)
    else:
        inspect("filtered", packet, reason=reason)


def _pose_problem(packet: Packet) -> str | None:
    pose = _mapping(packet.payload.get("pan_tilt_zoom_state"))
    if pose.get("motion_state") in ("moving", "settling"):
        return "ptz_moving"
    if (
        pose
        or packet.metadata.get("ptz_view_requires_qualification")
        or "ptz_geometry_safe" in packet.metadata
    ):
        if (
            pose.get("motion_state", "stable") != "stable"
            or pose.get("geometry_safe", packet.metadata.get("ptz_geometry_safe")) is not True
            or packet.metadata.get("ptz_geometry_safe") is False
        ):
            return "ptz_unknown"
    return None


def _is_control(packet: Packet) -> bool:
    subject = _mapping(packet.payload.get("subject"))
    activity = _mapping(packet.payload.get("entity_activity"))
    return (
        subject.get("observation_state") == "interrupted"
        or activity.get("reason") == "origins_changed"
    )


def _evidence_branch(packet: Packet, name: str, selected: bool) -> Packet:
    """A missing image must not turn into a missing lifecycle packet or an inherited thumbnail."""
    artifacts = dict(packet.artifacts)
    artifact = artifacts.pop(name, None)
    if selected and artifact is not None and not artifact.private:
        metadata = {
            k: v
            for k, v in artifact.metadata.items()
            if k not in ("stored_rel_path", "stored_ts_ms", "stored_size_bytes", "storage_layer")
        }
        artifacts[name] = replace(artifact, reference=None, metadata=metadata)
    payload = dict(packet.payload)
    stored = _mapping(payload.get("stored_images"))
    if name in stored:
        payload["stored_images"] = {key: value for key, value in stored.items() if key != name}
    return replace(
        packet,
        artifacts=artifacts,
        payload=payload,
        preserve_update=packet.preserve_update
        or (selected and packet.lifecycle == Lifecycle.UPDATE),
    )


def _snapshot(packet: Packet, budget: int) -> tuple[Packet, int] | None:
    # The retained copy detaches even a small view of a large capture buffer.
    size = 0
    for artifact in packet.artifacts.values():
        data = artifact.data
        if isinstance(data, (bytes, bytearray)):
            size += len(data)
        elif data is not None:
            if not hasattr(data, "nbytes") or getattr(
                getattr(data, "dtype", None), "hasobject", False
            ):
                return None
            size += int(data.nbytes)
        if size > budget:
            return None
    # deepcopy handles array views but cannot copy Python buffer views directly.
    memo = {
        id(a.data): memoryview(bytes(a.data))
        for a in packet.artifacts.values()
        if isinstance(a.data, memoryview)
    }
    return deepcopy(packet, memo), size


class BestFrameRuntime(TransformOperatorRuntime):
    inspect_output_packets = True

    def __init__(self, config: dict[str, Any]):
        self.config = BestFrameConfig.model_validate(config)
        self._period = 1 / self.config.target_fps if self.config.policy == "window" else 0
        self._windows: dict[tuple, _Window] = {}
        self._passages: dict[tuple, _Passage] = {}
        self._closed = ClosedSubjectLedger()
        self._stopped = False

    async def shutdown(self) -> None:
        self._stopped = True
        self._windows.clear()
        self._passages.clear()
        self._closed.clear()

    def _decision(
        self, packet, context, selected, reason, *, result=None, candidates=0, wait_ms=0, age=None
    ):
        score = result.quality if result else None
        decision = {
            "strategy": self.config.strategy,
            "policy": self.config.policy,
            "selected": selected,
            "reason": reason,
            "quality": score,
            "components": result.components if result else {},
            "region": result.region if result else None,
            "quality_reason": result.reason if result else None,
            "candidates": candidates,
            "wait_ms": wait_ms,
            "age_ms": age.age_seconds * 1000 if age and age.age_seconds is not None else None,
            "age_basis": age.basis if age else None,
        }
        if selected:
            _record(
                context,
                selected_quality=score,
                candidates=candidates,
                wait_ms=wait_ms,
                age_ms=decision["age_ms"],
            )
        if selected is not None:
            _record(context, selected=selected)
        if self.config.policy == "improvement":
            packet = _evidence_branch(packet, self.config.input_artifact_name, selected)
        return replace(packet, payload={**packet.payload, "best_frame": decision})

    async def _evaluate(self, packet, context, gray=None):
        start = time.monotonic()
        run = getattr(context, "run_blocking", None)
        try:
            result = (
                await run(evaluate_frame, packet, self.config, gray)
                if run
                else evaluate_frame(packet, self.config, gray)
            )
        except Exception:
            # An unavailable scorer must not break the event lifecycle or claim a score.
            return None
        _record(context, quality=result.quality, evaluation_ms=(time.monotonic() - start) * 1000)
        return result

    def _expire(self, now):
        for key, event in list(self._passages.items()):
            if now - event.last_seen >= _INACTIVE_SECONDS:
                self._closed.add(key)
                del self._passages[key]
        for key, state in list(self._windows.items()):
            if now - state.last_seen >= _INACTIVE_SECONDS and now >= state.available_at:
                del self._windows[key]

    async def process_packet(self, packet: Packet, context) -> list[Packet]:
        if self._stopped:
            return []
        now = time.monotonic()
        self._expire(now)
        source = (
            resolve_source_device_id(packet),
            resolve_source_id(packet) or str(packet.payload.get("camera_source_id") or ""),
        )
        if self.config.policy == "improvement":
            output = await self._improvement(packet, context, now, source)
            return [] if self._stopped else [output]

        key = (*source, packet.stream_id)
        state = self._windows.get(key)
        if packet.lifecycle != Lifecycle.UPDATE and self.config.policy == "window":
            outputs = self._flush_due(context, now)
            # Terminal packets can arrive with the stream identifier alone.
            for source_key, window in self._windows.items():
                if source_key == key or (not any(source) and source_key[-1] == packet.stream_id):
                    window.clear_images()
                    window.capture = window.plane = None
            outputs.append(self._decision(packet, context, False, packet.lifecycle.value))
        else:
            if state is None:
                if len(self._windows) >= _MAX_SOURCES:
                    free = [
                        k
                        for k, s in self._windows.items()
                        if not s.winner and s.available_at <= now
                    ]
                    if free:
                        del self._windows[min(free, key=lambda k: self._windows[k].last_seen)]
                if len(self._windows) < _MAX_SOURCES:
                    state = self._windows[key] = _Window(now)
            outputs = await self._scene(packet, context, now, state)

        self._schedule()
        return [] if self._stopped else outputs

    def _schedule(self):
        now = time.monotonic()
        deadline = min(
            (s.available_at for s in self._windows.values() if s.winner), default=now + 0.2
        )
        self.read_timeout_s = max(0.001, min(0.2, deadline - now))

    async def on_idle(self, context):
        now = time.monotonic()
        self._expire(now)
        outputs = self._flush_due(context, now)
        self._schedule()
        return outputs

    def _expired(self, packet, context, age, wait_s=0.0):
        # Source publication and creation of the pipeline packet are distinct
        # clocks. Neither clock may be reset when forwarding the winner.
        if (
            age.age_seconds is not None
            and (age.age_seconds + wait_s) * 1000 > self.config.maximum_age_ms
        ):
            return True
        limit = getattr(context, "downstream_max_packet_age_ms", None)
        return limit is not None and packet.age_ms() + wait_s * 1000 > selection_budget_ms(limit)

    def _flush_due(self, context, now):
        outputs = []
        for state in self._windows.values():
            candidate = state.winner
            if candidate is None or now < state.available_at:
                continue
            received, state.received, state.winner = state.received, 0, None
            age = resolve_frame_freshness(candidate.packet, now_unix=time.time())
            if age.age_seconds is None or self._expired(candidate.packet, context, age):
                _inspect(context, candidate.packet, "candidate_expired")
                _record(context, selected=False)
                continue
            state.available_at = now + self._period
            outputs.append(
                self._decision(
                    candidate.packet,
                    context,
                    True,
                    "window",
                    result=candidate.result,
                    candidates=received,
                    wait_ms=(now - candidate.arrived) * 1000,
                    age=age,
                )
            )
        return outputs

    def _admit(self, packet, state, now, context):
        if state is None:
            return "capacity"
        state.last_seen = now
        if packet.lifecycle == Lifecycle.CLOSE or _is_control(packet):
            state.clear_images()
            return "control"
        if problem := image_provenance_problem(packet, self.config.input_artifact_name):
            state.clear_images()
            return problem
        age = resolve_frame_freshness(packet, now_unix=time.time())
        if age.age_seconds is None:
            if age.reason != "capture_evidence_missing" or state.capture is not None:
                return age.reason
        else:
            evidence = packet.payload["capture_evidence"]
            capture = (
                evidence["capture_instance"],
                evidence["generation"],
                evidence["sequence"],
                evidence["published_at"],
            )
            old = state.capture
            if old:
                if (
                    capture[3] < old[3]
                    or (capture[3] == old[3] and capture[0] != old[0])
                    or (capture[0] == old[0] and capture[1:3] <= old[1:3])
                ):
                    return "out_of_order"
                if old[:2] != capture[:2]:
                    state.clear_images()
            state.capture = capture
        pose = _pose_problem(packet)
        if pose:
            state.clear_images()
            return pose
        artifact = packet.artifacts.get(self.config.input_artifact_name)
        if not artifact or artifact.private or artifact.data is None:
            return "image_unavailable"
        geometry = _mapping(artifact.metadata.get("image_geometry"))
        ptz = _mapping(packet.payload.get("pan_tilt_zoom_state"))
        transform = geometry.get("to_source")
        if transform is None:
            # Legacy crops and perspective views can move without changing dimensions.
            name = self.config.input_artifact_name
            transform = (
                read_frame_crop_bbox01(packet, selected_artifact_name=name),
                read_frame_warp(packet, selected_artifact_name=name, forward=True),
            )
        plane = (
            getattr(artifact.data, "shape", ()),
            transform,
            geometry.get("source_size"),
            ptz.get("motion_epoch", packet.metadata.get("ptz_motion_epoch")),
        )
        if plane != state.plane:
            state.clear_images()
            state.plane = plane
        if self.config.policy == "window":
            if age.age_seconds is None:
                return "freshness_unknown"
            if self._expired(packet, context, age):
                return "candidate_expired"
            # Start a non-immediate window even when its first inputs will
            # expire. Otherwise the deadline would slide forward forever.
            if (
                not state.winner
                and not state.received
                and now >= state.available_at
                and not self.config.emit_first
                and self._expired(packet, context, age, self._period)
            ):
                state.available_at = now + self._period
            if state.available_at > now and self._expired(
                packet, context, age, state.available_at - now
            ):
                state.received += 1
                state.gray = None
                return "outside_window"
        return None

    def _retained_bytes(self, replace_winner=None):
        return sum(
            (s.winner.size if s.winner and s is not replace_winner else 0)
            + int(getattr(s.gray, "nbytes", 0))
            for s in self._windows.values()
        )

    async def _scene(self, packet, context, arrived, state):
        # Invalidate a previous pose/decoder before a simultaneous deadline is reached.
        problem = self._admit(packet, state, arrived, context)
        if problem == "outside_window":
            _inspect(context, packet, problem)
            _record(context, selected=False)
            return self._flush_due(context, arrived)
        result = None
        if not problem:
            result = await self._evaluate(packet, context, state.gray)
            if self._stopped:
                return []
            if result is None:
                problem = "evaluation_failed"
            else:
                state.gray = None
                if (
                    self._retained_bytes() + getattr(result.gray, "nbytes", 0)
                    <= _MAX_RETAINED_BYTES
                ):
                    state.gray = result.gray
                if result.quality is None:
                    problem = result.reason
        if self.config.policy == "score_only":
            return [
                self._decision(
                    packet,
                    context,
                    None,
                    problem or "scored",
                    result=result,
                    candidates=int(not problem),
                )
            ]

        # A blocking scorer can consume a substantial part of the interval. Check
        # freshness and start the new quota at release, not at evaluation start.
        now = time.monotonic()
        outputs = self._flush_due(context, now)
        age = resolve_frame_freshness(packet, now_unix=time.time())
        if age.age_seconds is None and age.reason != "capture_evidence_missing":
            problem = age.reason
        elif self._expired(packet, context, age):
            problem = "candidate_expired"
        if problem:
            _, image = resolve_image_artifact_for_data(
                packet, input_artifact_name=self.config.input_artifact_name
            )
            if (
                problem in ("freshness_unknown", "ptz_unknown", "evaluation_failed")
                and self.config.strategy == "visual"
                and image is not None
                and not state.winner
                and now >= state.available_at
            ):
                state.available_at = now + self._period
                outputs.append(
                    self._decision(packet, context, True, problem, candidates=1, age=age)
                )
            else:
                _inspect(context, packet, problem)
                _record(context, selected=False)
            return outputs

        if (
            not state.winner
            and now >= state.available_at
            and (self.config.emit_first or state.received)
        ):
            # A sparse source can have no usable candidates before a delayed
            # first slot. The first valid arrival after that slot is usable.
            state.available_at = now + self._period
            count = state.received + 1
            state.received = 0
            outputs.append(
                self._decision(
                    packet,
                    context,
                    True,
                    "first" if self.config.emit_first else "window",
                    result=result,
                    candidates=count,
                    age=age,
                )
            )
            return outputs

        best = state.winner
        state.received += 1
        # A release during evaluation may have moved this frame to a new slot.
        deadline = state.available_at if state.available_at > now else now + self._period
        if self._expired(packet, context, age, deadline - now):
            _inspect(context, packet, "outside_window")
            _record(context, selected=False)
            return outputs
        # A high-scoring picture that cannot be used at the next slot must
        # not prevent a younger, lower-scoring picture from taking that slot.
        expires = False
        if best:
            prior = resolve_frame_freshness(best.packet, now_unix=time.time())
            expires = prior.age_seconds is None or self._expired(
                best.packet, context, prior, state.available_at - now
            )
            if not expires and (best.result.priority, best.result.quality) > (
                result.priority,
                result.quality,
            ):
                _inspect(context, packet, "lower_quality")
                _record(context, selected=False)
                return outputs
        budget = _MAX_RETAINED_BYTES - self._retained_bytes(replace_winner=state)
        snapshot = _snapshot(packet, budget)
        if snapshot is None:
            state.received -= 1
            _inspect(context, packet, "capacity")
            _record(context, selected=False)
            return outputs
        frozen, size = snapshot
        if best:
            _inspect(context, best.packet, "candidate_expired" if expires else "superseded")
            _record(context, selected=False)
        else:
            state.available_at = deadline
        state.winner = _Candidate(frozen, replace(result, gray=None), arrived, size)
        _inspect(context, packet, "pending")
        return outputs

    async def _improvement(self, packet, context, now, source):
        def skip(reason):
            return self._decision(packet, context, False, reason)

        subject = _mapping(packet.payload.get("subject"))
        event_id = packet.payload.get("event_id")
        if subject.get("type") != "event" or not event_id or event_id != subject.get("id"):
            return skip("missing_event")
        origin = str(packet.payload.get("source_stream_id") or packet.stream_id)
        key = (origin, repr(source), str(event_id))
        event = self._passages.get(key)
        if self._closed.observe(key, subject, retain=False):
            return skip("closed_or_invalid_event")
        if packet.lifecycle == Lifecycle.CLOSE:
            self._closed.close(key, subject)
            self._passages.pop(key, None)
            return skip("closed")
        if packet.lifecycle == Lifecycle.OPEN:
            if event is not None:
                return skip("duplicate_open")
            if (
                len(self._passages) >= _MAX_EVENTS
                or self._closed.capacity_reached
                or self._closed.observe(key, subject)
            ):
                return skip("capacity")
            event = self._passages[key] = _Passage(now)
        if event is None:
            return skip("missing_open")
        event.last_seen = now
        if _is_control(packet):
            return skip("control")
        _, image = resolve_image_artifact_for_data(
            packet, input_artifact_name=self.config.input_artifact_name
        )
        if image is None:
            return skip("image_unavailable")
        if problem := image_provenance_problem(packet, self.config.input_artifact_name):
            return skip(problem)
        evidence = _mapping(packet.payload.get("capture_evidence"))
        domain = (
            evidence.get("capture_instance"),
            evidence.get("generation"),
            _mapping(packet.payload.get("source")).get("clock_domain"),
        )
        sequence = evidence.get("sequence")
        # Match StoreImages' millisecond timestamp, without its envelope fallback.
        ts = _mapping(packet.payload.get("media")).get("ts", packet.payload.get("frame_ts"))
        if type(ts) not in (int, float) or not 0 < ts < 2**53:
            return skip("missing_timestamp")
        timestamp_ms = int(ts * 1000)
        if (event.domain and event.domain != domain) or timestamp_ms < event.timestamp_ms:
            self._closed.add(key)
            del self._passages[key]
            return skip("capture_changed")
        if timestamp_ms == event.timestamp_ms or (
            type(sequence) is int and sequence <= event.sequence
        ):
            return skip("duplicate_observation")
        event.domain = domain
        event.timestamp_ms = timestamp_ms
        if type(sequence) is int:
            event.sequence = sequence
        if problem := _pose_problem(packet):
            return skip(problem)
        requirements = getattr(context, "downstream_requirements", ())
        if requirements and (
            problem := crop_eligibility_problem(packet, self.config, requirements)
        ):
            return skip(problem)
        result = await self._evaluate(packet, context)
        if result is None or self._stopped:
            return skip("evaluation_failed")
        score = result.quality
        if score is None:
            return self._decision(packet, context, False, result.reason, result=result)
        event.received += 1
        selected = event.best is None or (
            score > event.best and score + 1e-12 >= event.best + self.config.minimum_improvement
        )
        if selected:
            event.best = score
        return self._decision(
            packet,
            context,
            selected,
            "improved" if selected else "below_margin",
            result=result,
            candidates=event.received,
        )
