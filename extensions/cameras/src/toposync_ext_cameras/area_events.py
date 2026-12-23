from __future__ import annotations

import hashlib
import math
import time
import uuid
from collections import OrderedDict, deque
from dataclasses import dataclass, field, replace
from typing import Literal

from pydantic import BaseModel, ConfigDict, Field, field_validator, model_validator

from toposync.runtime.config_store import ConfigStore
from toposync.runtime.pipelines.execution import TransformOperatorRuntime
from toposync.runtime.pipelines.operator_registry import OperatorDiagnostic
from toposync.runtime.pipelines.packet_contract import resolve_frame_freshness, resolve_media_ts
from toposync.runtime.pipelines.runtime import Lifecycle, Packet
from toposync.runtime.pipelines.subject_lifecycle import ClosedSubjectLedger
from toposync.runtime.pipelines.templates import build_pipeline_graph_v2
from toposync.runtime.pipelines.inspection import inspect_packet_visuals
from .pipelines.inspection import zone_visual
from .processing.mapped_detection import mapped_detection
from .observation_categories import DEFAULT_AREA_CATEGORIES, ObservationCategories
from .visit_lifecycle import Inventory, Visit, VisitEvent, continuity_window
from .visit_recovery import observed_box, previous_segment, uncertain_return

from .pipelines.postprocess import AreaRestrictionPolygon, _point_in_polygon, resolve_composition_area


class OccurrenceConfig(BaseModel):
    model_config = ConfigDict(extra="forbid")
    mode: Literal["presence", "entry"] = "presence"
    minimum_duration_seconds: float = Field(default=1.0, ge=0, le=3600)
    update_interval_seconds: float = Field(default=0.0, ge=0, le=3600)
    evidence_timeout_seconds: float = Field(default=5.0, gt=0, le=3600)
    maximum_subjects: int = Field(default=128, ge=1, le=4096)
    visit_window_seconds: float = Field(default=300.0, gt=0, le=86400)
    visit_continuity_seconds: float | None = Field(default=None, gt=0, le=3600)

    @model_validator(mode="after")
    def validate_window(self):
        if self.visit_continuity_seconds is not None and self.visit_continuity_seconds < self.evidence_timeout_seconds:
            raise ValueError("Visit continuity must cover the evidence timeout")
        return self


class AreaOccurrenceConfig(OccurrenceConfig):
    area: AreaRestrictionPolygon | None = None
    composition_id: str = ""
    categories: ObservationCategories = Field(default_factory=lambda: list(DEFAULT_AREA_CATEGORIES))
    classify_only: bool = False

    @field_validator("area")
    @classmethod
    def validate_area(cls, value):
        if value is not None and not all(math.isfinite(axis) for point in value.points for axis in (point.x, point.z)):
            raise ValueError("Area coordinates must be finite")
        return value

    @model_validator(mode="after")
    def validate_reference(self):
        self.composition_id = self.composition_id.strip()
        if self.classify_only and (not self.composition_id or self.visit_continuity_seconds is not None):
            raise ValueError("An associated area classifies mapped observations before the visit timer")
        if self.composition_id and (self.area is None or self.area.id is None):
            raise ValueError("A mapped area reference requires an area identifier")
        return self


def _area_reference_diagnostics(config, context):
    parsed = AreaOccurrenceConfig.model_validate(config)
    if not parsed.composition_id:
        return []
    compositions = context.get("compositions")
    if compositions is None and not context.get("check_runtime_prerequisites"):
        return []
    if isinstance(compositions, list) and resolve_composition_area(
        compositions, composition_id=parsed.composition_id, area_id=parsed.area.id,
    ) is not None:
        return []
    return [OperatorDiagnostic(
        severity="error", code="camera_area_unavailable",
        message="The selected map area is missing or no longer has a valid boundary.",
        suggestion="Restore the area in the map, or create a recipe for another area before enabling it.",
    )]


