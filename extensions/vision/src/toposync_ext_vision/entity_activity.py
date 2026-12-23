"""Coalesce mapped observations or legacy local occurrences by M3 membership."""

import math
import time
import uuid
from collections import OrderedDict
from dataclasses import dataclass, field, replace
from typing import Literal

from pydantic import BaseModel, ConfigDict, Field

from .identity.pipelines import current_member_binding

from toposync.runtime.pipelines import TransformOperatorRuntime
from toposync.runtime.pipelines.packet_contract import resolve_frame_freshness, resolve_source_id
from toposync.runtime.pipelines.runtime import Lifecycle, Packet
from toposync.runtime.pipelines.subject_lifecycle import ClosedSubjectLedger
from toposync_ext_cameras.visit_lifecycle import Inventory, Visit, VisitEvent


class EntityActivityConfig(BaseModel):
    model_config = ConfigDict(extra="forbid", allow_inf_nan=False)
    scope: str = Field(default="", max_length=128)
    mode: Literal["occurrence", "route"] = "occurrence"
    evidence_timeout_seconds: float = Field(default=5, gt=0, le=60)
    maximum_entities: int = Field(default=256, ge=1, le=4096)
    continuity_seconds: float = Field(default=120, ge=1, le=3600)
    visit_continuity_seconds: float | None = Field(default=None, gt=0, le=3600)
    minimum_duration_seconds: float = Field(default=0, ge=0, le=3600)
    visit_mode: Literal["presence", "entry"] = "presence"


@dataclass(slots=True)
class _View:
    capture: tuple[str, int, int]
    timestamp: float
    uncertainty: float
    seen: float
    inside: bool | None

    def coincides(self, timestamp, uncertainty):
        return abs(timestamp - self.timestamp) <= uncertainty + self.uncertainty


@dataclass(slots=True)
class _PendingExit:
    key: tuple[str, str, str]
    packet: Packet
    view: _View
    deadline: float


@dataclass(slots=True)
class _Entity:
    visit: Visit
    clock: str
    category: str
    last_seen: float
    members: dict[tuple[str, str, str], _View] = field(default_factory=dict)
    origins: list[tuple[str, str]] = field(default_factory=list)
    activity_id: str = ""
    sequence: int = 0
    pending_exit: _PendingExit | None = None

    def active_origins(self):
        active = {key[:2] for key, view in self.members.items() if view.inside}
        return [origin for origin in self.origins if origin in active]

    def clear_coverage(self):
        for view in self.members.values():
            view.inside = None


@dataclass(slots=True)
class _Batch:
    identifier: str
    size: int
    deadline: float
    packets: dict[int, Packet] = field(default_factory=dict)


