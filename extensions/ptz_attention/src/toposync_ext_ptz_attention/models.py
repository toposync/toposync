from __future__ import annotations

import math
import json
import re
import uuid
from typing import Annotated, Any, Literal

from pydantic import BaseModel, ConfigDict, Field, field_validator, model_serializer, model_validator

from toposync.runtime.notifications.occurrences import Identifier

from .route_capture import OriginalCapture


AttentionMode = Literal["disabled", "shadow", "live_preset", "live_panorama", "paused"]
ResumableMode = Literal["disabled", "shadow", "live_preset", "live_panorama"]
IntentLifecycle = Literal["open", "update", "close"]
ControllerState = Literal[
    "IDLE",
    "CANDIDATE",
    "ACQUIRING",
    "FOLLOWING",
    "FOCUSED",
    "GRACE",
    "RETURNING",
    "MANUAL_OVERRIDE",
    "FAULT",
]

_PROFILE_ID_RE = re.compile(r"^[a-z][a-z0-9_-]{1,63}$")
_PACKET_PATH_RE = re.compile(r"^(payload|metadata)(?:\.[A-Za-z_][A-Za-z0-9_]*)+$")


def simple_region(region: list[WorldAnchor]) -> bool:
    """Keep preset profiles usable while Cameras is being upgraded."""
    try:
        from toposync_ext_cameras.processing.regions import simple_region as validate_region
    except ModuleNotFoundError as error:
        if error.name != "toposync_ext_cameras.processing.regions":
            raise
        raise ValueError("camera_region_validation_unavailable") from error
    return validate_region(region)


def operator_profile_id(camera_id: str) -> str:
    """Stable internal profile identity for the pipeline PTZ operator."""
    return f"operator_{uuid.uuid5(uuid.NAMESPACE_URL, str(camera_id or '').strip()).hex[:24]}"


class StrictModel(BaseModel):
    model_config = ConfigDict(extra="forbid")


class WorldAnchor(StrictModel):
    x: float
    z: float
    y: float | None = None

    @field_validator("x", "y", "z")
    @classmethod
    def _finite_coordinate(cls, value: float | None) -> float | None:
        if value is None:
            return None
        parsed = float(value)
        if not math.isfinite(parsed):
            raise ValueError("world coordinates must be finite")
        return parsed


class WorldEnvelope(StrictModel):
    center: WorldAnchor
    radius_meters: float = Field(default=0.0, ge=0.0)
    member_count: int | None = Field(default=None, ge=1)

    @field_validator("radius_meters")
    @classmethod
    def _finite_radius(cls, value: float) -> float:
        parsed = float(value)
        if not math.isfinite(parsed):
            raise ValueError("radius_meters must be finite")
        return parsed


OPTICAL_COMMANDS_PER_LEG = 4


class OpticalPointBinding(StrictModel):
    """A revision in Cameras owns the authorized regions, guard and lens qualification."""
    binding_id: str = Field(min_length=1, max_length=200, pattern=r"^[a-zA-Z0-9_-]+$")
    revision: int = Field(strict=True, ge=1)
    zoom_source_id: str = Field(min_length=1, max_length=200, pattern=r"^\S+$")


class OpticalObservation(StrictModel):
    observation_id: str = Field(min_length=1, max_length=200, pattern=r"^[a-zA-Z0-9_-]+$")
    area_id: str = Field(min_length=1, max_length=200, pattern=r"^\S+$")
    occupancy_id: str = Field(min_length=1, max_length=128, pattern=r"^\S+$")
    subject_id: str = Field(min_length=1, max_length=200, pattern=r"^\S+$")
    subject_category: Literal["person", "car"]
    published_at: float = Field(strict=True, gt=0, allow_inf_nan=False)


