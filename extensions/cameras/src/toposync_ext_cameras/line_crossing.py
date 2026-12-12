"""Observed passages through finite mapped segments, with separate restricted and all-passage ports."""

from __future__ import annotations

from collections import OrderedDict
from dataclasses import dataclass, field, replace
import hashlib
import json
import math
import time
from typing import Annotated

from pydantic import BaseModel, ConfigDict, Field, ValidationError, field_validator, model_validator

from toposync.runtime.config_store import Composition
from toposync.runtime.pipelines.execution import TransformOperatorRuntime
from toposync.runtime.pipelines.operator_registry import OperatorDiagnostic
from toposync.runtime.pipelines.packet_contract import resolve_frame_freshness, resolve_source_id
from toposync.runtime.pipelines.runtime import Lifecycle, Packet
from toposync.runtime.pipelines.subject_lifecycle import ClosedSubjectLedger, capture_accepts_close

from toposync.runtime.services import composition_evidence_current

from .line_barriers import Barrier, BarrierPoint, resolve_barriers
from .processing.composition_revision import composition_revision


MAX_BARRIERS = 512


class LineCrossingConfig(BaseModel):
    model_config = ConfigDict(extra="forbid", str_strip_whitespace=True, allow_inf_nan=False)
    composition_id: str = Field(default="", max_length=256)
    element_ids: list[Annotated[str, Field(min_length=1, max_length=256)]] = Field(
        default_factory=list, max_length=MAX_BARRIERS
    )
    categories: list[Annotated[str, Field(min_length=1, max_length=128)]] = Field(
        default_factory=lambda: ["person"], min_length=1, max_length=128
    )
    prepared_barriers: list[Barrier] | None = Field(default=None, max_length=MAX_BARRIERS)
    prepared_map_revision: str | None = Field(default=None, pattern=r"^[0-9a-f]{64}$")
    max_gap_seconds: float = Field(default=1, gt=0, le=5)
    max_subjects: int = Field(default=128, ge=1, le=1024)

    @field_validator("element_ids", "categories")
    @classmethod
    def distinct_values(cls, values):
        return list(dict.fromkeys(values))

    @model_validator(mode="after")
    def check_prepared(self):
        barriers = self.prepared_barriers or []
        if any(
            b.composition_id != self.composition_id
            or (self.element_ids and b.id not in self.element_ids)
            for b in barriers
        ) or len({b.id for b in barriers}) != len(barriers):
            raise ValueError("Prepared barriers must belong to this selection")
        return self


def _record(value):
    return value if isinstance(value, dict) else {}


def _finite(value):
    return type(value) in (int, float) and math.isfinite(value)


@dataclass(frozen=True, slots=True)
class Sample:
    x: float
    z: float
    ts: float
    radius: float
    sequence: int
    observation: int
    civil_clock: bool


@dataclass(frozen=True, slots=True)
class Hit:
    index: int
    distance: float
    uncertainty: float
    fraction: float
    before: Sample
    after: Sample
    location: dict
    joined: bool


@dataclass(slots=True)
class Pending:
    side: int
    hit: Hit | None = None


@dataclass(slots=True)
class Trail:
    last: Sample | None = None
    reference: tuple = ()
    pending: dict = field(default_factory=dict)
    capture: tuple = ()
    published_at: float = float("-inf")
    seen: float = field(default_factory=time.monotonic)

    def reset(self):
        self.last = None
        self.pending.clear()


def _signed(vertex, end, length, point):
    return (
        (end.x - vertex.x) * (point.z - vertex.z) - (end.z - vertex.z) * (point.x - vertex.x)
    ) / length


def _side(distance, radius):
    return 1 if distance > radius else -1 if distance < -radius else 0


@dataclass(frozen=True, slots=True)
class JoinedEnd:
    neighbor_id: str
    next_point: BarrierPoint
    length: float
    opening_clearance: float


