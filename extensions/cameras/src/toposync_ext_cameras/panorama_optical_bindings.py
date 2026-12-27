"""Source-bound calibration for point visits and independent route proofs."""

from __future__ import annotations

import math
from collections import defaultdict
from dataclasses import dataclass

import cv2
import numpy as np
from pydantic import BaseModel, ConfigDict, Field, model_validator

from .panorama_capture import PanoramaCaptureError
from .panorama_optical_geometry import REPETITIONS
from .panorama_route_coverage import LensAlignment
from .panorama_routes import _KEY, _MAX_OUTBOUND_SECONDS, RoutePoint
from .pipelines.parking_activity import ParkingActivityConfig
from .processing.panorama_mapping import ray_to_image_pixel
from .visual_region_models import Coordinate, RegionReference

SCOPE = ("camera_id", "source_id", "binding_id", "revision", "zoom_source_id")
LEG_LIMIT = 4
MINIMUM_QUALIFIED_MARKS = 3


class BindPoint(BaseModel):
    model_config = ConfigDict(extra="forbid")
    zoom_source_id: str = Field(min_length=1, max_length=128)
    reference: RegionReference
    guard_point: RoutePoint | None = None
    replace_binding_id: str | None = Field(default=None, pattern=r"^[0-9a-f]{32}$")
    replace_revision: int | None = Field(default=None, ge=1, strict=True)
    pipeline_id: str | None = Field(default=None, min_length=1, max_length=128)

    @model_validator(mode="after")
    def consistent_binding(self):
        if ((self.replace_binding_id is None) != (self.replace_revision is None)
                or self.replace_binding_id and (self.pipeline_id or self.guard_point)):
            raise ValueError("A guard change requires the original binding and revision only")
        return self


class PointRevision(BaseModel):
    model_config = ConfigDict(extra="forbid")
    revision: int = Field(ge=1, strict=True)


class PointTrial(PointRevision):
    request_id: str = Field(pattern=_KEY)
    u: Coordinate
    v: Coordinate
    live_point: bool = Field(default=False, strict=True)


def source_reference(binding):
    if binding["geometry"]["projection"] != "equirectangular":
        raise PanoramaCaptureError("source_panorama_geometry_incompatible")
    return dict(artifact_id=binding["id"], revision=binding["revision"],
                geometry_digest=binding["geometry"]["model_digest"])


def event_focus_path(pipeline, camera_id, source_id):
    """Authorize the live lifecycle branch, independently of diagnostic outputs."""
    from toposync.runtime.pipelines.editing import pipeline_revision

    graph = pipeline.graph
    if pipeline.enabled is not True or graph.get("schema_version") != 2:
        return None
    nodes = {}
    for node in graph.get("nodes", ()):
        key = node.get("id")
        if not isinstance(key, str) or not key or key in nodes:
            return None
        nodes[key] = node
    destinations = [key for key, node in nodes.items() if node.get("operator") == "ptz_attention.request"]
    if len(destinations) != 1:
        return None
    destination = destinations[0]
    profile_id = nodes[destination].get("config", {}).get("profile_id")
    if not isinstance(profile_id, str) or not profile_id.strip():
        return None

    incoming = defaultdict(list)
    for edge in graph.get("edges", ()):
        incoming[edge["to"]["node"]].append(edge)
    # Only the recorded occurrence can drive a visit. No merge, sampling of
    # lifecycle transitions or substitution of the parking diagnostics port.
    key = destination
    for operator in ("ptz_attention.request", "core.record_occurrence", "vision.activity_evidence",
                     "vision.crop_objects", "camera.parking_activity", "vision.track", "vision.detect",
                     "core.fps_reducer", "camera.source"):
        node = nodes.get(key, {})
        if operator == "core.fps_reducer" and node.get("operator") == "camera.source":
            continue
        if node.get("operator") != operator or node.get("enabled", True) is not True:
            return None
        config = node.get("config", {})
        if operator == "core.record_occurrence" and (
                config.get("forward_lifecycle") is not True or config.get("captures_enabled") is not True):
            return None
        if operator == "camera.parking_activity" and config.get("optical_point") is not True:
            return None
        if operator == "camera.source":
            if incoming[key] or config.get("camera_id") != camera_id or config.get("source_id") != source_id:
                return None
            break
        if len(incoming[key]) != 1:
            return None
        edge, = incoming[key]
        if (edge.get("enabled", True) is not True or edge["from"].get("port") != "out"
                or edge["to"].get("port") != "in"):
            return None
        if operator not in {"vision.track", "vision.detect", "core.fps_reducer"} and (
                edge.get("queue", {}).get("drop_policy") != "block"):
            return None
        key = edge["from"]["node"]
    return dict(pipeline_id=pipeline.name, node_id=destination, profile_id=profile_id,
                pipeline_revision=pipeline_revision(pipeline))


def same_pipeline_binding(policy, candidate):
    """A legacy photo binding can never acquire event focus implicitly."""
    if not policy or not candidate:
        return False
    if "event_focus" not in policy:
        return policy == {key: value for key, value in candidate.items() if key != "event_focus"}
    return policy == candidate