class AttentionTarget(StrictModel):
    optical_observation: OpticalObservation | None = None
    world_envelope: WorldEnvelope | None = None
    world_anchor: WorldAnchor | None = None
    bbox01: tuple[float, float, float, float] | None = None

    @field_validator("bbox01")
    @classmethod
    def _valid_bbox(
        cls, value: tuple[float, float, float, float] | None
    ) -> tuple[float, float, float, float] | None:
        if value is None:
            return None
        x1, y1, x2, y2 = (float(item) for item in value)
        if not all(math.isfinite(item) for item in (x1, y1, x2, y2)):
            raise ValueError("bbox01 values must be finite")
        if not all(0.0 <= item <= 1.0 for item in (x1, y1, x2, y2)):
            raise ValueError("bbox01 values must be between 0 and 1")
        if x2 <= x1 or y2 <= y1:
            raise ValueError("bbox01 must have positive width and height")
        return (x1, y1, x2, y2)

    @model_validator(mode="after")
    def _one_shape(self) -> "AttentionTarget":
        present = sum(
            value is not None for value in (self.world_envelope, self.world_anchor, self.bbox01, self.optical_observation)
        )
        if present != 1:
            raise ValueError(
                "target requires exactly one of world_envelope, world_anchor, bbox01, or optical_observation"
            )
        return self

    def service_payload(self) -> dict[str, Any]:
        return self.model_dump(mode="json", exclude_none=True)


class RouteBinding(StrictModel):
    job_id: str = Field(min_length=1, max_length=200, pattern=r"^\S+$")
    route_id: str = Field(min_length=1, max_length=200, pattern=r"^\S+$")
    route_revision: int = Field(strict=True, ge=1)


class EventPolicy(StrictModel):
    event_type: str
    enabled: bool = True
    priority: int = Field(default=0, ge=-1000, le=1000)
    preferred_view_id: str = ""
    route: RouteBinding | None = None

    @field_validator("event_type", "preferred_view_id", mode="before")
    @classmethod
    def _trim_text(cls, value: Any) -> str:
        return str(value or "").strip()

    @field_validator("event_type")
    @classmethod
    def _required_event_type(cls, value: str) -> str:
        if not value:
            raise ValueError("event_type is required")
        return value


class CampaignCommandBudget(StrictModel):
    maximum_commands: int = Field(strict=True, ge=2, le=4096)
    return_commands_reserved: int = Field(strict=True, ge=1)

    @model_validator(mode="after")
    def _reserve(self) -> "CampaignCommandBudget":
        if self.return_commands_reserved >= self.maximum_commands:
            raise ValueError("return reserve must be smaller than the campaign command limit")
        return self


class EventFocusConfig(StrictModel):
    """Opt in to holding a fixed point for the lifetime of an event."""

    direct_area_ids: list[str] = Field(default_factory=list, max_length=64,
        description="Use live panorama pointing inside these confirmed areas, with a preset return.")

    @field_validator("direct_area_ids")
    @classmethod
    def _direct_areas(cls, values):
        if len(set(values)) != len(values) or any(not value.strip() or len(value) > 64 for value in values):
            raise ValueError("Expected distinct visual area identifiers")
        return values

    min_redirect_seconds: float = Field(default=10.0, strict=True, ge=0, le=3600, allow_inf_nan=False)


