"""Normalized, composition-scoped geometry for observed line crossings."""

from __future__ import annotations

import hashlib
import json
import math
from functools import cached_property
from typing import Annotated, Literal

from pydantic import BaseModel, ConfigDict, Field, ValidationError, model_validator

from toposync.runtime.config_store import Composition, CompositionElement


WALL_TYPE = "com.toposync.structural.wall"
BOUNDARY_TYPE = "com.toposync.structural.boundary"
BARRIER_TYPES = frozenset({WALL_TYPE, BOUNDARY_TYPE})
DEFAULT_DRAWING_TOLERANCE_M = 0.25
MAX_VERTICES = 256
MAX_OPENINGS = 256

Identifier = Annotated[str, Field(min_length=1, max_length=256)]
Tolerance = Annotated[float, Field(strict=True, ge=0, le=100)]
Distance = Annotated[float, Field(strict=True, ge=0)]
Coordinate = Annotated[float, Field(strict=True, ge=-1e8, le=1e8)]


class GeometryValue(BaseModel):
    model_config = ConfigDict(frozen=True, extra="forbid", allow_inf_nan=False)


class BarrierPoint(GeometryValue):
    x: Coordinate
    z: Coordinate

    def distance(self, other: BarrierPoint) -> float:
        return math.hypot(self.x - other.x, self.z - other.z)


class BarrierOpening(GeometryValue):
    id: Identifier
    name: str = Field(default="", max_length=512)
    kind: Literal["door", "gate"]
    start_m: Distance
    end_m: Distance
    drawing_tolerance_m: Tolerance | None = None

    @model_validator(mode="after")
    def check_interval(self):
        if self.end_m <= self.start_m:
            raise ValueError("Opening needs a nonempty interval")
        return self


def _interval_covers(intervals: list[tuple[float, float]], lower: float, upper: float) -> bool:
    """Cover with the union. A shared internal seam between doors is traversable."""
    merged: list[tuple[float, float]] = []
    for start, end in sorted(intervals):
        if merged and start <= merged[-1][1]:
            merged[-1] = (merged[-1][0], max(end, merged[-1][1]))
        else:
            merged.append((start, end))
    return any(start < lower and upper < end for start, end in merged)


class Barrier(GeometryValue):
    composition_id: Identifier
    id: Identifier
    name: str = Field(default="", max_length=512)
    kind: Literal["wall", "boundary"]
    vertices: tuple[BarrierPoint, ...] = Field(min_length=2, max_length=MAX_VERTICES)
    openings: tuple[BarrierOpening, ...] = Field(default=(), max_length=MAX_OPENINGS)
    drawing_tolerance_m: Tolerance = DEFAULT_DRAWING_TOLERANCE_M
    revision: str = Field(default="", max_length=64)

    @cached_property
    def lengths(self) -> tuple[float, ...]:
        return tuple(a.distance(b) for a, b in zip(self.vertices, self.vertices[1:]))

    @cached_property
    def bounds(self) -> tuple[float, float, float, float]:
        xs = [point.x for point in self.vertices]
        zs = [point.z for point in self.vertices]
        return min(xs), min(zs), max(xs), max(zs)

    @model_validator(mode="after")
    def check_geometry(self):
        if self.kind == "wall" and len(self.vertices) != 2:
            raise ValueError("A wall must have exactly two endpoints")
        if self.kind != "wall" and self.openings:
            raise ValueError("An opening must belong to a wall")
        if any(length <= 1e-6 for length in self.lengths):
            raise ValueError("A barrier needs distinct consecutive vertices")
        if any(opening.end_m > self.lengths[0] + 1e-8 for opening in self.openings):
            raise ValueError("Opening exceeds its host wall")
        if len({opening.id for opening in self.openings}) != len(self.openings):
            raise ValueError("Opening identifiers must be unique within a wall")
        semantic = self.model_dump(mode="json", exclude={"revision", "name"})
        semantic["openings"] = sorted(
            [
                {key: value for key, value in opening.items() if key != "name"}
                for opening in semantic["openings"]
            ],
            key=lambda opening: opening["id"],
        )
        revision = hashlib.sha256(
            json.dumps(semantic, sort_keys=True, allow_nan=False).encode()
        ).hexdigest()
        if self.revision and self.revision != revision:
            raise ValueError("Barrier revision does not match its geometry")
        object.__setattr__(self, "revision", revision)
        return self

    def classify(
        self,
        segment_index: int,
        distance_m: float,
        uncertainty_m: float,
        *,
        joined_vertex: int | None = None,
    ) -> dict | None:
        """Classify the plausible crossing interval. uncertainty_m includes the barrier drawing margin."""
        if (
            not 0 <= segment_index < len(self.lengths)
            or not math.isfinite(distance_m)
            or not math.isfinite(uncertainty_m)
            or uncertainty_m < 0
        ):
            return None
        length = self.lengths[segment_index]
        if not 0 <= distance_m <= length:
            return None
        radius = max(uncertainty_m, self.drawing_tolerance_m)
        lower, upper = distance_m - radius, distance_m + radius
        closed = self.vertices[0] == self.vertices[-1]
        if not closed and (
            (segment_index == 0 and lower <= 0 and joined_vertex != 0)
            or (
                segment_index == len(self.lengths) - 1
                and upper >= length
                and joined_vertex != len(self.lengths)
            )
        ):
            return None

        projection_error = radius - self.drawing_tolerance_m
        observed_lower, observed_upper = (
            distance_m - projection_error,
            distance_m + projection_error,
        )
        possible = []
        assured = []
        unique_opening = None
        for opening in self.openings:
            margin = opening.drawing_tolerance_m
            if margin is None:
                margin = self.drawing_tolerance_m
            if observed_upper < opening.start_m - margin or observed_lower > opening.end_m + margin:
                continue
            possible.append(opening)
            start, end = opening.start_m + margin, opening.end_m - margin
            if start < end:
                assured.append((start, end))
                if start < observed_lower and observed_upper < end:
                    unique_opening = opening

        policy = "restricted"
        if possible:
            policy = (
                "permitted"
                if _interval_covers(assured, observed_lower, observed_upper)
                else "ambiguous"
            )
        opening = unique_opening if policy == "permitted" and len(possible) == 1 else None
        # Use fixed bins for a given geometry revision. Measurements spanning a bin boundary
        # are useful for the whole access, but would contaminate a specific spatial bin.
        bin_width = max(1.0, 4 * self.drawing_tolerance_m)
        location_bin = None
        if policy != "ambiguous" and lower >= 0 and upper <= length:
            if math.floor(lower / bin_width) == math.floor(upper / bin_width):
                location_bin = f"{segment_index}:{math.floor(lower / bin_width)}"
        if opening:
            location_bin = f"opening:{opening.id}"
        return {
            "policy": policy,
            "opening_id": opening.id if opening else None,
            "opening_name": opening.name if opening else None,
            "near_opening_id": possible[0].id
            if policy == "ambiguous" and len(possible) == 1
            else None,
            "access_id": self.id,
            "location_bin": location_bin,
        }