def _joined_ends(barriers):
    # Only the selected geometry can provide evidence that a free end is closed.
    # At a branch involving more than two arms there is no unique continuation.
    ends = {}
    interior_vertices = set()
    for barrier in barriers:
        interior_vertices.update(barrier.vertices[1:-1])
        for index in (0, len(barrier.lengths)):
            ends.setdefault(barrier.vertices[index], []).append((barrier, index))
    joins = {}
    for point, arms in ends.items():
        if len(arms) != 2 or point in interior_vertices:
            continue
        first, second = arms
        if first[0].id == second[0].id:
            continue
        for (barrier, vertex), (neighbor, neighbor_vertex) in ((first, second), (second, first)):
            next_index = 1 if neighbor_vertex == 0 else neighbor_vertex - 1
            length = neighbor.lengths[0 if neighbor_vertex == 0 else -1]
            # Signed distance from the join to the nearest possible opening, including
            # its own drawing margin. A negative value reaches onto this barrier.
            clearance = math.inf
            for opening in neighbor.openings:
                distance = opening.start_m if neighbor_vertex == 0 else length - opening.end_m
                margin = opening.drawing_tolerance_m
                clearance = min(
                    clearance,
                    distance - (neighbor.drawing_tolerance_m if margin is None else margin),
                )
            joins[barrier.id, vertex] = JoinedEnd(
                neighbor.id, neighbor.vertices[next_index], length, clearance
            )
    return joins


def _hit(barrier, index, before, after, old_distance, new_distance, joins):
    difference = old_distance - new_distance
    if abs(difference) <= 1e-10:
        return None
    fraction = old_distance / difference
    if not 0 <= fraction <= 1:
        return None
    start, end = barrier.vertices[index : index + 2]
    length = barrier.lengths[index]
    dx, dz = after.x - before.x, after.z - before.z
    x, z = before.x + dx * fraction, before.z + dz * fraction
    along = ((x - start.x) * (end.x - start.x) + (z - start.z) * (end.z - start.z)) / length
    if not -1e-8 <= along <= length + 1e-8:
        return None
    along = min(length, max(0.0, along))
    # An oblique path amplifies the uncertainty along the wall.
    travel = math.hypot(dx, dz)
    support = max(before.radius, after.radius)
    projection_error = support * travel / abs(difference)
    uncertainty = barrier.drawing_tolerance_m + projection_error
    last_vertex = len(barrier.lengths)
    closed = barrier.vertices[0] == barrier.vertices[-1]
    joined_vertex = None
    opening_possible = False

    for vertex, distance in ((index, along), (index + 1, length - along)):
        neighbor = joins.get((barrier.id, vertex))
        margin = uncertainty
        if neighbor is not None:
            margin = max(margin, projection_error - neighbor.opening_clearance)
        if distance > margin:
            continue
        # The two outgoing branches must straddle the observed trajectory. For an
        # exact vertex, one stable owner emits the passage regardless of draw order.
        if neighbor is None:
            if not closed and vertex in (0, last_vertex):
                return None
            v = vertex % last_vertex
            previous = barrier.vertices[(v - 1) % last_vertex]
            following = barrier.vertices[v + 1]
            if along <= 1e-8 and vertex == index:
                return None
        else:
            if joined_vertex is not None:
                return None  # Uncertainty spans the entire segment and two distinct joins.
            joined_vertex = vertex
            if distance <= 1e-8 and barrier.id > neighbor.neighbor_id:
                return None
            previous = end if vertex == index else start
            following = neighbor.next_point
        left = (dx * (previous.z - before.z) - dz * (previous.x - before.x)) / travel
        right = (dx * (following.z - before.z) - dz * (following.x - before.x)) / travel
        if left * right >= 0:
            return None
        if neighbor is not None:
            if min(abs(left), abs(right)) <= support:
                return None  # The uncertain path can pass the far tip of one arm.
            joint = barrier.vertices[vertex]
            at_joint = (dx * (joint.z - before.z) - dz * (joint.x - before.x)) / travel
            slope = (right - at_joint) / neighbor.length
            # Propagate a jamb's drawing margin along the connected boundary. At a
            # corner the trajectory's support band can also reach down the other arm.
            reach = projection_error - distance
            if abs(slope) > 1e-10:
                reach = max(reach, (math.copysign(support, slope) - at_joint) / slope)
            opening_possible = reach >= neighbor.opening_clearance

    location = barrier.classify(index, along, uncertainty, joined_vertex=joined_vertex)
    if location is None:
        return None
    if joined_vertex is not None and (opening_possible or location["policy"] != "restricted"):
        # Openings belong to their own wall. Do not name a neighbor's opening
        # or claim a violation when either side of the join could allow passage.
        location.update(policy="ambiguous", opening_id=None, opening_name=None, location_bin=None)
    return Hit(
        index, along, uncertainty, fraction, before, after, location, joined_vertex is not None
    )