class AttentionProfile(StrictModel):
    optical_point: OpticalPointBinding | None = None
    event_focus: EventFocusConfig | None = None
    id: str
    name: str
    mode: AttentionMode = "disabled"
    resume_mode: ResumableMode | None = None
    campaign_ends_at: float | None = Field(default=None, gt=0, le=253402300799)
    campaign_command_budget: CampaignCommandBudget | None = None
    camera_id: str
    source_id: str = ""
    ptz_device_id: str
    operator_managed: bool = False
    same_head_observer_acknowledged: bool = False
    composition_id: str = ""
    panorama_element_id: str = ""
    home_target: WorldAnchor | None = None
    attention_region: list[WorldAnchor] = Field(default_factory=list, max_length=64)
    home_view_id: str = ""
    eligible_view_ids: list[str] = Field(default_factory=list)
    event_policies: list[EventPolicy] = Field(default_factory=list)
    equal_priority_policy: Literal["keep_current", "newest_confirmed"] = "newest_confirmed"
    candidate_confirm_seconds: float = Field(default=0.5, ge=0.0, le=60.0)
    min_focus_seconds: float = Field(default=10.0, ge=0.0, le=3600.0)
    max_focus_seconds: float = Field(default=120.0, gt=0.0, le=7200.0)
    close_grace_seconds: float = Field(default=5.0, ge=0.0, le=3600.0)
    border_grace_seconds: float = Field(default=3.0, ge=0.0, le=3600.0)
    interior_grace_seconds: float = Field(default=12.0, ge=0.0, le=3600.0)
    cooldown_seconds: float = Field(default=10.0, ge=0.0, le=3600.0)
    stale_timeout_seconds: float = Field(default=12.0, ge=0.5, le=3600.0)
    settle_timeout_seconds: float = Field(default=8.0, ge=0.5, le=120.0)
    lease_ttl_seconds: float = Field(default=15.0, ge=3.0, le=300.0)
    max_movements_per_minute: int = Field(default=6, ge=1, le=120)
    minimum_target_confidence: float = Field(default=0.0, ge=0.0, le=1.0)
    follow_view_updates: bool = False
    follow_interval_seconds: float = Field(default=0.5, ge=0.2, le=60.0)
    follow_observation_timeout_seconds: float = Field(default=2.0, ge=0.5, le=5.0)

    @model_serializer(mode="wrap")
    def _serialize_profile(self, handler):
        # Older versions reject unknown fields, including a null event_focus.
        payload = handler(self)
        if self.event_focus is None:
            payload.pop("event_focus", None)
        elif payload.get("event_focus") and not self.event_focus.direct_area_ids:
            payload["event_focus"].pop("direct_area_ids", None)
        return payload

    @field_validator("campaign_ends_at", mode="before")
    @classmethod
    def _campaign_end(cls, value: Any) -> float | None:
        if value is None:
            return None
        if isinstance(value, bool):
            raise ValueError("campaign_ends_at must be a finite positive timestamp")
        parsed = float(value)
        if not math.isfinite(parsed) or parsed <= 0:
            raise ValueError("campaign_ends_at must be a finite positive timestamp")
        return parsed

    @field_validator(
        "id",
        "name",
        "camera_id",
        "source_id",
        "ptz_device_id",
        "composition_id",
        "panorama_element_id",
        "home_view_id",
        mode="before",
    )
    @classmethod
    def _trim_text(cls, value: Any) -> str:
        return str(value or "").strip()

    @field_validator("id")
    @classmethod
    def _valid_id(cls, value: str) -> str:
        if not _PROFILE_ID_RE.match(value):
            raise ValueError("id must match ^[a-z][a-z0-9_-]{1,63}$")
        return value

    @field_validator("name", "camera_id", "ptz_device_id")
    @classmethod
    def _required_text(cls, value: str) -> str:
        if not value:
            raise ValueError("field is required")
        return value

    @field_validator("eligible_view_ids", mode="before")
    @classmethod
    def _view_ids(cls, value: Any) -> list[str]:
        raw = [value] if isinstance(value, str) else value if isinstance(value, list) else []
        result: list[str] = []
        seen: set[str] = set()
        for item in raw:
            text = str(item or "").strip()
            if not text or text in seen:
                continue
            seen.add(text)
            result.append(text)
        return result

    @property
    def uses_attention_routes(self) -> bool:
        return any(policy.route is not None for policy in self.event_policies)

    @property
    def requires_round_trip(self) -> bool:
        return self.optical_point is not None or self.uses_attention_routes

    @model_validator(mode="after")
    def _mode_contract(self) -> "AttentionProfile":
        effective_mode = self.resume_mode if self.mode == "paused" else self.mode
        if self.event_focus is not None and self.optical_point is None:
            raise ValueError("event_focus requires an optical point profile")
        if self.optical_point:
            if (not self.source_id or self.source_id == self.optical_point.zoom_source_id
                    or self.uses_attention_routes or self.operator_managed or self.follow_view_updates
                    or self.composition_id or self.panorama_element_id or self.home_target or self.attention_region
                    or self.home_view_id or self.eligible_view_ids or any(p.preferred_view_id for p in self.event_policies)
                    or effective_mode not in {"disabled", "shadow", "live_panorama"}
                    or not self.same_head_observer_acknowledged or self.equal_priority_policy != "keep_current"):
                raise ValueError("optical point requires distinct sources on one acknowledged head and a fixed subject")
            if (self.campaign_command_budget and
                    self.campaign_command_budget.return_commands_reserved < OPTICAL_COMMANDS_PER_LEG):
                raise ValueError("optical point requires enough commands reserved for the return")
        if self.uses_attention_routes:
            if (not self.panorama_element_id or self.operator_managed or self.follow_view_updates
                    or effective_mode not in {"shadow", "live_panorama"}
                    or not self.same_head_observer_acknowledged or self.equal_priority_policy != "keep_current"):
                raise ValueError("attention routes require a fixed panoramic profile with same-head acknowledgement and keep_current")
            if any(policy.enabled and policy.route is None for policy in self.event_policies):
                raise ValueError("every enabled event policy requires an approved route")
        if self.campaign_command_budget is not None and (
            self.campaign_ends_at is None or not (self.panorama_element_id or self.optical_point)
        ):
            raise ValueError("campaign command budget requires a deadline and panoramic navigation")
        if self.panorama_element_id:
            if not self.source_id or not self.composition_id or self.home_target is None:
                raise ValueError("panorama attention requires source, composition and home target")
            if self.home_view_id or self.eligible_view_ids or any(policy.preferred_view_id for policy in self.event_policies):
                raise ValueError("panorama attention cannot use legacy view destinations")
            if effective_mode == "live_preset":
                raise ValueError("panorama attention requires live_panorama mode")
            if not simple_region(self.attention_region):
                raise ValueError("attention region must be a simple nondegenerate polygon")
            if len(self.attention_region) < 3 or not target_in_region(self.home_target, self.attention_region):
                raise ValueError("home target must be inside an explicit attention region")
        elif not self.optical_point and (effective_mode == "live_panorama" or self.home_target is not None or self.attention_region):
            raise ValueError("panorama_element_id is required for panoramic targets")
        if self.follow_view_updates and (
            effective_mode == "live_preset" or self.candidate_confirm_seconds <= 0
        ):
            raise ValueError("following views requires shadow or live_panorama mode and positive confirmation time")
        if self.ptz_device_id != self.camera_id:
            raise ValueError("ptz_device_id must equal camera_id")
        if self.mode == "paused" and self.resume_mode is None:
            raise ValueError("resume_mode is required when mode is paused")
        if self.mode != "paused" and self.resume_mode is not None:
            raise ValueError("resume_mode is only allowed when mode is paused")
        if effective_mode == "live_preset":
            if not self.source_id:
                raise ValueError("source_id is required in live_preset mode")
            if not self.composition_id:
                raise ValueError("composition_id is required in live_preset mode")
            if not self.operator_managed:
                if not self.home_view_id:
                    raise ValueError("home_view_id is required in live_preset mode")
                if not self.eligible_view_ids:
                    raise ValueError("eligible_view_ids is required in live_preset mode")
                if self.home_view_id not in self.eligible_view_ids:
                    raise ValueError("home_view_id must be included in eligible_view_ids")
                if not any(view_id != self.home_view_id for view_id in self.eligible_view_ids):
                    raise ValueError(
                        "live_preset requires an eligible event view distinct from home_view_id"
                    )
        event_types: set[str] = set()
        for policy in self.event_policies:
            if policy.event_type in event_types:
                raise ValueError(f"duplicate event policy: {policy.event_type}")
            event_types.add(policy.event_type)
            if policy.preferred_view_id and policy.preferred_view_id not in self.eligible_view_ids:
                raise ValueError(
                    f"event policy preferred_view_id is not eligible: {policy.preferred_view_id}"
                )
        if self.candidate_confirm_seconds >= self.stale_timeout_seconds:
            raise ValueError("candidate_confirm_seconds must be lower than stale_timeout_seconds")
        if self.max_focus_seconds <= self.min_focus_seconds:
            raise ValueError("max_focus_seconds must be greater than min_focus_seconds")
        return self