@dataclass(slots=True)
class _AreaState(Visit):
    last_input_at: float = float("-inf")
    visit_id: str | None = None
    detached: bool = False
    boxes: deque[tuple] = field(default_factory=lambda: deque(maxlen=5))
    pending_link: tuple | None = None
    occurrence_sequence: int = 0
    visits: deque[float] = field(default_factory=lambda: deque(maxlen=256))
    visits_overflow_until: float = float("-inf")
    capture: tuple[str, int, int] | None = None
    published_at: float = float("-inf")


class AreaOccurrenceRuntime(TransformOperatorRuntime):
    def __init__(self, config, dependencies=None):
        self.config = AreaOccurrenceConfig.model_validate(config)
        self.dependencies = dependencies
        self.area = self.config.area
        self._area_config_snapshot = None
        self.states: OrderedDict[tuple, _AreaState] = OrderedDict()
        self.closed_subjects = ClosedSubjectLedger()
        self.inventory = Inventory()
        self.occurrence_epoch = uuid.uuid4().hex
        self.occurrence_sequence = 0
        self._set_boundary()

    def _set_boundary(self):
        self.polygon = [(point.x, point.z) for point in self.area.points] if self.area else []
        self.area_revision = (hashlib.sha256(repr((self.area.id, self.polygon)).encode()).hexdigest()
                              if self.area else "unavailable")

    async def _refresh_area(self, context):
        if not self.config.composition_id:
            return []
        store = getattr(self.dependencies, "config_store", None)
        try:
            configuration = await store.get_config() if isinstance(store, ConfigStore) else None
        except Exception:
            configuration = None
        if configuration is not None and configuration is self._area_config_snapshot:
            return []
        self._area_config_snapshot = configuration
        area = resolve_composition_area(
            configuration.compositions, composition_id=self.config.composition_id, area_id=self.config.area.id,
        ) if configuration is not None else None
        metrics = getattr(context, "metrics", None)
        if metrics is not None:
            metrics.unavailable_reason = (
                None if area else "core.ui.pipelines.alerts.camera_area_unavailable.message"
            )
        if area == self.area:
            return []
        outputs = []
        for key, state in self.states.items():
            outputs.extend(self._close(key, state, "area_changed" if area else "area_unavailable"))
            state.inside = None
            # Keep capture/timestamp fences: an older packet cannot reopen a visit.
        self.area = area
        self._set_boundary()
        self.inventory = Inventory()
        return outputs

    def _expire_observations(self):
        outputs = []
        now = time.monotonic()
        for key, state in list(self.states.items()):
            if now - state.last_seen <= self.config.evidence_timeout_seconds:
                continue
            outputs.extend(self._visit_events(key, state, state.expire(now)))
            if not state.opened:
                self.states.pop(key, None)
                self.closed_subjects.forget_active(key)
        return outputs

    async def on_idle(self, context):
        return await self._refresh_area(context) + self._expire_observations()

    async def process_packet(self, packet: Packet, context) -> list[Packet]:
        outputs = await self._refresh_area(context)
        if getattr(self.config, "classify_only", False):
            return [self._classified_packet(packet)]
        outputs.extend(await self._process_subject_packet(packet, context))
        return outputs + self._expire_observations()

    def _measured_side(self, x: float, z: float, radius: float) -> bool | Literal["boundary"]:
        """A position only proves a side if its entire support clears every edge."""
        for (ax, az), (bx, bz) in zip(self.polygon, self.polygon[1:] + self.polygon[:1]):
            dx, dz = bx - ax, bz - az
            length_squared = dx * dx + dz * dz
            projection = ((x - ax) * dx + (z - az) * dz) / length_squared if length_squared else 0
            fraction = min(1, max(0, projection))
            distance = math.hypot(x - (ax + dx * fraction), z - (az + dz * fraction))
            if distance <= radius or math.isclose(distance, radius, abs_tol=1e-12):
                return "boundary"
        return _point_in_polygon(x=x, z=z, polygon=self.polygon)

    def _classified_packet(self, packet):
        # A mapped camera is one witness. Only the entity operator owns the visit.
        association = packet.payload.get("association") or {}
        point = association.get("position")
        error = association.get("position_error_metres")
        subject = packet.payload.get("subject") or {}
        side = None
        if (self.area and subject.get("category") in self.config.categories
                and (packet.payload.get("mapping") or {}).get("composition_id") == self.config.composition_id
                and isinstance(point, (tuple, list)) and len(point) == 2
                and all(type(v) in (int, float) and math.isfinite(v) for v in (*point, error)) and error >= 0):
            side = self._measured_side(*point, error)
        observation = {"inside": None if side == "boundary" else side,
                       "area_id": self.config.area.id, "revision": self.area_revision,
                       "area": self.area.name if self.area else self.config.area.name}
        if side == "boundary":
            observation["at_boundary"] = True
        return replace(packet, payload={**packet.payload, "area_observation": observation})

    async def _process_subject_packet(self, packet: Packet, context) -> list[Packet]:
        subject = packet.payload.get("subject") or {}
        if not isinstance(subject, dict) or not subject.get("id"):
            return []
        source = packet.payload.get("source_stream_id") or packet.stream_id
        if not isinstance(source, str) or not source:
            return []
        key = (source, str(packet.payload.get("camera_id") or ""), str(subject["id"]))
        if self.closed_subjects.capacity_reached or self.closed_subjects.observe(key, subject, retain=False):
            return []
        outputs = []
        state = self.states.get(key)
        if packet.lifecycle == Lifecycle.CLOSE:
            evidence = packet.payload.get("capture_evidence")
            if state is not None and isinstance(evidence, dict) and state.capture is not None:
                if (evidence.get("capture_instance"), evidence.get("generation")) != state.capture[:2]:
                    return []
            self.closed_subjects.close(key, subject)
            reason = packet.metadata.get("vision_track_end_reason")
            if (state and state.visit_continuity_seconds and state.opened and not packet.metadata.get("category_gate_end_reason")
                    and reason in {"idle_timeout", "source_reset", "capture_changed", "pause_timeout", "source_closed"}):
                state.detached = True
                return self._visit_events(key, state, state.interrupt(reason))
            self.states.pop(key, None)
            return self._close(key, state, "subject_closed") if state is not None else []
        if self.area is None:
            return []
        freshness = resolve_frame_freshness(packet)
        if freshness.age_seconds is not None and state is not None:
            evidence = packet.payload["capture_evidence"]
            capture = (evidence["capture_instance"], evidence["generation"], evidence["sequence"])
            if evidence["published_at"] < state.published_at:
                return []
            if state.capture is not None and capture[0] == state.capture[0]:
                if capture[1] < state.capture[1] or (capture[1] == state.capture[1] and capture[2] <= state.capture[2]):
                    return []
        if freshness.age_seconds is None or freshness.age_seconds > self.config.evidence_timeout_seconds:
            if state is None:
                return []
            return self._visit_events(key, state, state.interrupt("unconfirmed"))
        if self.closed_subjects.observe(key, subject):
            return []
        if key not in self.states and len(self.states) >= self.config.maximum_subjects:
            evicted_key, evicted = self.states.popitem(last=False)
            self.closed_subjects.forget_active(evicted_key)
            outputs.extend(self._close(evicted_key, evicted, "subject_capacity"))
        evidence = packet.payload["capture_evidence"]
        capture = (evidence["capture_instance"], evidence["generation"], evidence["sequence"])
        timestamp = resolve_media_ts(packet)
        seen = time.monotonic() - freshness.age_seconds
        reset = state and state.capture and capture[:2] != state.capture[:2]
        if reset:
            # A recycled technical key cannot by itself bridge decoder sessions.
            outputs.extend(self._close(key, state, "source_reset"))
            state = None
        if state is None:
            state = self.states[key] = _AreaState(
                mode=self.config.mode, minimum_duration_seconds=self.config.minimum_duration_seconds,
                evidence_timeout_seconds=self.config.evidence_timeout_seconds,
                visit_continuity_seconds=self.config.visit_continuity_seconds,
                update_interval_seconds=self.config.update_interval_seconds,
            )
        self.states.move_to_end(key)
        if timestamp <= state.last_input_at:
            return outputs
        side = self._classify(packet, subject)
        at_boundary = side == "boundary"
        inside = None if at_boundary else side
        await inspect_packet_visuals(context, packet, lambda: [zone_visual(
            packet, name=self.area.name, identifier=self.area.id,
            state="zone_unavailable" if inside is None else "zone_inside" if inside else "zone_outside")])
        if state.visit_continuity_seconds and inside and state.started_at is None and state.inside is None:
            candidate = previous_segment(self.states, key, packet, timestamp, seen)
            if candidate and (candidate != state.pending_link or timestamp - state.last_input_at > state.evidence_timeout_seconds):
                # Require two consecutive independent positives before changing ownership.
                state.pending_link = candidate
                state.last_input_at, state.last_seen = timestamp, seen
                state.capture, state.published_at = capture, evidence["published_at"]
                return outputs
            if candidate:
                state = self.states[key] = self.states.pop(candidate)
                state.detached = False
        state.pending_link = None
        state.last_input_at = timestamp
        state.capture, state.published_at = capture, evidence["published_at"]
        initial = uncertain = False
        if state.visit_continuity_seconds:
            initial = inside is not None and self.inventory.observe(timestamp, state.evidence_timeout_seconds, packet)
            uncertain = state.started_at is None and inside is True and (
                bool(reset) or uncertain_return(self.states, key, packet)
            )
        elif timestamp - state.last_timestamp > state.evidence_timeout_seconds and not state.opened:
            state.visits.clear()
            state.visits_overflow_until = float("-inf")
        events = state.observe(packet, inside=inside, at_boundary=at_boundary, timestamp=timestamp, seen=seen,
                               initial_inventory=initial, continuity_uncertain=uncertain)
        outputs.extend(self._visit_events(key, state, events))
        if state.visit_continuity_seconds:
            box = observed_box(packet)
            if box and inside:
                state.boxes.append(box)
            elif inside is False:
                state.boxes.clear()
        return outputs

    def _visit_events(self, key, state, events: list[VisitEvent]):
        outputs = []
        for event in events:
            if event.lifecycle == Lifecycle.OPEN:
                self.occurrence_sequence += 1
                state.occurrence_sequence = self.occurrence_sequence
                if state.observed_entry:
                    if len(state.visits) == state.visits.maxlen:
                        state.visits_overflow_until = state.visits[0] + self.config.visit_window_seconds
                    state.visits.append(event.started_at)
            outputs.append(self._event(key, state, event))
            if event.lifecycle == Lifecycle.CLOSE:
                state.visit_id = None
                state.boxes.clear()
                if event.reason != "left_area":
                    state.visits.clear()
                    state.visits_overflow_until = float("-inf")
        return outputs

    def _classify(self, packet, subject) -> bool | Literal["boundary"] | None:
        world = packet.payload.get("world")
        try:
            mapping = packet.payload.get("mapping")
            if self.config.composition_id and (
                not isinstance(mapping, dict) or mapping.get("composition_id") != self.config.composition_id
            ):
                raise ValueError("Position does not belong to the selected composition")
            if type(world["x"]) not in (int, float) or type(world["z"]) not in (int, float):
                raise ValueError("World coordinates must be finite numbers")
            x, z = float(world["x"]), float(world["z"])
        except (TypeError, ValueError, KeyError):
            x = z = float("nan")
        if not math.isfinite(x) or not math.isfinite(z) or subject.get("category") not in self.config.categories:
            return None
        if self.config.composition_id and self.config.visit_continuity_seconds:
            # Producers of explicit world points need no detector. A tracked measurement,
            # however, must carry its own valid projection and uncertainty.
            if "vision" in packet.payload or "track_observation_index" in packet.payload:
                measurement = mapped_detection(packet, self.config.composition_id)
                if measurement is None or (x, z) != (measurement.x, measurement.z):
                    return None
                return self._measured_side(x, z, measurement.radius)
            if (mapping.get("status", "mapped") != "mapped" or mapping.get("move_status") == "moving"
                    or packet.metadata.get("ptz_geometry_safe") is False):
                return None
        return _point_in_polygon(x=x, z=z, polygon=self.polygon)

    def _event(self, key, state, event: VisitEvent):
        packet, started_at = event.packet, event.started_at
        lifecycle, status = event.lifecycle, event.reason
        timestamp = resolve_media_ts(packet)
        while state.visits and state.visits[0] <= timestamp - self.config.visit_window_seconds:
            state.visits.popleft()
        identity = state.visit_id or hashlib.sha256(f"{key}:{state.capture[:2]}:{self.area.name}:{started_at}".encode()).hexdigest()[:32]
        state.visit_id = identity
        payload = dict(packet.payload)
        payload["area_label"] = self.area.name
        # A name alone cannot establish a mapped identity, nor inherit another area's identifier.
        payload.pop("area_id", None)
        if self.area.id is not None:
            payload["area_id"] = self.area.id
        subject = dict(packet.payload["subject"])
        subject.update({"type": "event", "id": identity, "lifecycle": lifecycle.value, "started_ts": started_at})
        fields = event.fields if state.visit_continuity_seconds else {}
        subject.update(fields)
        duration = fields.get("duration_seconds", timestamp - started_at)
        category = {"person": "Pessoa", "dog": "Cão", "cat": "Gato"}.get(subject.get("category"), str(subject.get("category") or "Objeto"))
        action = "entrada observada" if self.config.mode == "entry" else "presença observada"
        description = f"{category}: {action} na área {self.area.name}."
        description += (f" Evidência por {duration:.1f} segundos." if duration is not None
                        else " Observação com interrupção.")
        if len(state.visits) > 1:
            qualifier = "Pelo menos " if timestamp < state.visits_overflow_until else ""
            description = (f"{qualifier}{len(state.visits)} entradas observadas em "
                           f"{self.config.visit_window_seconds:g} s de acompanhamento contínuo. " + description)
        if lifecycle == Lifecycle.CLOSE:
            description += (
                " Saída da área observada." if status == "left_area"
                else " Observação encerrada; presença atual não confirmada."
            )
        payload.update({
            "subject": subject, "correlation_id": identity,
            "area_occurrence": {"occurrence_id": identity, "area": self.area.name, "mode": self.config.mode,
                "lifecycle_epoch": self.occurrence_epoch,
                "lifecycle_sequence": state.occurrence_sequence,
                "status": status, "observed_subject": packet.payload["subject"],
                "visits": {"count": len(state.visits), "window_seconds": self.config.visit_window_seconds,
                           "count_is_lower_bound": timestamp < state.visits_overflow_until,
                           "scope": "continuous_tracking", "requires_observed_entry": True},
                "started_at": started_at, "last_evidence_at": timestamp, **fields,
                "duration_seconds": duration, "description": description},
        })
        token = f"{packet.packet_id}:{identity}:{lifecycle.value}"
        if fields:
            token += f":{fields['visit_update_sequence']}"
        return replace(packet, stream_id=f"area:{identity}", lifecycle=lifecycle, payload=payload,
            parent_packet_id=packet.packet_id, packet_id=hashlib.sha256(token.encode()).hexdigest())

    def _close(self, key, state, reason):
        state.boxes.clear()
        state.pending_link = None
        outputs = self._visit_events(key, state, state.close(reason))
        state.visits.clear()
        state.visits_overflow_until = float("-inf")
        return outputs