class EntityActivityRuntime(TransformOperatorRuntime):
    def __init__(self, config, dependencies=None):
        self.config = EntityActivityConfig.model_validate(config)
        self.entities = OrderedDict()
        self.epoch = uuid.uuid4().hex
        self.sequence = 0
        self._visits_enabled = (
            self.config.mode == "occurrence" and self.config.visit_continuity_seconds is not None
        )
        self.closed = ClosedSubjectLedger(
            capacity=self.config.maximum_entities * (16 if self._visits_enabled else 4)
        )
        self._batches: dict[str, _Batch] = {}
        self._area = None
        self._latest_observation = -math.inf
        self._inventory: dict[tuple[str, str], Inventory] = {}
        self._owners = {}

    async def prepare(self, context):
        if not self.config.scope:
            raise ValueError("Entity activity requires an association scope")

    async def shutdown(self):
        # A partial batch can still own frame artifacts. Never flush it on cancellation.
        self._batches.clear()
        if self._visits_enabled:
            for state in self.entities.values():
                state.pending_exit = None

    def _event(self, entity, state, lifecycle, reason):
        packet = state["packet"]
        payload = dict(packet.payload)
        subject = {
            **payload["subject"],
            "id": state["id"],
            "type": "event",
            "lifecycle": lifecycle.value,
            "lifecycle_epoch": self.epoch,
            "lifecycle_sequence": state["sequence"],
        }
        payload.update(
            subject=subject,
            event_id=state["id"],
            correlation_id=state["id"],
            entity_activity={
                "entity_id": entity,
                "scope": self.config.scope,
                "mode": self.config.mode,
                "origins": list(state["origins"]),
                "reason": reason,
            },
        )
        if "identity_binding" in payload:
            binding = current_member_binding(packet)
            if binding is None:
                payload["identity_binding"] = None
            else:
                # Multiple members can produce the same activity within a single frame.
                payload["entity_activity"]["member_subject_id"] = binding["subject_id"]
                payload["entity_activity"]["activity_id"] = subject["id"]
        metadata = {
            **packet.metadata,
            "subject_id": state["id"],
            "subject_lifecycle": lifecycle.value,
        }
        return replace(
            packet, stream_id=state["id"], lifecycle=lifecycle, payload=payload, metadata=metadata
        )

    def _project(self, entity: str, state: _Entity, events: list[VisitEvent]) -> list[Packet]:
        outputs = []
        for event in events:
            reason = event.reason
            if event.lifecycle == Lifecycle.OPEN:
                self.sequence += 1
                state.sequence = self.sequence
                state.activity_id = "activity:" + uuid.uuid4().hex
                if event.fields["continuity_uncertain"]:
                    reason = "continuity_uncertain"
            packet = self._event(
                entity,
                {
                    "id": state.activity_id,
                    "sequence": state.sequence,
                    "packet": event.packet,
                    "origins": state.origins,
                },
                event.lifecycle,
                reason,
            )
            payload = packet.payload
            area = payload.pop("area_observation")
            payload.update(area_id=area["area_id"], area_label=area["area"])
            payload["subject"].update(
                event.fields, started_ts=event.started_at
            )
            active = (
                event.lifecycle != Lifecycle.CLOSE
                and event.fields["observation_state"] == "observing"
            )
            payload["entity_activity"].update(
                event.fields,
                started_at=event.started_at,
                observed_subject=event.packet.payload["subject"],
                active_origins=state.active_origins() if active else [],
            )
            outputs.append(
                replace(packet, packet_id=uuid.uuid4().hex, parent_packet_id=packet.packet_id)
            )
            if event.lifecycle == Lifecycle.CLOSE:
                state.origins.clear()
        return outputs

    def _retire(self, entity, reason):
        state = self.entities.pop(entity)
        for key in state.members:
            self._owners.pop(key, None)
            if reason == "capacity":
                # Do not let a stale packet for this member evict the replacement.
                self.closed.add(key)
            else:
                self.closed.forget_active(key)
        return self._project(entity, state, state.visit.close(reason))

    def _release_member(self, entity, key):
        state = self.entities[entity]
        previous = state.members.pop(key)
        self._owners.pop(key, None)
        if state.pending_exit:
            # A local track ending cannot erase a qualified crossing or settle a disagreement.
            return []
        if not state.active_origins():
            events = state.visit.interrupt("observations_closed")
        elif previous.inside:
            events = state.visit.control("origins_changed")
        else:
            events = []
        return self._project(entity, state, events)

    def _expire_visits(self, now):
        # An incomplete batch cannot prove a crossing. Never retain its frames beyond the batch deadline.
        for entity, batch in list(self._batches.items()):
            if now >= batch.deadline:
                del self._batches[entity]
        outputs = []
        for entity, state in list(self.entities.items()):
            if state.pending_exit:
                if now < state.pending_exit.deadline:
                    continue
                outputs.extend(self._commit_exit(entity, state))
            lost_source = False
            for view in state.members.values():
                if (
                    view.inside is not None
                    and now - view.seen > self.config.evidence_timeout_seconds
                ):
                    lost_source |= view.inside
                    view.inside = None
            events = state.visit.expire(now)
            if not events and lost_source and state.active_origins():
                events = state.visit.control("origins_changed")
            outputs.extend(self._project(entity, state, events))
            if (
                not state.visit.opened
                and now - state.last_seen > self.config.evidence_timeout_seconds
            ):
                outputs.extend(self._retire(entity, "inconclusive"))
        return outputs

    def _collect(self, packet, entity, association):
        """Group the associator's output per entity before deciding on either side of a boundary."""
        size = association.get("batch_size", 1)
        if type(size) is not int or not 1 <= size <= 512:
            return []
        if size == 1:
            self._batches.pop(entity, None)
            return [packet]
        identifier = association.get("batch_id")
        index = association.get("batch_index")
        seconds = association.get("batch_seconds")
        if (
            not isinstance(identifier, str)
            or not identifier
            or type(index) is not int
            or not 0 <= index < size
            or type(seconds) not in (int, float)
            or not 0 < seconds <= 1
        ):
            return []
        batch = self._batches.get(entity)
        if batch is None or batch.identifier != identifier:
            # A new batch supersedes missing observations in the previous one. The operator is ordered.
            if entity not in self._batches and len(self._batches) >= self.config.maximum_entities:
                return []
            batch = self._batches[entity] = _Batch(identifier, size, time.monotonic() + seconds)
        if size != batch.size or index in batch.packets:
            return []
        # A single associator flush can never admit more than 512 observations across entities.
        if sum(len(item.packets) for item in self._batches.values()) >= 512:
            return []
        batch.packets[index] = packet
        if len(batch.packets) < size:
            return []
        del self._batches[entity]
        return list(batch.packets.values())

    def _observations(self, entity, batch):
        # A close carries its last real observation, which can precede another camera's latest sample.
        # For coincident observations, let uninterrupted witnesses confirm the object first.
        # A camera losing its view must not insert a transient gap before a simultaneous positive.
        observations = []
        partial = False
        for packet in batch:
            association = packet.payload["association"]
            stamp = (packet.payload.get("media") or {}).get("ts")
            uncertainty = association.get("clock_uncertainty_seconds")
            area = packet.payload.get("area_observation")
            if packet.lifecycle == Lifecycle.CLOSE:
                uncertainty = 0
            if (
                not isinstance(area, dict)
                or not area.get("area")
                or type(stamp) not in (int, float)
                or not math.isfinite(stamp)
                or type(uncertainty) not in (int, float)
                or not 0 <= uncertainty <= 60
            ):
                # A bad clock cannot erase a positive observation from a different view.
                partial = True
                continue
            inside = area.get("inside") if packet.lifecycle != Lifecycle.CLOSE else None
            observations.append(
                (packet, stamp, uncertainty, inside if type(inside) is bool else None)
            )
        observations.sort(
            key=lambda item: (
                item[1],
                item[0].lifecycle == Lifecycle.CLOSE,
                item[3] is None,
                bool(item[0].payload["association"].get("gap")),
                item[0].payload["camera_id"],
            )
        )
        for packet, stamp, uncertainty, inside in observations:
            # An existing visit (even during confirmation) can use the positive
            # witness. Reconcile its opposing exit exactly as for separate batches.
            state = self.entities.get(entity)
            if partial and inside is False:
                inside = None
            elif inside is not None and (state is None or state.visit.started_at is None) and any(
                other.payload["camera_id"] != packet.payload["camera_id"]
                and result is not None
                and result != inside
                and abs(timestamp - stamp) <= margin + uncertainty
                for other, timestamp, margin, result in observations
            ):
                inside = None
            yield packet, stamp, uncertainty, inside

    def _observation(self, entity, packet, timestamp, uncertainty, inside):
        payload = packet.payload
        subject = payload.get("subject") or {}
        evidence = payload.get("capture_evidence") or {}
        capture = (
            evidence.get("capture_instance"),
            evidence.get("generation"),
            evidence.get("sequence"),
        )
        origin = (payload.get("camera_id"), resolve_source_id(packet))
        key = (*origin, subject.get("id"))
        if (
            not all(isinstance(value, str) and value for value in key)
            or not isinstance(capture[0], str)
            or any(type(value) is not int for value in capture[1:])
            or self.closed.observe(key, subject, retain=False)
        ):
            return []
        state = self.entities.get(entity)
        owner = self._owners.get(key)
        previous = self.entities[owner].members[key] if owner is not None else None
        if previous and (capture[:2] != previous.capture[:2] or capture[2] < previous.capture[2]):
            return []
        if packet.lifecycle == Lifecycle.CLOSE:
            if owner != entity:
                return []
            self.closed.close(key, subject)
            return self._release_member(entity, key)
        if self.closed.capacity_reached or (
            previous and (capture[2] == previous.capture[2] or timestamp <= previous.timestamp)
        ):
            return []
        clock = (payload.get("source") or {}).get("clock_domain")
        category = subject.get("category")
        area = payload["area_observation"]
        boundary = (area.get("area_id"), area.get("revision"))
        age = resolve_frame_freshness(packet).age_seconds
        if (
            not all(boundary)
            or not clock
            or not category
            or age is None
            or age > self.config.evidence_timeout_seconds
            or (origin not in self._inventory and len(self._inventory) >= 16)
            or (
                state
                and (
                    clock != state.clock
                    or category != state.category
                    or timestamp < state.visit.last_timestamp
                )
            )
        ):
            return []
        outputs = []
        if boundary != self._area:
            if timestamp < self._latest_observation:
                return []
            for other in list(self.entities):
                outputs.extend(self._retire(other, "area_changed"))
            if self._area is not None:
                self._batches.clear()
            self._area = boundary
            self._inventory.clear()
            state = None
        elif owner is not None and owner != entity:
            if payload["association"].get("reason") not in {
                "human_correction",
                "source_or_geometry_changed",
            }:
                return []
            old = self.entities[owner]
            if old.pending_exit and old.pending_exit.key == key:
                old.pending_exit = None
            outputs.extend(self._release_member(owner, key))
        self._latest_observation = max(timestamp, self._latest_observation)
        seen = time.monotonic() - age
        if state is None:
            if inside is None:
                return outputs
            if len(self.entities) >= self.config.maximum_entities:
                outputs.extend(self._retire(next(iter(self.entities)), "capacity"))
            visit = Visit(
                mode=self.config.visit_mode,
                minimum_duration_seconds=self.config.minimum_duration_seconds,
                evidence_timeout_seconds=self.config.evidence_timeout_seconds,
                update_interval_seconds=0,
                visit_continuity_seconds=min(
                    self.config.continuity_seconds, self.config.visit_continuity_seconds
                ),
            )
            state = self.entities[entity] = _Entity(visit, clock, category, seen)
        if key not in state.members and len(state.members) >= 16:
            return outputs
        pending = state.pending_exit
        if pending:
            # Compare capture clocks, independently of how long delivery took.
            simultaneous = (
                origin != pending.key[:2]
                and pending.view.coincides(timestamp, uncertainty)
            )
            if simultaneous and inside is True:
                pending.view.inside = None
                state.pending_exit = None
            elif timestamp <= pending.view.timestamp or simultaneous or inside is None:
                # Neither a duplicate nor an unavailable projection can extend the deadline.
                return outputs
            else:
                outputs.extend(self._commit_exit(entity, state))
        if self.closed.observe(key, subject):
            return outputs
        self.entities.move_to_end(entity)
        self._owners[key] = entity
        state.last_seen = max(state.last_seen, seen)
        outputs.extend(
            self._decide(
                entity, state, packet, key, _View(capture, timestamp, uncertainty, seen, inside)
            )
        )
        return outputs

    def _commit_exit(self, entity, state):
        pending = state.pending_exit
        state.pending_exit = None
        return self._apply_observation(entity, state, pending.packet, pending.key[:2], pending.view)

    def _decide(self, entity, state, packet, key, observation):
        visit = state.visit
        origin = key[:2]
        association = packet.payload["association"]
        timestamp, uncertainty, inside = (
            observation.timestamp,
            observation.uncertainty,
            observation.inside,
        )
        before = state.active_origins()
        for member, view in state.members.items():
            if timestamp - view.timestamp > self.config.evidence_timeout_seconds:
                view.inside = None
            elif (
                member[:2] != origin
                and inside is not None
                and view.inside is not None
                and view.inside != inside
                and view.coincides(timestamp, uncertainty)
            ):
                inside = None
        observation.inside = inside
        state.members[key] = observation
        seconds = association.get("batch_seconds")
        if (
            inside is False
            and visit.started_at is not None
            and type(seconds) in (int, float)
            and 0 < seconds <= 1
        ):
            # A simultaneous witness may be in the next associator flush. Allow that flush
            # and one delivery interval, without holding an image or delaying a later return.
            delay = min(2 * seconds, self.config.evidence_timeout_seconds)
            state.pending_exit = _PendingExit(
                key, replace(packet, artifacts={}), observation, time.monotonic() + delay
            )
            return []
        if inside is None and state.active_origins():
            # Loss of an individual estimate does not affect another qualified view.
            events = visit.control("origins_changed") if before != state.active_origins() else []
            return self._project(entity, state, events)
        return self._apply_observation(entity, state, packet, origin, observation)

    def _apply_observation(self, entity, state, packet, origin, observation):
        visit = state.visit
        timestamp, inside = observation.timestamp, observation.inside
        association = packet.payload["association"]
        gap = bool(association.get("gap"))
        if gap and any(
            view.inside
            and other[:2] != origin
            and timestamp - view.timestamp <= observation.uncertainty + view.uncertainty
            for other, view in state.members.items()
        ):
            gap = False
        if gap or inside is False:
            state.clear_coverage()
            observation.inside = inside
        inventory = self._inventory.setdefault(origin, Inventory())
        initial = inside is not None and inventory.observe(
            timestamp, self.config.evidence_timeout_seconds, packet
        )
        uncertain = association.get("reason") in {
            "ambiguous_competitors",
            "source_or_geometry_changed",
            "human_correction",
        }
        prior_start = visit.started_at
        events = visit.observe(
            packet,
            inside=inside,
            timestamp=timestamp,
            seen=observation.seen,
            gap=gap,
            initial_inventory=uncertain or initial,
            continuity_uncertain=uncertain,
            uncertainty=observation.uncertainty,
            at_boundary=inside is None and packet.payload["area_observation"].get("at_boundary") is True,
        )
        # Deliver controls against the previous evidence *before* crediting the next camera.
        # One observation can expire an old visit and start another.
        current = None
        if (
            events
            and events[-1].lifecycle != Lifecycle.CLOSE
            and events[-1].fields["observation_state"] == "observing"
        ):
            current = events.pop()
        outputs = self._project(entity, state, events)
        if visit.started_at is None or visit.started_at != prior_start:
            state.origins.clear()
        if inside and visit.started_at is not None and origin not in state.origins:
            state.origins.append(origin)
        if current:
            outputs.extend(self._project(entity, state, [current]))
        return outputs

    async def on_idle(self, context):
        if self._visits_enabled:
            return self._expire_visits(time.monotonic())
        outputs = []
        now = time.monotonic()
        for entity, state in list(self.entities.items()):
            for key, value in list(state["members"].items()):
                if now - value["seen"] >= self.config.evidence_timeout_seconds:
                    self.closed.close(value["closed_key"], value["subject"])
                    state["members"].pop(key)
            if not state["members"]:
                if state["opened"]:
                    outputs.append(self._event(entity, state, Lifecycle.CLOSE, "evidence_gap"))
                    state["opened"] = False
                    state["completed"] = True
                if (
                    self.config.mode != "route"
                    or now - state["last_seen"] > self.config.continuity_seconds
                ):
                    del self.entities[entity]
        return outputs

    async def process_packet(self, packet, context):
        outputs = await self.on_idle(context)
        association = packet.payload.get("association") or {}
        subject = packet.payload.get("subject") or {}
        entity = association.get("entity_id")
        camera = packet.payload.get("camera_id")
        source = resolve_source_id(packet)
        if (
            association.get("scope") != self.config.scope
            or not entity
            or not camera
            or not source
            or not subject.get("id")
        ):
            return outputs
        if self._visits_enabled:
            batch = self._collect(packet, entity, association)
            for observation in self._observations(entity, batch):
                outputs.extend(self._observation(entity, *observation))
            return outputs
        origin = (camera, source)
        stationary = packet.payload.get("stationary_event")
        episode = stationary.get("candidate_since") if isinstance(stationary, dict) else None
        member = (*origin, str(subject["id"]) + (":" + str(episode) if episode is not None else ""))
        # Track lifecycle coordinates cannot identify derived visits or distinct stop episodes.
        occurrence = {"id": member[2]}
        closed_key = member
        for name in ("stationary_event", "area_occurrence", "frame_occurrence", "region_occurrence"):
            descriptor = packet.payload.get(name)
            if isinstance(descriptor, dict) and "lifecycle_epoch" in descriptor:
                occurrence = descriptor
                # One producer sequence spans its cameras; keep closed intervals compact.
                closed_key = (descriptor["lifecycle_epoch"], "occurrence", str(descriptor.get("lifecycle_sequence")))
                break
        state = self.entities.get(entity)
        evidence = packet.payload.get("capture_evidence") or {}
        stamp = (
            evidence.get("capture_instance"),
            evidence.get("generation"),
            evidence.get("sequence"),
        )
        if not isinstance(stamp[0], str) or any(type(value) is not int for value in stamp[1:]):
            return outputs
        previous = state["members"].get(member) if state else None
        if previous and (stamp[:2] != previous["capture"][:2] or stamp[2] < previous["capture"][2]):
            return outputs
        if packet.lifecycle == Lifecycle.CLOSE:
            if state is None or member not in state["members"]:
                return outputs
            state["members"].pop(member)
            self.closed.close(closed_key, occurrence)
            if not state["members"]:
                if state["opened"]:
                    outputs.append(
                        self._event(entity, state, Lifecycle.CLOSE, "observations_closed")
                    )
                    state["opened"] = False
                    state["completed"] = True
                if self.config.mode != "route":
                    del self.entities[entity]
            return outputs
        if self.closed.capacity_reached or self.closed.observe(closed_key, occurrence, retain=False):
            return outputs
        if previous and stamp[2] == previous["capture"][2]:
            return outputs
        freshness = resolve_frame_freshness(packet)
        if (
            freshness.age_seconds is None
            or freshness.age_seconds > self.config.evidence_timeout_seconds
        ):
            return outputs
        if state is None:
            if len(self.entities) >= self.config.maximum_entities:
                old, retired = self.entities.popitem(last=False)
                for value in retired["members"].values():
                    self.closed.close(value["closed_key"], value["subject"])
                if retired["opened"]:
                    outputs.append(self._event(old, retired, Lifecycle.CLOSE, "capacity"))
            self.sequence += 1
            state = {
                "id": "activity:" + uuid.uuid4().hex,
                "members": {},
                "origins": [],
                "opened": False,
                "packet": packet,
                "last_seen": time.monotonic(),
                "sequence": self.sequence,
                "completed": False,
            }
            self.entities[entity] = state
        if member not in state["members"] and len(state["members"]) >= 64:
            return outputs
        if self.closed.observe(closed_key, occurrence):
            return outputs
        self.entities.move_to_end(entity)
        state["last_seen"] = time.monotonic()
        state["members"][member] = {
            "seen": state["last_seen"] - freshness.age_seconds,
            "capture": stamp,
            "subject": occurrence,
            "closed_key": closed_key,
        }
        state["packet"] = packet
        if origin not in state["origins"]:
            state["origins"].append(origin)
            state["origins"] = state["origins"][-16:]
        if self.config.mode == "route" and len({item[0] for item in state["origins"]}) < 2:
            return outputs
        if state["completed"]:
            self.sequence += 1
            state.update(id="activity:" + uuid.uuid4().hex, sequence=self.sequence, completed=False)
        lifecycle = Lifecycle.UPDATE if state["opened"] else Lifecycle.OPEN
        state["opened"] = True
        return outputs + [self._event(entity, state, lifecycle, "observed")]


def register_entity_activity_operator(registry):
    registry.register_operator(
        operator_id="vision.entity_activity",
        config_model=EntityActivityConfig,
        description="One activity for confirmed M3 entity membership across observation sources.",
        inputs=[{"name": "in", "required": True}],
        outputs=[{"name": "out"}],
        requires_payload_keys=["subject", "association"],
        produces_payload_keys=["subject", "entity_activity"],
        capabilities=["vision", "tracking"],
        state_kind="stateful_per_stream",
        ordering="strict",
        share_strategy="never",
        owner="com.toposync.vision",
        runtime_factory=EntityActivityRuntime,
    )