class PanoramaFraming(StrictModel):
    job_id: str = Field(min_length=1, max_length=200)
    revision: int = Field(strict=True, ge=1)
    composition_id: str = Field(min_length=1, max_length=200)
    source_artifact_id: str = Field(min_length=1, max_length=200)
    geometry_digest: str = Field(min_length=1, max_length=200)
    center_ray: tuple[float, float, float]
    corner_rays: tuple[tuple[float, float, float], tuple[float, float, float],
                       tuple[float, float, float], tuple[float, float, float]]

    @model_validator(mode="after")
    def _unit_directions(self):
        for ray in (self.center_ray, *self.corner_rays):
            if not all(math.isfinite(value) for value in ray) or abs(sum(value * value for value in ray) - 1) > 1e-6:
                raise ValueError("framing directions must be finite and normalized")
        return self


class FramingObservation(StrictModel):
    """Observed image extent, independent of a ground target or arrival proof."""

    camera_id: str = Field(min_length=1, max_length=200)
    source_id: str = Field(min_length=1, max_length=200)
    capture_instance: str = Field(min_length=1, max_length=128)
    generation: int = Field(strict=True, ge=0)
    sequence: int = Field(strict=True, ge=1)
    published_at: float = Field(gt=0, allow_inf_nan=False)
    source_width: int = Field(strict=True, ge=2)
    source_height: int = Field(strict=True, ge=2)
    bbox01: tuple[float, float, float, float]
    boundary_contact: bool = Field(strict=True)
    panorama: PanoramaFraming | None = None
    member_event_ids: tuple[str, ...] = ()

    @field_validator("member_event_ids")
    @classmethod
    def _members(cls, value):
        if len(set(value)) != len(value) or any(not item.strip() or len(item) > 512 for item in value):
            raise ValueError("framing members must have unique nonempty event identifiers")
        return value

    @field_validator("bbox01")
    @classmethod
    def _box(cls, value):
        return AttentionTarget._valid_bbox(value)