def pipeline_binding(pipeline, camera_id, source_id, reference):
    """Pin the ordered area masks and the detector, not an arbitrary file or a client ray."""
    from .optical_observations import area_revisions, parking_policy_digest

    nodes = defaultdict(list)
    for node in pipeline.graph.get("nodes", []):
        nodes[node.get("operator") or node.get("operator_id")].append(node.get("config") or {})
    if any(len(nodes[key]) != 1 for key in ("camera.source", "camera.parking_activity", "vision.detect")):
        return None
    source = nodes["camera.source"][0]
    if source.get("camera_id") != camera_id or source.get("source_id") != source_id:
        return None
    parking = ParkingActivityConfig.model_validate(nodes["camera.parking_activity"][0])
    if (not parking.optical_point or not parking.areas
            or parking.areas[0].region.reference.model_dump() != reference
            or parking.areas[0].region.camera_id != camera_id
            or parking.areas[0].region.source_id != source_id):
        return None
    detector = nodes["vision.detect"][0]
    confidence = float(detector.get("confidence_threshold", .40))
    if not detector.get("model_id") or not 0 < confidence <= 1:
        return None
    policy = dict(pipeline_id=pipeline.name, model_id=detector["model_id"], confidence=confidence,
                  area_revisions=area_revisions(parking), policy_digest=parking_policy_digest(parking),
                  areas=[{"id": area.id, "name": area.region.name} for area in parking.areas])
    if path := event_focus_path(pipeline, camera_id, source_id):
        policy["event_focus"] = path
    return policy


def alignment_data(value: LensAlignment):
    return dict(wide_size=list(value.wide_size), zoom_size=list(value.zoom_size),
                matrix=value.matrix.tolist(), error_pixels=value.error_pixels)


def alignment_from(data):
    return LensAlignment(tuple(data["wide_size"]), tuple(data["zoom_size"]),
                         np.asarray(data["matrix"], dtype=float), float(data["error_pixels"]))


def guard_pixel(lens, rotation, ray):
    pixel = ray_to_image_pixel(ray, lens, rotation_matrix=rotation)
    if pixel is None or not np.isfinite(pixel).all():
        raise PanoramaCaptureError("optical_point_unqualified")
    return [float(pixel[0]) - lens["cx"], float(pixel[1]) - lens["cy"]]


@dataclass(frozen=True)
class Qualification:
    samples: list[dict]
    duration: float
    arrival_error: float
    remaining_duration: float

    @property
    def uses_preset(self) -> bool:
        return bool(self.samples[0]["response"].get("preset_digest"))

    @property
    def destination_alignment(self):
        return alignment_from(self.samples[-1]["arrival_alignment"])


def measured_marks(record):
    """Only independent full round trips from this exact guard count."""
    groups = defaultdict(dict)
    for item in record.get("trials", ()):
        if (not isinstance(item.get("response"), dict) or not item["response"] or not item.get("arrival_alignment")
                or not 0 < item["photo_seconds"] < _MAX_OUTBOUND_SECONDS
                or not 0 <= item.get("preparation_seconds", 0.) < item["photo_seconds"]
                or not 0 <= item["error_pixels"] < math.inf):
            continue
        group = groups[tuple(item["point"])]
        # A new preset revision or a switch between pulses and native recall
        # starts a new series at this mark. A mark still counts at most once.
        preset = item["response"].get("preset_digest")
        if group and next(iter(group.values()))["response"].get("preset_digest") != preset:
            group.clear()
        group[item["id"]] = item
    return {point: list(values.values())[-REPETITIONS:] for point, values in groups.items()}


def qualified_marks(record):
    return [samples for samples in measured_marks(record).values() if len(samples) >= REPETITIONS]


def qualification_progress(record):
    """Only validated, independent returns count. Never expose the target coordinates here."""
    counts = sorted((len(group) for group in measured_marks(record).values()), reverse=True)
    return dict(required_marks=MINIMUM_QUALIFIED_MARKS, repetitions=REPETITIONS,
                completed_marks=counts.count(REPETITIONS), passes=counts[:MINIMUM_QUALIFIED_MARKS])


def direct_duration(record):
    """A live point needs a proven home, not an interpolated motor response.

    Only _record_trial writes these samples, after a verified marker and a
    verified return. A live click can take longer than the attachment window.
    """
    policy = record.get("policy") or {}
    if record.get("guard_point") and record.get("guard") and policy.get("event_focus"):
        for sample in reversed(record.get("trials", ())):
            duration = sample.get("photo_seconds")
            if (sample.get("id") and sample.get("arrival_alignment") and type(duration) in (float, int)
                    and 0 <= sample.get("preparation_seconds", 0.) < duration < 60
                    and 0 <= sample.get("error_pixels", math.inf) < math.inf):
                return duration
    return None


def qualification(record, pixel=None):
    """Use only a tested angular interval within one direction, never extrapolate."""
    qualified = qualified_marks(record)
    if len(qualified) < MINIMUM_QUALIFIED_MARKS:
        return None
    if pixel is None:
        return True
    target = np.asarray(pixel, dtype=float)
    if target.shape != (2,) or not np.isfinite(target).all():
        return None
    # A pure tilt is not qualified by interpolating between opposite pan moves.
    def same_direction(group):
        point = np.asarray(group[-1]["pixel"])
        return np.all(np.where(np.abs(target) <= 1e-4, np.abs(point) <= 1e-4, point * target >= 0))

    compatible = [group for group in qualified if same_direction(group)]
    if not compatible:
        return None
    points = np.float32([group[-1]["pixel"] for group in compatible])
    hull = cv2.convexHull(points)
    if cv2.pointPolygonTest(hull, tuple(target), True) < -1e-4:
        return None
    nearest = min(compatible, key=lambda group: np.linalg.norm(target - group[-1]["pixel"]))
    attempts = [trial for group in compatible for trial in group]
    return Qualification(nearest, max(t["photo_seconds"] for t in attempts),
                         max(t["error_pixels"] for t in attempts),
                         max(t["photo_seconds"] - t.get("preparation_seconds", 0.) for t in attempts))