def _crossings(trail, barrier, current, joins):
    before = trail.last
    pending = trail.pending.pop(barrier.id, {})
    margin = max(before.radius, current.radius) + barrier.drawing_tolerance_m
    xmin, zmin, xmax, zmax = barrier.bounds
    if (
        max(before.x, current.x) < xmin - margin
        or min(before.x, current.x) > xmax + margin
        or max(before.z, current.z) < zmin - margin
        or min(before.z, current.z) > zmax + margin
    ):
        return
    for index, length in enumerate(barrier.lengths):
        previous = pending.pop(index, None)
        start, end = barrier.vertices[index : index + 2]
        old = _signed(start, end, length, before)
        new = _signed(start, end, length, current)
        old_side = _side(old, before.radius + barrier.drawing_tolerance_m)
        new_side = _side(new, current.radius + barrier.drawing_tolerance_m)
        if previous is None:
            if not old_side or old_side == new_side:
                continue
            previous = Pending(old_side)
        if abs(old) < 1e-10 and abs(new) < 1e-10:
            continue  # Ambiguous interval spent walking along the boundary.
        if old * new <= 0:
            observed_hit = _hit(barrier, index, before, current, old, new, joins)
            if observed_hit is not None:
                previous.hit = observed_hit
            elif old != 0 and new != 0:
                previous.hit = None
        if not new_side:
            pending[index] = previous
        elif new_side != previous.side and previous.hit is not None:
            yield previous.hit, new_side
    if pending:
        trail.pending[barrier.id] = pending