class GroupFramingEstimate(StrictModel):
    """Member history in one panorama, not a simultaneous image observation."""

    members: dict[str, FramingObservation] = Field(min_length=1)

    @model_validator(mode="after")
    def _member_reference(self):
        first = next(iter(self.members.values()))
        for name, member in self.members.items():
            if (not name.strip() or len(name) > 512 or member.panorama is None or member.member_event_ids
                    or first.panorama is None
                    or any(getattr(member, key) != getattr(first, key) for key in
                           ("camera_id", "source_id", "capture_instance", "generation", "source_width", "source_height"))
                    or member.panorama.model_dump(exclude={"center_ray", "corner_rays"})
                    != first.panorama.model_dump(exclude={"center_ray", "corner_rays"})):
                raise ValueError("group framing requires complete members in one optical reference")
        from toposync_ext_cameras.panorama_navigation import group_framing_rays
        group_framing_rays(self.model_dump(mode="json"))
        return self

    @property
    def oldest_published_at(self) -> float:
        return min(member.published_at for member in self.members.values())


class AttentionIntent(StrictModel):
    occupancy_id: str = Field(default="", max_length=128)
    original_capture: OriginalCapture | None = None
    subject_category: str = Field(default="", max_length=128)
    key: str
    event_id: str
    profile_id: str
    ptz_device_id: str
    event_type: str
    pipeline_name: str
    node_id: str
    lifecycle: IntentLifecycle
    priority: int = Field(default=0, ge=-1000, le=1000)
    hold_after_close_seconds: float | None = Field(default=None, ge=0.0, le=3600.0)
    close_cause: Literal["border", "interior", "unknown"] = "unknown"
    unobserved_seconds: float = Field(default=0.0, ge=0.0, allow_inf_nan=False)
    target: AttentionTarget | None = None
    preferred_view_id: str = ""
    event_at: float
    received_at: float
    capture_evidence: dict[str, Any] | None = None
    framing_observation: FramingObservation | None = None
    group_framing: GroupFramingEstimate | None = None
    group_member_event_ids: tuple[str, ...] | None = None
    target_member_event_id: str = Field(default="", max_length=512)
    event_evidence: dict[str, Any] = Field(default_factory=dict)

    @field_validator("event_evidence", mode="before")
    @classmethod
    def _bounded_event_evidence(cls, value):
        if not isinstance(value, dict):
            return {}
        try:
            evidence = {key: value[key] for key in (
                "member_decisions", "matched_member_event_ids", "matched_members", "distance_quality",
                "coordinate_space", "distance", "dwell_seconds", "stationary_event", "observer_camera_id")
                if key in value}
            for key in ("stopped_at", "expires_at", "observed_seconds"):
                number = value.get(key)
                if type(number) not in (int, float) or not math.isfinite(number):
                    continue
                if number > 0 or (number == 0 and key == "observed_seconds"):
                    evidence[key] = number
            revision = value.get("pipeline_revision")
            if isinstance(revision, str) and re.fullmatch(r"[0-9a-fA-F]{64}", revision):
                evidence["pipeline_revision"] = revision
                if value.get("parking_observation_lost") is True:
                    evidence["parking_observation_lost"] = True
            encoded = json.dumps(evidence, allow_nan=False)
            return json.loads(encoded) if len(encoded.encode()) <= 8192 else {}
        except (ValueError, TypeError, OverflowError, RecursionError):
            return {}

    @field_validator("group_member_event_ids")
    @classmethod
    def _group_members(cls, value):
        return FramingObservation._members(value) if value is not None else None

    @property
    def group_framing_complete(self) -> bool:
        expected = self.group_member_event_ids
        return expected is None or bool(expected and self.group_framing and self.target and self.target.world_envelope
            and set(self.group_framing.members) == set(expected)
            and self.target.world_envelope.member_count == len(expected))

    @field_validator(
        "key",
        "event_id",
        "profile_id",
        "ptz_device_id",
        "event_type",
        "pipeline_name",
        "node_id",
        "preferred_view_id",
        "target_member_event_id",
        mode="before",
    )
    @classmethod
    def _trim_intent_text(cls, value: Any) -> str:
        return str(value or "").strip()

    @field_validator("key", "event_id", "profile_id", "ptz_device_id", "event_type")
    @classmethod
    def _required_intent_text(cls, value: str) -> str:
        if not value:
            raise ValueError("field is required")
        return value

    @field_validator("event_at", "received_at")
    @classmethod
    def _finite_time(cls, value: float) -> float:
        parsed = float(value)
        if not math.isfinite(parsed) or parsed <= 0.0:
            raise ValueError("timestamp must be finite and positive")
        return parsed

    @model_validator(mode="after")
    def _open_target(self) -> "AttentionIntent":
        if self.lifecycle == "open" and self.target is None and self.group_member_event_ids is None:
            raise ValueError("target is required for open intents")
        return self