def register_area_occurrence_operator(registry):
    registry.register_operator(
        operator_id="camera.area_occurrence",
        description="Observed presence or outside-to-inside crossing of a mapped area, with per-subject lifecycle.",
        config_model=AreaOccurrenceConfig,
        inputs=[{"name": "in", "required": True}], outputs=[{"name": "out"}],
        capabilities=["camera", "tracking", "rate_limited_emission"], execution_mode="in_event_loop", max_concurrency=1,
        requires_payload_keys=["subject"], produces_payload_keys=["subject", "area_occurrence", "correlation_id"],
        state_kind="stateful_per_stream", ordering="strict", share_strategy="never", owner="com.toposync.cameras",
        diagnostics_factory=_area_reference_diagnostics,
        runtime_factory=lambda config, dependencies: AreaOccurrenceRuntime(config, dependencies),
    )


def build_area_occurrence_graph(*, preset, camera_id, source_id, detection_model_id,
                                composition_id, area_restriction_config, graph_uid,
                                notification_title="", notification_description="", notification_priority=None, categories=None):
    from .pipeline_templates import _linear_edges

    configuration = area_restriction_config or {}
    names = configuration.get("include_area_names") or []
    area = next((item for item in configuration.get("areas", []) if item["name"] in names), None)
    if area is None:
        raise ValueError("Choose a mapped area for this recipe")
    grouped = preset == "area_group_entry"
    mode = "entry" if preset in {"area_entry", "area_group_entry"} else "presence"
    categories = ["person"] if grouped else list(dict.fromkeys(categories or DEFAULT_AREA_CATEGORIES))
    nodes = [
        {"id": "source", "operator": "camera.source", "config": {"camera_id": camera_id, "source_id": source_id}},
        {"id": "fps", "operator": "core.fps_reducer", "config": {"target_fps": 4}},
        {"id": "detect", "operator": "vision.detect", "config": {
            "model_id": detection_model_id, "categories": categories, "emit_mode": "annotate"}},
        {"id": "map", "operator": "camera.camera_mapping", "config": {"camera_id": camera_id, "composition_id": composition_id}},
        {"id": "track", "operator": "vision.track", "config": {"tracker_id": "byte_world", "use_world_anchor": "auto"}},
        {"id": "area", "operator": "camera.area_occurrence", "config": {
            "area": area, "composition_id": composition_id, "mode": mode, "categories": categories,
            "minimum_duration_seconds": 0 if grouped else 1,
            **({"visit_continuity_seconds": continuity_window()} if preset in {"area_presence", "area_entry"} else {}),
            "update_interval_seconds": 1 if preset in {"area_presence", "area_entry"} else 0}},
        {"id": "store", "operator": "core.store_images", "config": {"format": "webp"}},
        {"id": "notify", "operator": "core.notify", "config": {
            "notification_type": "pipelines.tracking", "title": notification_title or "{{camera_name}}: {{payload.area_occurrence.area}}",
            "description": notification_description or "{{payload.area_occurrence.description}}",
            "include_payload_paths": ["area_occurrence", "area_id"],
            "priority": notification_priority or "high", "dedupe_key_template": "{{subject.id}}", "dedupe_by_occurrence": True}},
    ]
    if grouped:
        nodes.insert(6, {"id": "group", "operator": "vision.group_events", "config": {
            "mode": "session", "categories": ["person"], "minimum_members": 2,
            "join_window_seconds": 5, "idle_timeout_seconds": 5,
            "member_identity_path": "area_occurrence.observed_subject.id",
            "include_stationary_members": True, "update_interval_seconds": 1,
        }})
        nodes[-1]["config"]["description"] = notification_description or (
            "{{payload.category_summary.member_count}} pessoas entraram em até cinco segundos."
        )
        nodes[-1]["config"]["include_payload_paths"] = ["group_observation", "area_occurrence", "area_id"]
    return build_pipeline_graph_v2(graph_uid=graph_uid, nodes=nodes, edges=_linear_edges([node["id"] for node in nodes]))
