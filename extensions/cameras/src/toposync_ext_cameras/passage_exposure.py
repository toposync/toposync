"""Detector exposure for portions of a flow where both sides are observable."""

from dataclasses import dataclass
import math

import numpy as np
from pydantic import BaseModel, ConfigDict, Field

from toposync.runtime.pipelines.execution import TransformOperatorRuntime
from toposync.runtime.pipelines.images import resolve_image_artifact_for_data
from toposync.runtime.pipelines.packet_contract import resolve_frame_freshness, resolve_source_id
from toposync.runtime.pipelines.runtime import Packet

from .line_barriers import Barrier, resolve_barriers
from .processing.composition_revision import composition_revision


def civil_observation_time(payload):
    media = payload.get("media") or {}
    timestamp = media.get("ts")
    reference = media.get("time_reference") or {}
    if (
        reference.get("kind") == "host_observation"
        and type(timestamp) in (int, float)
        and 0 < timestamp < 253402214400
    ):
        return float(timestamp)
    return None


def qualified_ground_tiles(packet, project):
    """Return convex footprints of sampled image tiles with usable light and contrast.

    All four corners and center must project into the calibrated region of this
    frame. Uniform, dark, saturated, declared occluded, or missing images abstain.
    """
    vision = packet.payload.get("vision")
    if (
        not isinstance(vision, dict)
        or vision.get("task") != "detection"
        or not isinstance(vision.get("detections"), list)
    ):
        return []
    if packet.payload.get("occluded") or packet.payload.get("visibility_unavailable"):
        return []
    _, frame = resolve_image_artifact_for_data(packet, input_artifact_name=None)
    if not isinstance(frame, np.ndarray) or frame.ndim not in (2, 3) or min(frame.shape[:2]) < 32:
        return []
    height, width = frame.shape[:2]
    tiles = []
    projected = {}

    def ground(x, y):
        key = (x, y)
        if key not in projected:
            projected[key] = project(key)
        return projected[key]

    for row in range(8):
        for column in range(8):
            u, v = column / 8, row / 8
            patch = frame[
                int(v * height) : int((v + 0.125) * height) : max(1, height // 64),
                int(u * width) : int((u + 0.125) * width) : max(1, width // 64),
            ]
            # High saturation or no usable texture means the sampled surface is not measurable.
            if patch.ndim == 3:
                patch = patch.mean(axis=2)
            if not patch.size or not (12 <= patch.mean() <= 243) or patch.std() < 5:
                continue
            points = [
                ground(x, y)
                for x, y in (
                    (u, v),
                    (u + 0.125, v),
                    (u + 0.125, v + 0.125),
                    (u, v + 0.125),
                    (u + 0.0625, v + 0.0625),
                )
            ]
            if any(
                p is None or len(p) != 2 or not all(math.isfinite(axis) for axis in p)
                for p in points
            ):
                continue
            polygon = [[float(x), float(z)] for x, z in points[:4]]
            # Degenerate and folded projections cannot certify a visible strip.
            signs = [
                cross(polygon[i], polygon[(i + 1) % 4], polygon[(i + 2) % 4]) for i in range(4)
            ]
            if all(n > 1e-9 for n in signs):
                tiles.append(polygon)
            elif all(n < -1e-9 for n in signs):
                tiles.append(list(reversed(polygon)))
    return tiles


def cross(a, b, p):
    return (b[0] - a[0]) * (p[1] - a[1]) - (b[1] - a[1]) * (p[0] - a[0])


def _covered(start, end, polygons):
    """Clip a segment to each convex tile and union the resulting intervals."""
    intervals = []
    for polygon in polygons:
        lo, hi = 0.0, 1.0
        for a, b in zip(polygon, polygon[1:] + polygon[:1]):
            c0, c1 = cross(a, b, start), cross(a, b, end)
            if c0 < -1e-8 and c1 < -1e-8:
                lo, hi = 1, 0
                break
            if c0 < -1e-8:
                lo = max(lo, c0 / (c0 - c1))
            elif c1 < -1e-8:
                hi = min(hi, c0 / (c0 - c1))
        if lo <= hi:
            intervals.append((lo, hi))
    current = 0.0
    for lo, hi in sorted(intervals):
        if lo > current + 1e-7:
            return False
        current = max(current, hi)
    return current >= 1 - 1e-7


def barrier_observable(barrier, tiles):
    for start, end, length in zip(barrier.vertices, barrier.vertices[1:], barrier.lengths):
        dx, dz = end.x - start.x, end.z - start.z
        margin = max(0.15, barrier.drawing_tolerance_m)
        for sign in (-1, 0, 1):
            x, z = -sign * margin * dz / length, sign * margin * dx / length
            if not _covered((start.x + x, start.z + z), (end.x + x, end.z + z), tiles):
                return False
    return True


class ExposureConfig(BaseModel):
    model_config = ConfigDict(extra="forbid")
    composition_id: str = Field(default="", max_length=256)
    prepared_map_revision: str | None = Field(default=None, pattern=r"^[0-9a-f]{64}$")
    prepared_barriers: list[Barrier] = Field(default_factory=list, max_length=1024)
    element_ids: list[str] = Field(default_factory=list, max_length=1024)
    categories: list[str] = Field(default_factory=lambda: ["person"], min_length=1, max_length=64)


@dataclass
class _Interval:
    started: float
    last: float
    sequence: int


class PassageExposureRuntime(TransformOperatorRuntime):
    def __init__(self, config, dependencies):
        self.config = ExposureConfig.model_validate(config)
        self.dependencies = dependencies
        self.snapshot = None
        self.remote = getattr(dependencies, "processing_emit_projected_event", None) is not None
        self.barriers = []
        self.revision = None
        self.intervals = {}
        self._visibility_cache = None

    def _visible_barriers(self, tiles):
        if not tiles or not self.barriers:
            return ()
        # Fixed cameras frequently have the same qualified tiles across consecutive frames.
        footprint = tuple(tuple((x, z) for x, z in polygon) for polygon in tiles)
        cached = self._visibility_cache
        if cached and cached[0] is self.barriers and cached[1] == footprint:
            return cached[2]
        points = [point for polygon in footprint for point in polygon]
        xs, zs = zip(*points)
        left, near, right, far = min(xs) - 1e-7, min(zs) - 1e-7, max(xs) + 1e-7, max(zs) + 1e-7
        visible = []
        for barrier in self.barriers:
            x0, z0, x1, z1 = barrier.bounds
            if left <= x0 and near <= z0 and x1 <= right and z1 <= far and barrier_observable(barrier, footprint):
                visible.append(barrier)
        self._visibility_cache = (self.barriers, footprint, visible)
        return visible

    async def process_packet(self, packet, context):
        capture = packet.payload.get("capture_evidence")
        view = packet.payload.get("passage_view")
        capture = capture if isinstance(capture, dict) else {}
        view = view if isinstance(view, dict) else {}
        source_info = packet.payload.get("source")
        source_info = source_info if isinstance(source_info, dict) else {}
        camera = packet.payload.get("camera_id")
        source = resolve_source_id(packet)
        at = civil_observation_time(packet.payload)
        sequence = capture.get("sequence")
        origin = (camera, source)
        prefix = (
            camera,
            source,
            view.get("view_id"),
            view.get("mapping_revision"),
            capture.get("capture_instance"),
            capture.get("generation"),
        )
        freshness = resolve_frame_freshness(packet)
        if (
            freshness.age_seconds is None
            or freshness.age_seconds > 5
            or source_info.get("device_id", camera) != camera
            or at is None
            or not all(isinstance(v, str) and v for v in prefix[:5])
            or view.get("composition_id") != self.config.composition_id
        ):
            self.intervals = {k: v for k, v in self.intervals.items() if k[:2] != origin}
            return []
        if self.remote:
            self.barriers = self.config.prepared_barriers
            self.revision = self.config.prepared_map_revision
            if not self.revision:
                return []
        else:
            store = self.dependencies.config_store
            configuration = await getattr(store, "get_runtime_snapshot", store.get_config)()
            if configuration is not self.snapshot:
                composition = next(
                    (
                        item
                        for item in configuration.compositions
                        if item.id == self.config.composition_id
                    ),
                    None,
                )
                self.revision = composition_revision(composition) if composition else None
                self.barriers = (
                    resolve_barriers(composition, self.config.element_ids)[0] if composition else []
                )
                self.snapshot = configuration
        if view.get("map_revision") is not None and view["map_revision"] != self.revision:
            self.intervals = {k: v for k, v in self.intervals.items() if k[:2] != origin}
            return []
        tiles = view.get("tiles") or []
        if (
            (view.get("map_revision") is None and view.get("panorama_revision") is None)
            or not isinstance(tiles, list)
            or len(tiles) > 64
            or any(
                not isinstance(poly, list)
                or len(poly) != 4
                or any(
                    not isinstance(point, (tuple, list))
                    or len(point) != 2
                    or not all(type(axis) in (int, float) and math.isfinite(axis) for axis in point)
                    for point in poly
                )
                for poly in tiles
            )
        ):
            self.intervals = {k: v for k, v in self.intervals.items() if k[:2] != origin}
            return []
        outputs = []
        present = set()
        for barrier in self._visible_barriers(tiles):
            key = (*prefix, barrier.id, barrier.revision)
            present.add(key)
            previous = self.intervals.get(key)
            if previous and (at <= previous.last or sequence <= previous.sequence):
                continue
            if previous is None or at - previous.last > 1.0:
                self.intervals[key] = _Interval(at, at, sequence)
                continue
            previous.last, previous.sequence = at, sequence
            stop = math.floor(at)
            if stop - previous.started < 8:
                continue
            exposure = {
                "composition_id": self.config.composition_id,
                "camera_id": camera,
                "source_id": source,
                "view_id": view["view_id"],
                "mapping_revision": str(view["mapping_revision"]),
                "barrier_id": barrier.id,
                "geometry_revision": barrier.revision,
                "start_at": previous.started,
                "end_at": stop,
                "qualified": True,
                "location_bins": ["*"],
                "categories": self.config.categories,
            }
            evidence = {
                "validator": "composition_evidence.validate.cameras_line_crossing",
                "composition_id": self.config.composition_id,
                "element_id": barrier.id,
                "revision": barrier.revision,
                "map_revision": self.revision,
                "automatic_barriers": not self.config.element_ids,
                "panorama_revision": view.get("panorama_revision"),
                "calibrated_view_id": view["view_id"],
                "camera_id": camera,
                "source_id": source,
            }
            outputs.append(
                Packet.create(
                    stream_id=f"exposure:{camera}:{source}:{barrier.id}",
                    payload={
                        "passage_exposure": exposure,
                        "composition_evidence": evidence,
                        "access_scope": {
                            "requires_composition_read": True,
                            "composition_id": self.config.composition_id,
                        },
                    },
                    parent_packet_id=packet.packet_id,
                )
            )
            previous.started = stop
        self.intervals = {
            k: v for k, v in self.intervals.items() if k[:2] != origin or k in present
        }
        return outputs


def register_passage_exposure(registry):
    registry.register_operator(
        operator_id="camera.passage_exposure",
        description="Qualified observation time on both sides of a mapped barrier.",
        config_model=ExposureConfig,
        inputs=[{"name": "in", "required": True}],
        outputs=[{"name": "out"}],
        capabilities=["camera", "versioned_remote_config"],
        produces_payload_keys=["passage_exposure", "composition_evidence"],
        execution_mode="in_event_loop",
        max_concurrency=1,
        state_kind="stateful_per_stream",
        ordering="strict",
        share_strategy="never",
        owner="com.toposync.cameras",
        runtime_factory=lambda config, dependencies: PassageExposureRuntime(config, dependencies),
    )