class PanoramaDestination(StrictModel):
    camera_id: str
    source_id: str
    composition_id: str
    element_id: str
    job_id: str
    revision: int = Field(strict=True, ge=1)
    ray: tuple[float, float, float]
    framing: FramingObservation | None = None
    group_framing: GroupFramingEstimate | None = None

    @field_validator("camera_id", "source_id", "composition_id", "element_id", "job_id")
    @classmethod
    def _identity(cls, value: str) -> str:
        if not value.strip():
            raise ValueError("panorama identity is required")
        return value.strip()

    @field_validator("ray")
    @classmethod
    def _ray(cls, value: tuple[float, float, float]) -> tuple[float, float, float]:
        if not all(math.isfinite(item) for item in value) or abs(sum(item * item for item in value) - 1) > 1e-6:
            raise ValueError("panorama ray must be finite and normalized")
        return value


class NormalizedPoint(StrictModel):
    x: float = Field(strict=True, ge=0, le=1, allow_inf_nan=False)
    y: float = Field(strict=True, ge=0, le=1, allow_inf_nan=False)


SourceArtifactId = Annotated[str, Field(min_length=1, max_length=128, pattern=r"^[A-Za-z0-9_-]+$")]
SourceArtifactRevision = Annotated[int, Field(strict=True, ge=1)]
GeometryDigest = Annotated[str, Field(min_length=1, max_length=128)]


class OpticalDestination(OpticalPointBinding):
    camera_id: str
    source_id: str
    observation_id: str = Field(min_length=1, max_length=200, pattern=r"^[a-zA-Z0-9_-]+$")
    plan_id: str = Field(min_length=1, max_length=200, pattern=r"^[a-zA-Z0-9_-]+$")
    expires_at: float = Field(strict=True, gt=0, allow_inf_nan=False)
    decision: Literal["move", "guard", "observe"]
    guard_coverage: float | None = Field(default=None, strict=True, ge=0, le=1, allow_inf_nan=False)
    target_coverage: float | None = Field(default=None, strict=True, ge=0, le=1, allow_inf_nan=False)
    panorama_point: NormalizedPoint | None = None
    source_artifact_id: SourceArtifactId | None = None
    source_artifact_revision: SourceArtifactRevision | None = None
    geometry_digest: GeometryDigest | None = None