def _read_point(raw) -> BarrierPoint:
    if not isinstance(raw, dict):
        raise ValueError("Missing barrier coordinate")
    # Legacy composition points may include elevation. Crossings use the mapped horizontal plane.
    return BarrierPoint(x=raw.get("x"), z=raw.get("z"))


def _read_openings(raw, length: float) -> list[BarrierOpening]:
    if not isinstance(raw, list) or len(raw) > MAX_OPENINGS:
        raise ValueError("Invalid wall opening list")
    result = []
    for index, opening in enumerate(raw):
        if not isinstance(opening, dict) or opening.get("kind") not in (
            "door",
            "window",
            "opening",
        ):
            raise ValueError("Unrecognized opening on a wall")
        if opening["kind"] != "door":
            continue
        center, width = opening.get("center_m"), opening.get("width_m")
        if any(
            type(value) not in (float, int) or not math.isfinite(value) for value in (center, width)
        ):
            raise ValueError("An authorized opening needs a finite position and width")
        if width <= 0:
            raise ValueError("An authorized opening needs a positive width")
        # Shared with the structural editor's resolveWallOpenings.
        width = min(length, max(0.25, width))
        center = min(length - width / 2, max(width / 2, center))
        result.append(
            BarrierOpening(
                id=opening.get("id") or f"opening-{index + 1}",
                name=opening.get("name") or "",
                kind="gate" if opening.get("passage_kind") == "gate" else "door",
                start_m=max(0.0, center - width / 2),
                end_m=min(length, center + width / 2),
                drawing_tolerance_m=opening.get("drawing_tolerance_m"),
            )
        )
    return result


def _resolve_barrier(composition_id: str, element: CompositionElement) -> Barrier:
    props = element.props
    openings = []
    if element.type == WALL_TYPE:
        vertices = [_read_point(props.get("a")), _read_point(props.get("b"))]
        openings = _read_openings(props.get("openings", []), vertices[0].distance(vertices[1]))
    else:
        raw = props.get("vertices")
        if not isinstance(raw, list) or not 2 <= len(raw) <= MAX_VERTICES:
            raise ValueError("Invalid boundary vertex list")
        vertices = []
        for item in raw:
            point = _read_point(item)
            if not vertices or point != vertices[-1]:
                vertices.append(point)
    tolerance = props.get("drawing_tolerance_m")
    return Barrier(
        composition_id=composition_id,
        id=element.id,
        name=element.name,
        kind="wall" if element.type == WALL_TYPE else "boundary",
        vertices=tuple(vertices),
        openings=tuple(openings),
        drawing_tolerance_m=DEFAULT_DRAWING_TOLERANCE_M if tolerance is None else tolerance,
    )


def resolve_barriers(
    composition: Composition | None, element_ids=()
) -> tuple[list[Barrier], list[str]]:
    """An empty selection follows automatic barriers. Missing explicit IDs never broaden it."""
    if composition is None:
        return [], ["composition_unavailable"]
    selected = set(element_ids)
    found = set()
    barriers = []
    diagnostics = []
    seen = set()
    duplicates = set()
    for element in composition.elements:
        if element.id in seen:
            duplicates.add(element.id)
        seen.add(element.id)
    for element in composition.elements:
        if element.type not in BARRIER_TYPES or (selected and element.id not in selected):
            continue
        found.add(element.id)
        if element.id in duplicates:
            diagnostics.append(f"duplicate_barrier:{element.id}")
            continue
        automatic = element.props.get("crossing_automatic", True)
        if not isinstance(automatic, bool):
            diagnostics.append(f"invalid_barrier:{element.id}")
            continue
        if not selected and not automatic:
            continue
        try:
            barriers.append(_resolve_barrier(composition.id, element))
        except (ValidationError, ValueError, OverflowError):
            diagnostics.append(f"invalid_barrier:{element.id}")
    diagnostics.extend(f"missing_barrier:{identifier}" for identifier in sorted(selected - found))
    return barriers, sorted(set(diagnostics))