def _sample(packet, config):
    payload = packet.payload
    subject = _record(payload.get("subject"))
    mapping = _record(payload.get("mapping"))
    media = _record(payload.get("media"))
    tracks = _record(payload.get("vision")).get("tracks")
    if not isinstance(tracks, list) or len(tracks) != 1:
        return None
    track = _record(tracks[0])
    metadata = _record(track.get("metadata"))
    projection = _record(metadata.get("world_projection"))
    world = _record(track.get("world_anchor"))
    radius = projection.get("support_radius_m")
    revision = mapping.get("panorama_revision") or mapping.get("map_revision")
    if (
        subject.get("category") not in config.categories
        or track.get("label") != subject.get("category")
        or not payload.get("tracklet_id")
        or track.get("tracklet_id") != payload.get("tracklet_id")
        or metadata.get("observation_state") != "detection_associated"
        or type(payload.get("track_observation_index")) is not int
        or mapping.get("status") != "mapped"
        or mapping.get("composition_id") != config.composition_id
        or not revision
        or not mapping.get("calibrated_view_id")
        or mapping.get("move_status") == "moving"
        or projection.get("status") != "estimated"
        or projection.get("extrapolated") is not False
        or not _finite(radius)
        or radius < 0
        or not all(_finite(world.get(axis)) for axis in ("x", "z"))
        or not _finite(media.get("ts"))
        or not resolve_source_id(packet)
    ):
        return None
    if packet.metadata.get("ptz_view_requires_qualification") or "pan_tilt_zoom_state" in payload:
        pose = _record(payload.get("pan_tilt_zoom_state"))
        evidence = mapping.get("pose_evidence")
        if evidence not in {"numeric_pose", "visual_signature", "visual_frame_rotation"}:
            return None
        if (
            pose.get("move_status") == "moving"
            or packet.metadata.get("ptz_geometry_safe") is False
            or (evidence == "numeric_pose" and pose.get("geometry_safe") is not True)
        ):
            return None
    timestamp = media["ts"]
    clock = _record(media.get("time_reference"))
    source = _record(payload.get("source"))
    if (
        source.get("device_id") != payload.get("camera_id")
        or track.get("camera_id") != payload.get("camera_id")
        or (
            track.get("source_stream_id")
            and track["source_stream_id"] != payload.get("source_stream_id")
        )
    ):
        return None
    reference = (
        subject["category"],
        payload["tracklet_id"],
        subject.get("lifecycle_epoch"),
        subject.get("lifecycle_sequence"),
        resolve_source_id(packet),
        source.get("view_id"),
        mapping["calibrated_view_id"],
        revision,
        mapping.get("projection_model"),
        mapping.get("motion_epoch"),
        _record(mapping.get("visual_localization")).get("geometry_digest"),
        clock.get("kind"),
        clock.get("recording_id"),
    )
    return Sample(
        world["x"],
        world["z"],
        timestamp,
        max(0.05, radius),
        payload["capture_evidence"]["sequence"],
        payload["track_observation_index"],
        clock.get("kind") == "host_observation" and 0 < timestamp < 253402300800,
    ), reference


def _notice(category, barrier, policy):
    portuguese = {
        "person": "Pessoa",
        "dog": "Cão",
        "cat": "Gato",
        "car": "Carro",
        "truck": "Caminhão",
        "bus": "Ônibus",
        "motorcycle": "Motocicleta",
    }.get(category, category)
    title = (
        f"{portuguese} cruzou {barrier}"
        if policy == "restricted"
        else f"{portuguese} passou por {barrier}"
    )
    english = f"{category.capitalize()} crossed {barrier}"
    return {
        "pt-BR": {
            "title": title,
            "description": "A trajetória observada atravessou a linha mapeada.",
        },
        "en": {"title": english, "description": "The observed trajectory crossed the mapped line."},
    }