class ResolvedTarget(StrictModel):
    optical_point: OpticalDestination | None = None
    route: RouteBinding | None = None
    outbound_seconds: float | None = Field(default=None, ge=0, lt=60, allow_inf_nan=False)
    view_id: str = ""
    preset_token: str = ""
    panorama: PanoramaDestination | None = None
    confidence: float = Field(default=0.0, ge=0.0, le=1.0)
    reason: str = ""
    eligible_view_ids: list[str] = Field(default_factory=list)

    @field_validator("view_id", "preset_token", "reason", mode="before")
    @classmethod
    def _trim_resolved_text(cls, value: Any) -> str:
        return str(value or "").strip()

    @model_validator(mode="after")
    def _destination(self) -> "ResolvedTarget":
        if (self.outbound_seconds is not None and self.outbound_seconds >= 9
                and not (self.optical_point and self.reason == "optical_direct_point")):
            raise ValueError("timed routes require an outbound duration below nine seconds")
        if self.optical_point is not None:
            if (self.route or self.panorama or self.view_id or self.preset_token or self.outbound_seconds is None
                    or (self.optical_point.decision == "move" and self.outbound_seconds <= 0)):
                raise ValueError("optical point needs one timed destination")
            return self
        if self.panorama is None and (not self.view_id or not self.preset_token):
            raise ValueError("resolved legacy destination requires view and preset")
        if self.panorama is not None and (self.view_id or self.preset_token):
            raise ValueError("panorama destination cannot carry a preset")
        return self

    @property
    def target_key(self) -> str:
        if self.optical_point:
            return self.optical_point.plan_id
        if self.panorama is None:
            return self.preset_token
        import json
        target = self.panorama.model_dump(mode="json", exclude={"framing", "group_framing"})
        if self.panorama.framing and self.panorama.framing.panorama:
            # Fixed-lens navigation aims at the center; extent-only changes refresh evidence.
            target["framing"] = self.panorama.framing.panorama.model_dump(mode="json", exclude={"corner_rays"})
        if self.panorama.group_framing:
            from toposync_ext_cameras.panorama_navigation import group_framing_rays
            group = self.panorama.group_framing.model_dump(mode="json")
            target["group_framing"] = {"members": sorted(group["members"]),
                "center_ray": group_framing_rays(group)[0].tolist()}
        return json.dumps(target, sort_keys=True, separators=(",", ":"), allow_nan=False)


class PtzAttentionRequestConfig(StrictModel):
    preview_follow_views: bool = False
    profile_id: str = ""
    camera_id: str = ""
    source_id: str = ""
    composition_id: str = ""
    priority: int = Field(default=0, ge=-1000, le=1000)
    hold_after_close_seconds: float | None = Field(default=None, ge=0.0, le=3600.0)
    hold_after_border_seconds: float | None = Field(default=None, ge=0.0, le=3600.0)
    hold_after_interior_seconds: float | None = Field(default=None, ge=0.0, le=3600.0)
    native_tracking_disabled_confirmed: bool = False
    event_type: str = ""
    event_type_field: str = "payload.event_type"
    event_id_field: str = "payload.event_id"
    world_envelope_field: str = "payload.world_envelope"
    world_anchor_field: str = "payload.world_anchor"
    bbox01_field: str = "payload.subject.bbox01"
    target_member_role: str = Field(default="", max_length=128)
    preferred_view_id_field: str = "payload.ptz_attention.preferred_view_id"

    @field_validator("profile_id", "camera_id", "source_id", "composition_id", mode="before")
    @classmethod
    def _profile_id(cls, value: Any) -> str:
        return str(value or "").strip()

    @field_validator("event_type", "target_member_role", mode="before")
    @classmethod
    def _event_type(cls, value: Any) -> str:
        return str(value or "").strip()

    @field_validator(
        "event_id_field",
        "event_type_field",
        "world_envelope_field",
        "world_anchor_field",
        "preferred_view_id_field",
        mode="before",
    )
    @classmethod
    def _packet_path(cls, value: Any) -> str:
        text = str(value or "").strip()
        if not _PACKET_PATH_RE.match(text):
            raise ValueError("packet field must be a dotted payload.* or metadata.* path")
        return text

    @model_validator(mode="after")
    def _event_type_source(self) -> "PtzAttentionRequestConfig":
        direct_fields = (self.camera_id, self.source_id, self.composition_id)
        if any(direct_fields) and not all(direct_fields):
            raise ValueError("camera_id, source_id and composition_id must be configured together")
        if not self.profile_id and not all(direct_fields):
            raise ValueError("camera_id, source_id and composition_id are required")
        if not self.event_type and not self.event_type_field:
            raise ValueError("event_type or event_type_field is required")
        return self