def _pulse(packet, barrier, hit, direction, *, automatic_barriers, joined_map_revision):
    previous, current = hit.before, hit.after
    point = {
        "x": previous.x + hit.fraction * (current.x - previous.x),
        "z": previous.z + hit.fraction * (current.z - previous.z),
    }
    timestamp = previous.ts + hit.fraction * (current.ts - previous.ts)
    payload = packet.payload
    capture = payload["capture_evidence"]
    source_id = resolve_source_id(packet)
    mapping = payload["mapping"]
    category = payload["subject"]["category"]
    # Stable under packet reconstruction, independent of display names and graph/demand IDs.
    identity = hashlib.sha256(
        json.dumps(
            [
                payload["camera_id"],
                source_id,
                capture["capture_instance"],
                capture["generation"],
                payload["tracklet_id"],
                barrier.composition_id,
                barrier.id,
                barrier.revision,
                hit.index,
                previous.sequence,
                current.sequence,
            ],
            separators=(",", ":"),
        ).encode()
    ).hexdigest()
    notice = _notice(category, barrier.name or barrier.id, hit.location["policy"])
    crossing = {
        "version": 1,
        "occurrence_id": identity,
        "composition_id": barrier.composition_id,
        "barrier_id": barrier.id,
        "barrier_name": barrier.name or barrier.id,
        "geometry_revision": barrier.revision,
        "mapping_revision": str(mapping.get("panorama_revision") or mapping.get("calibration_revision") or mapping["map_revision"]),
        "view_id": mapping["calibrated_view_id"],
        "camera_id": payload["camera_id"],
        "source_id": source_id,
        "category": category,
        "media_ts": timestamp,
        "occurred_at": timestamp if previous.civil_clock and current.civil_clock else None,
        "intersection": point,
        "direction": "negative_to_positive" if direction > 0 else "positive_to_negative",
        "segment_index": hit.index,
        "distance_along_segment_m": hit.distance,
        "uncertainty_m": hit.uncertainty,
        "notice_title": notice["pt-BR"]["title"],
        "notice_description": notice["pt-BR"]["description"],
        "notice_translations": notice,
        **hit.location,
        "evidence": [
            {"x": p.x, "z": p.z, "ts": p.ts, "sequence": p.sequence, "support_radius_m": p.radius}
            for p in (previous, current)
        ],
    }
    reference = {
        "validator": "composition_evidence.validate.cameras_line_crossing",
        "composition_id": barrier.composition_id,
        "element_id": barrier.id,
        "automatic_barriers": automatic_barriers,
        "revision": barrier.revision,
        "camera_id": payload["camera_id"],
        "source_id": source_id,
        **{
            key: mapping[key]
            for key in ("map_revision", "panorama_revision", "calibrated_view_id")
            if mapping.get(key) is not None
        },
    }
    if joined_map_revision:
        reference["map_revision"] = joined_map_revision
    base = {
        **{
            key: payload[key]
            for key in (
                "source",
                "source_stream_id",
                "camera_id",
                "camera_name",
                "media",
                "frame_ts",
                "capture_evidence",
                "mapping",
            )
            if key in payload
        },
        "event_id": identity,
        "frame_ts": payload.get("frame_ts", payload["media"]["ts"]),
        "line_crossing": crossing,
        "correlation_id": identity,
        "composition_evidence": reference,
        "world": point,
        "world_anchor": point,
        "access_scope": {
            **_record(payload.get("access_scope")),
            "requires_composition_read": True,
            "composition_id": barrier.composition_id,
        },
    }
    for lifecycle in (Lifecycle.OPEN, Lifecycle.CLOSE):
        subject = {
            "type": "event",
            "id": identity,
            "category": category,
            "world_anchor": point,
            "lifecycle": lifecycle.value,
            "started_ts": timestamp,
        }
        yield replace(
            packet,
            stream_id=f"passage:{identity}",
            lifecycle=lifecycle,
            parent_packet_id=packet.packet_id,
            packet_id=hashlib.sha256(f"{identity}:{lifecycle.value}".encode()).hexdigest(),
            payload={**base, "subject": subject},
            artifacts={},
            metadata={**packet.metadata, "event_id": identity, "correlation_id": identity},
        )


class LineCrossingRuntime(TransformOperatorRuntime):
    def __init__(self, config, dependencies):
        self.config = LineCrossingConfig.model_validate(config)
        self.dependencies = dependencies
        self.barriers = []
        self.joins = {}
        self.snapshot = object()
        self.diagnostics = []
        self.map_revision = None
        self.trails = OrderedDict()
        self.closed = ClosedSubjectLedger()

    async def _refresh(self, context, *, authoritative=False):
        remote = getattr(self.dependencies, "processing_emit_projected_event", None) is not None
        if remote:
            snapshot = self.config
        else:
            store = getattr(self.dependencies, "config_store", None)
            try:
                if store is None:
                    snapshot = None
                else:
                    reader = (
                        store.get_config
                        if authoritative
                        else getattr(store, "get_runtime_snapshot", store.get_config)
                    )
                    snapshot = await reader()
            except Exception:
                snapshot = None
        if snapshot is not self.snapshot:
            self.snapshot = snapshot
            if remote:
                self.map_revision = self.config.prepared_map_revision
                barriers = self.config.prepared_barriers or []
                diagnostics = (
                    []
                    if self.config.prepared_barriers is not None
                    else ["missing_prepared_barriers"]
                )
            else:
                composition = (
                    next(
                        (c for c in snapshot.compositions if c.id == self.config.composition_id),
                        None,
                    )
                    if snapshot
                    else None
                )
                barriers, diagnostics = resolve_barriers(composition, self.config.element_ids)
                self.map_revision = composition_revision(composition) if composition else None
            if len(barriers) > MAX_BARRIERS:
                barriers, diagnostics = [], ["barrier_capacity_exceeded"]
            revisions = {item.id: item.revision for item in barriers}
            if revisions != {item.id: item.revision for item in self.barriers}:
                self.joins = _joined_ends(barriers)
                for trail in self.trails.values():
                    trail.reset()
            self.barriers = barriers
            self.diagnostics = diagnostics
        if getattr(context, "metrics", None) is not None:
            context.metrics.unavailable_reason = (
                "ext.cameras.crossing.barriers_unavailable"
                if self.diagnostics
                else "ext.cameras.crossing.no_barriers"
                if not self.barriers
                else None
            )

    def _expire(self):
        now = time.monotonic()
        while self.trails and now - next(iter(self.trails.values())).seen > 5:
            key, _ = self.trails.popitem(last=False)
            self.closed.forget_active(key)

    async def on_idle(self, context):
        self._expire()
        await self._refresh(context)
        return []

    async def process_packet(self, packet: Packet, context):
        await self._refresh(context)
        self._expire()
        payload = packet.payload
        subject = _record(payload.get("subject"))
        key = (payload.get("source_stream_id"), payload.get("camera_id"), subject.get("id"))
        if not all(isinstance(part, str) and part for part in key):
            return []
        trail = self.trails.get(key)
        capture = _record(payload.get("capture_evidence"))
        if self.closed.capacity_reached or self.closed.observe(key, subject, retain=False):
            return []
        if packet.lifecycle == Lifecycle.CLOSE:
            if trail and trail.capture and not capture_accepts_close(capture, *trail.capture[:2]):
                return []
            self.closed.close(key, subject)
            self.trails.pop(key, None)
            return []
        if not self.barriers:
            return []
        freshness = resolve_frame_freshness(packet)
        if freshness.age_seconds is None or freshness.age_seconds > 5:
            if trail:
                trail.reset()
            return []
        tag = (capture["capture_instance"], capture["generation"], capture["sequence"])
        if trail is not None and trail.capture:
            if capture["published_at"] < trail.published_at or (
                trail.capture[0] == tag[0] and tag[1:] <= trail.capture[1:]
            ):
                return []
            if tag[:2] != trail.capture[:2]:
                trail.reset()
        if trail is None:
            if len(self.trails) >= self.config.max_subjects:
                evicted, _ = self.trails.popitem(last=False)
                self.closed.forget_active(evicted)
            if self.closed.observe(key, subject):
                return []
            trail = self.trails[key] = Trail()
        trail.capture, trail.published_at, trail.seen = (
            tag,
            capture["published_at"],
            time.monotonic(),
        )
        self.trails.move_to_end(key)
        observation = _sample(packet, self.config)
        if observation is None:
            trail.reset()
            if subject.get("category") in self.config.categories and getattr(
                context, "metrics", None
            ):
                context.metrics.unavailable_reason = "ext.cameras.crossing.observation_unqualified"
            return []
        current, reference = observation
        before = trail.last
        if before is not None and trail.reference == reference and current.ts <= before.ts:
            return []
        if before is not None:
            elapsed = current.ts - before.ts
            speed_limit = {"person": 12, "cat": 18, "dog": 25}.get(subject["category"], 55)
            if (
                reference != trail.reference
                or current.observation != before.observation + 1
                or not 0 < elapsed <= self.config.max_gap_seconds
                or math.hypot(current.x - before.x, current.z - before.z)
                > speed_limit * elapsed + current.radius + before.radius
            ):
                trail.reset()
        pulses = []
        if trail.last is not None:
            for barrier in self.barriers:
                for hit, direction in _crossings(trail, barrier, current, self.joins):
                    # A panorama revision identifies the camera view, not the neighbor.
                    # Bind a join-dependent event to the composition that supplied both arms.
                    if hit.joined and (
                        not self.map_revision
                        or payload["mapping"].get("map_revision") not in (None, self.map_revision)
                    ):
                        continue
                    pulses.append(
                        tuple(
                            _pulse(
                                packet,
                                barrier,
                                hit,
                                direction,
                                automatic_barriers=not self.config.element_ids,
                                joined_map_revision=self.map_revision if hit.joined else None,
                            )
                        )
                    )
        trail.last, trail.reference = current, reference
        if not pulses:
            return []
        remote = getattr(self.dependencies, "processing_emit_projected_event", None) is not None
        if not remote:
            # Read external edits at the moment of emitting, including manual consumers.
            # A composition saved between sampling and confirmation invalidates this batch.
            observed_snapshot = self.snapshot
            await self._refresh(context, authoritative=True)
            if self.snapshot is not observed_snapshot:
                return []
        outputs = []
        for opened, closed in pulses:
            if not remote:
                evidence = opened.payload["composition_evidence"]
                if (
                    evidence.get("map_revision") is not None
                    and evidence["map_revision"] != self.map_revision
                ):
                    continue
                services = getattr(self.dependencies, "services", None)
                if (
                    services is not None or evidence.get("panorama_revision") is not None
                ) and not await composition_evidence_current(services, opened.payload):
                    continue
            for event in (opened, closed):
                await context.emit(event, port="passages")
                if event.payload["line_crossing"]["policy"] == "restricted":
                    outputs.append(event)
        return outputs