class DecisionRecord(StrictModel):
    seq: int
    id: str
    ptz_device_id: str
    profile_id: str
    event_key: str = ""
    pipeline_name: str = ""
    state: ControllerState
    action: str
    reason: str
    priority: int = 0
    preset_token: str = ""
    created_at: float
    details: dict[str, Any] = Field(default_factory=dict)

    def public_payload(self) -> dict[str, Any]:
        payload = self.model_dump(mode="json", exclude={"preset_token"})
        payload["reason"] = _public_reason(self.reason)
        return payload


class EventFocusStatus(StrictModel):
    """A marker tied to one observation and the exact panorama used to locate it."""

    occurrence_id: Identifier | None = Field(default=None, exclude=True)
    event_key: str = Field(min_length=1)
    event_id: str = Field(min_length=1)
    subject_id: str = Field(min_length=1, max_length=200)
    area_id: str = Field(min_length=1, max_length=200)
    camera_id: str = Field(min_length=1, max_length=200)
    source_id: str = Field(min_length=1, max_length=200)
    source_artifact_id: SourceArtifactId
    source_artifact_revision: SourceArtifactRevision
    geometry_digest: GeometryDigest
    panorama_point: NormalizedPoint
    observed_seconds: float = Field(strict=True, ge=0, allow_inf_nan=False)
    redirect_remaining_seconds: float = Field(strict=True, ge=0, allow_inf_nan=False)
    last_confirmed_at: float = Field(strict=True, gt=0, allow_inf_nan=False)
    reason: str
    stale: bool = Field(strict=True)


class DeviceStatus(StrictModel):
    event_focus: EventFocusStatus | None = None
    campaign_command_budget: dict[str, Any] | None = None
    campaign_expired: bool = False
    campaign_finishing: bool = False
    follow_view_updates: bool = False
    ptz_device_id: str
    profile_id: str
    state: ControllerState
    state_since: float
    active_event_key: str = ""
    active_preset_token: str = ""
    active_view_id: str = ""
    active_target: dict[str, Any] | None = None
    observed_framing: dict[str, Any] | None = None
    following_framing: dict[str, Any] | None = None
    estimated_group_framing: dict[str, Any] | None = None
    active_priority: int | None = None
    candidate_event_key: str = ""
    candidate_preset_token: str = ""
    candidate_view_id: str = ""
    pending_events: int = 0
    lease_id: str = ""
    fence: int | str | None = None
    focused_since: float | None = None
    grace_until: float | None = None
    cooldown_until: float | None = None
    last_heartbeat_at: float | None = None
    movements_last_minute: int = 0
    paused: bool = False
    fault: str = ""

    def public_payload(self, *, include_event_focus: bool = False) -> dict[str, Any]:
        payload = self.model_dump(
            mode="json",
            exclude={
                "event_focus",
                "lease_id",
                "fence",
                "active_preset_token",
                "candidate_preset_token",
            },
        )
        payload["lease_active"] = bool(self.lease_id)
        payload["fault"] = _public_reason(self.fault)
        if include_event_focus and self.event_focus is not None:
            payload["event_focus"] = self.event_focus.model_dump(mode="json")
            payload["event_focus"]["reason"] = _public_reason(self.event_focus.reason)
        return payload


def effective_mode(profile: AttentionProfile) -> ResumableMode:
    if profile.mode == "paused":
        return profile.resume_mode or "disabled"
    return profile.mode


def target_in_region(point: WorldAnchor, region: list[WorldAnchor], radius: float = 0) -> bool:
    """Require the complete event envelope inside the configured polygon."""
    inside = False
    for first, last in zip(region, region[1:] + region[:1]):
        dx, dz = last.x - first.x, last.z - first.z
        squared = dx * dx + dz * dz
        if squared == 0:
            return False
        along = max(0.0, min(1.0, ((point.x - first.x) * dx + (point.z - first.z) * dz) / squared))
        distance = math.hypot(point.x - first.x - along * dx, point.z - first.z - along * dz)
        if distance < radius or distance < 1e-9:
            return False
        if (first.z > point.z) != (last.z > point.z) and point.x < first.x + (point.z - first.z) * dx / dz:
            inside = not inside
    return inside


def _public_reason(value: str) -> str:
    return str(value or "").split(":", 1)[0].strip()