def _diagnostics(config, context):
    parsed = LineCrossingConfig.model_validate(config)
    if not parsed.composition_id:
        return [
            OperatorDiagnostic(
                severity="error",
                code="camera_crossing_composition_required",
                message="A mapped composition is required.",
                suggestion="Select a composition in the crossing operator.",
            )
        ]
    if "compositions" not in context:
        return []
    composition = None
    for entry in context.get("compositions") or []:
        identifier = entry.get("id") if isinstance(entry, dict) else getattr(entry, "id", None)
        if identifier == parsed.composition_id:
            try:
                composition = Composition.model_validate(entry)
            except ValidationError:
                pass
            break
    barriers, problems = resolve_barriers(composition, parsed.element_ids)
    if len(barriers) > MAX_BARRIERS:
        return [
            OperatorDiagnostic(
                severity="error",
                code="camera_crossing_capacity_exceeded",
                message="The number of monitored barriers exceeds capacity.",
                suggestion="Select a smaller set of barriers.",
            )
        ]
    if not problems:
        return []
    return [
        OperatorDiagnostic(
            severity="warning" if barriers else "error",
            code="camera_crossing_barrier_unavailable",
            message="One or more mapped barriers are unavailable.",
            suggestion="Inspect the selected composition and references.",
        )
    ]


def register_line_crossing_operator(registry):
    registry.register_operator(
        operator_id="camera.line_crossing",
        description="Detect observed crossings of mapped barriers.",
        config_model=LineCrossingConfig,
        inputs=[{"name": "in", "required": True}],
        outputs=[{"name": "out"}, {"name": "passages"}],
        capabilities=["camera", "tracking", "rate_limited_emission", "versioned_remote_config"],
        execution_mode="in_event_loop",
        max_concurrency=1,
        requires_payload_keys=["subject", "mapping", "capture_evidence"],
        produces_payload_keys=[
            "subject",
            "line_crossing",
            "correlation_id",
            "access_scope",
            "composition_evidence",
            "source",
            "media",
            "camera_id",
            "capture_evidence",
            "frame_ts",
            "mapping",
        ],
        state_kind="stateful_per_stream",
        ordering="strict",
        share_strategy="never",
        owner="com.toposync.cameras",
        diagnostics_factory=_diagnostics,
        runtime_factory=lambda config, dependencies: LineCrossingRuntime(config, dependencies),
    )
