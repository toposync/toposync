from __future__ import annotations

import math
from typing import Any, Literal

from pydantic import BaseModel, ConfigDict, Field, field_validator, model_validator


VisionDetectEmitMode = Literal["annotate", "events", "filter"]
VisionTrackWorldAnchorMode = Literal["auto", "always", "never"]

_VISUAL_WEIGHTS = {"sharpness": 0.50, "exposure": 0.20, "stability": 0.30}
_OBJECT_WEIGHTS = {
    "sharpness": 0.35, "exposure": 0.15, "confidence": 0.15, "size": 0.20, "visibility": 0.15,
}


def selection_budget_ms(consumer_limit_ms: float) -> float:
    """Leave a small margin for transfer and scheduling before the next age check."""
    return consumer_limit_ms - min(50.0, consumer_limit_ms * 0.1)


class BestFrameConfig(BaseModel):
    model_config = ConfigDict(extra="forbid", allow_inf_nan=False)

    strategy: Literal["visual", "detections", "passage"] = "visual"
    policy: Literal["window", "improvement", "score_only"] | None = None
    input_artifact_name: str = Field(default="main", max_length=128)
    region: Literal["auto", "full"] = "auto"
    target_fps: float | None = Field(default=None, ge=0.5, le=60)
    maximum_age_ms: int | None = Field(default=None, ge=50, le=10_000)
    emit_first: bool | None = None
    minimum_improvement: float | None = Field(default=None, ge=0, le=1)
    weights: dict[str, float] | None = None

    @model_validator(mode="after")
    def _resolve_profile(self) -> BestFrameConfig:
        self.input_artifact_name = self.input_artifact_name.strip() or "main"
        visual = self.strategy == "visual"
        default_policy = "improvement" if self.strategy == "passage" else "window"
        if self.policy is None:
            self.policy = default_policy
        if self.policy not in (default_policy, "score_only"):
            raise ValueError(f"{self.strategy} requires {default_policy} or score_only")
        if not visual and self.region != "auto":
            raise ValueError("Object quality requires the object's bounding box")
        if self.policy == "window":
            self.target_fps = self.target_fps if self.target_fps is not None else 1.0
            self.maximum_age_ms = self.maximum_age_ms or (400 if visual else 1500)
            if self.emit_first is None:
                self.emit_first = visual
        elif any(v is not None for v in (self.target_fps, self.maximum_age_ms, self.emit_first)):
            raise ValueError("Only window selection accepts timing settings")
        if self.policy == "improvement":
            if self.minimum_improvement is None:
                self.minimum_improvement = 0.05
        elif self.minimum_improvement is not None:
            raise ValueError("Only improvement selection accepts minimum_improvement")

        defaults = _VISUAL_WEIGHTS if visual else _OBJECT_WEIGHTS
        weights = defaults if self.weights is None else self.weights
        if weights.keys() - defaults.keys() or any(w < 0 for w in weights.values()):
            raise ValueError("Use non-negative weights supported by the selected strategy")
        total = sum(weights.values())
        if not math.isfinite(total) or total <= 0:
            raise ValueError("Quality weights must have a finite, positive sum")
        # Explicit configurations can select one metric. Never silently add the remaining ones.
        scale = 1.0 if math.isclose(total, 1.0, rel_tol=1e-14) else total
        self.weights = {name: weights.get(name, 0.0) / scale for name in defaults}
        return self


class VisionSyntheticDetectionConfig(BaseModel):
    model_config = ConfigDict(extra="forbid")

    label: str = "person"
    label_id: int | None = 0
    score: float = Field(default=0.95, ge=0.0, le=1.0)
    bbox01: tuple[float, float, float, float] = (0.45, 0.25, 0.55, 0.85)

    @field_validator("label")
    @classmethod
    def _normalize_label(cls, value: str) -> str:
        label = str(value or "").strip().lower()
        if not label:
            raise ValueError("label is required")
        return label


class VisionSyntheticDetectionSourceConfig(BaseModel):
    model_config = ConfigDict(extra="forbid")

    stream_id: str = "camera:synthetic"
    camera_id: str = "synthetic-camera"
    camera_name: str = "Synthetic Camera"
    source_id: str = "synthetic"
    source_name: str = "Synthetic"
    model_id: str = "synthetic.detector"
    width: int = Field(default=1280, ge=8, le=8192)
    height: int = Field(default=720, ge=8, le=8192)
    frames: int = Field(default=8, ge=1, le=10_000)
    interval_seconds: float = Field(default=0.05, ge=0.0, le=60.0)
    close_on_last_frame: bool = False
    detections: list[VisionSyntheticDetectionConfig] = Field(
        default_factory=lambda: [VisionSyntheticDetectionConfig()]
    )

    @field_validator(
        "stream_id", "camera_id", "camera_name", "source_id", "source_name", "model_id"
    )
    @classmethod
    def _trim_strings(cls, value: str) -> str:
        return str(value or "").strip()

    @field_validator("detections")
    @classmethod
    def _require_detection(
        cls, value: list[VisionSyntheticDetectionConfig]
    ) -> list[VisionSyntheticDetectionConfig]:
        if not value:
            raise ValueError("detections must contain at least one item")
        return value


class VisionDetectConfig(BaseModel):
    model_config = ConfigDict(extra="forbid")

    model_id: str = ""
    emit_mode: VisionDetectEmitMode = Field(
        default="events",
        description=(
            "'events' emits finite OPEN/CLOSE packets per detection. 'filter' keeps only "
            "source packets where detections were found. 'annotate' always passes the source "
            "frame through with detection payload attached. Use vision.track for temporal "
            "identity and long-lived per-object lifecycle semantics."
        ),
    )
    categories: list[str] = Field(default_factory=list)
    confidence_threshold: float = Field(default=0.4, ge=0.0, le=1.0)
    iou_threshold: float = Field(default=0.6, ge=0.0, le=1.0)
    max_objects_per_frame: int = Field(default=32, ge=1, le=512)
    inference_interval_seconds: float = Field(default=0.0, ge=0.0, le=60.0)
    input_artifact_name: str = ""
    use_image_region: bool = False
    refine_below_confidence: float = Field(
        default=0.0, ge=0.0, le=1.0,
        description="Recheck accepted detections below this score in one overlapping quadrant. Zero disables it.",
    )

    require_refinement_for: list[str] = Field(
        default_factory=list,
        description="Only recheck these labels and withhold their weak detections unless confirmed. "
                    "An empty list keeps best-effort rechecking for all labels.",
    )

    @field_validator("model_id", "input_artifact_name")
    @classmethod
    def _trim_strings(cls, value: str) -> str:
        return str(value or "").strip()

    @field_validator("emit_mode", mode="before")
    @classmethod
    def _normalize_emit_mode(cls, value: Any) -> str:
        if value is None:
            return "events"
        mode = str(value or "").strip().lower()
        if mode in {"annotate", "passthrough", "pass_through", "pass-through"}:
            return "annotate"
        if mode in {"filter", "filters", "filter_frames", "filter-frames", "filtered"}:
            return "filter"
        if mode in {"events", "event"}:
            return "events"
        raise ValueError("emit_mode must be one of: events, filter, annotate")

    @field_validator("categories", "require_refinement_for")
    @classmethod
    def _normalize_categories(cls, value: list[str]) -> list[str]:
        out: list[str] = []
        seen: set[str] = set()
        for raw in value:
            category = str(raw or "").strip().lower()
            if not category or category in seen:
                continue
            out.append(category)
            seen.add(category)
        return out


class VisionClassifyImageConfig(BaseModel):
    model_config = ConfigDict(extra="forbid")

    model_id: str = ""
    top_k: int = Field(default=5, ge=1, le=64)
    input_artifact_name: str = ""

    @field_validator("model_id", "input_artifact_name")
    @classmethod
    def _trim_strings(cls, value: str) -> str:
        return str(value or "").strip()


class VisionCropObjectsConfig(BaseModel):
    model_config = ConfigDict(extra="forbid")

    input_artifact_name: str = ""
    output_artifact_name: str = "main"
    bbox_field: str = "subject.bbox01"
    fallback_to_detections: bool = True
    missing_policy: Literal["drop", "pass_through"] = "drop"
    preserve_scene: bool = False
    padding_ratio: float = Field(default=0.08, ge=0.0, le=1.0)
    min_crop_size_px: int = Field(default=8, ge=1, le=4096)
    crop_close_frames: bool = False
    use_segmentation: bool = False

    @field_validator("input_artifact_name", "bbox_field")
    @classmethod
    def _trim_optional_strings(cls, value: str) -> str:
        return str(value or "").strip()

    @field_validator("output_artifact_name")
    @classmethod
    def _validate_output_artifact_name(cls, value: str) -> str:
        name = str(value or "").strip()
        if not name:
            raise ValueError("output_artifact_name is required")
        return name


class VisionTrackConfig(BaseModel):
    model_config = ConfigDict(extra="forbid")

    tracker_id: str = "byte_world"
    open_confidence_threshold: float = Field(default=0.50, ge=0.0, le=1.0)
    continue_confidence_threshold: float = Field(default=0.25, ge=0.0, le=1.0)
    close_after_seconds: float = Field(default=10.0, ge=0.05, le=300.0)
    stitch_gap_seconds: float = Field(
        default=30.0, ge=0.05, le=3600.0,
        description="Maximum gap for associating fragments of an open event. Closed events never reopen.",
    )
    pause_when_gate_closed: bool = True
    max_paused_seconds: float = Field(
        default=900.0,
        ge=0.0,
        le=86_400.0,
        description="Failsafe: if the motion gate stays closed for too long, close all tracks. Set 0 to disable.",
    )
    default_interval_seconds: float = Field(default=0.2, ge=0.0, le=120.0)
    category_intervals_seconds: dict[str, float] = Field(default_factory=dict)
    motion_reference: Literal["off", "world", "image"] = "off"
    use_world_anchor: VisionTrackWorldAnchorMode = "auto"
    world_match_distance_meters: float = Field(default=3.0, ge=0.0, le=1000.0)
    same_event_iou_threshold: float = Field(default=0.05, ge=0.0, le=1.0)
    same_event_center_distance: float = Field(
        default=0.18,
        ge=0.0,
        le=2.0,
        description="Normalized image-plane center distance allowed when stitching tracklets.",
    )
    same_event_requires_same_class: bool = Field(
        default=True,
        description="Split an event when its category changes, including an existing tracklet. "
        "When false, categories may change within an event; category filters still apply to every observation.",
    )
    event_id_prefix: str = "evt"

    @field_validator("tracker_id")
    @classmethod
    def _normalize_tracker_id(cls, value: str) -> str:
        tracker_id = str(value or "").strip().lower()
        if not tracker_id:
            return "byte_world"
        return tracker_id

    @field_validator("use_world_anchor", mode="before")
    @classmethod
    def _normalize_world_anchor_mode(cls, value: Any) -> str:
        mode = str(value or "").strip().lower()
        if not mode:
            return "auto"
        if mode in {"auto", "always", "never"}:
            return mode
        raise ValueError("use_world_anchor must be one of: auto, always, never")

    @model_validator(mode="after")
    def _validate_tracking_thresholds(self) -> "VisionTrackConfig":
        if float(self.continue_confidence_threshold) > float(self.open_confidence_threshold):
            raise ValueError("continue_confidence_threshold must be <= open_confidence_threshold")
        if float(self.stitch_gap_seconds) < float(self.close_after_seconds):
            raise ValueError("stitch_gap_seconds must be >= close_after_seconds")
        return self

    @field_validator("event_id_prefix")
    @classmethod
    def _normalize_event_id_prefix(cls, value: str) -> str:
        prefix = str(value or "").strip().lower()
        if not prefix:
            return "evt"
        return prefix

    @field_validator("category_intervals_seconds")
    @classmethod
    def _normalize_category_intervals(cls, value: dict[str, float]) -> dict[str, float]:
        out: dict[str, float] = {}
        for category_raw, seconds_raw in dict(value or {}).items():
            category = str(category_raw or "").strip().lower()
            if not category:
                continue
            seconds = float(seconds_raw)
            if not math.isfinite(seconds) or seconds < 0.0:
                raise ValueError("Category interval must be a finite number >= 0")
            out[category] = seconds
        return out


VisionGroupEventsMode = Literal["session", "proximity", "disabled"]
VisionGroupEventsWorldAnchorMode = Literal["auto", "always", "never"]
VisionGroupEventsSummaryStyle = Literal["qualitative"]


class VisionGroupEventsConfig(BaseModel):
    model_config = ConfigDict(extra="forbid")

    mode: VisionGroupEventsMode = "session"
    minimum_members: int = Field(default=1, ge=1, le=128)
    join_window_seconds: float | None = Field(default=None, gt=0, le=3600)
    member_identity_path: str = Field(default="subject.id", min_length=1, max_length=256)
    categories: list[str] = Field(
        default_factory=list,
        description="Eligible subject categories. Empty means every category.",
    )
    idle_timeout_seconds: float = Field(default=30.0, ge=1.0, le=3600.0)
    update_interval_seconds: float = Field(default=5.0, ge=0.0, le=300.0)
    use_world_anchor: VisionGroupEventsWorldAnchorMode = "auto"
    group_distance_meters: float = Field(default=10.0, ge=0.0, le=1000.0)
    image_center_distance: float = Field(
        default=0.25,
        ge=0.0,
        le=2.0,
        description="Normalized image-plane center distance used when world anchors are unavailable.",
    )
    include_stationary_members: bool = False
    bbox_padding_ratio: float = Field(default=0.08, ge=0.0, le=1.0)
    max_crop_area_ratio: float = Field(default=0.75, ge=0.01, le=1.0)
    summary_style: VisionGroupEventsSummaryStyle = "qualitative"
    group_event_id_prefix: str = "grp"

    @field_validator("mode", mode="before")
    @classmethod
    def _normalize_mode(cls, value: Any) -> str:
        mode = str(value or "").strip().lower()
        if not mode:
            return "session"
        if mode in {"session", "proximity", "disabled"}:
            return mode
        raise ValueError("mode must be one of: session, proximity, disabled")

    @field_validator("use_world_anchor", mode="before")
    @classmethod
    def _normalize_world_anchor_mode(cls, value: Any) -> str:
        mode = str(value or "").strip().lower()
        if not mode:
            return "auto"
        if mode in {"auto", "always", "never"}:
            return mode
        raise ValueError("use_world_anchor must be one of: auto, always, never")

    @field_validator("categories")
    @classmethod
    def _normalize_categories(cls, value: list[str]) -> list[str]:
        out: list[str] = []
        seen: set[str] = set()
        for raw in value:
            category = str(raw or "").strip().lower()
            if not category or category in seen:
                continue
            out.append(category)
            seen.add(category)
        return out

    @field_validator("group_event_id_prefix")
    @classmethod
    def _normalize_group_event_id_prefix(cls, value: str) -> str:
        prefix = str(value or "").strip().lower()
        if not prefix:
            return "grp"
        return prefix


class VisionSpatialRelationEventConfig(BaseModel):
    model_config = ConfigDict(extra="forbid")

    required_categories: dict[str, list[str]] = Field(
        default_factory=lambda: {
            "person": ["person"],
            "vehicle": ["car", "truck", "bus", "motorcycle"],
        },
        description=(
            "Exactly two named category groups. A relation requires at least one active member "
            "from each group."
        ),
    )
    enter_distance_meters: float = Field(default=3.0, gt=0.0, le=1000.0)
    exit_distance_meters: float = Field(default=4.0, gt=0.0, le=1000.0)
    minimum_world_anchor_confidence: float = Field(
        default=0.70,
        ge=0.0,
        le=1.0,
        description=(
            "Minimum confidence required on both world anchors before world-space distance is "
            "used. Confidence-free anchors also qualify when both carry ready panorama "
            "geometry from the same reference and revision. Otherwise image-space distance is used."
        ),
    )
    enter_image_center_distance: float = Field(default=0.20, gt=0.0, le=2.0)
    exit_image_center_distance: float = Field(default=0.28, gt=0.0, le=2.0)
    dwell_seconds: float = Field(default=4.0, ge=0.0, le=3600.0)
    close_grace_seconds: float = Field(default=6.0, ge=0.0, le=3600.0)
    stale_timeout_seconds: float = Field(default=15.0, gt=0.0, le=3600.0)
    update_interval_seconds: float = Field(default=1.0, ge=0.0, le=300.0)
    visit_window_seconds: float = Field(default=300.0, gt=0.0, le=86400.0)
    event_id_prefix: str = "rel"

    @field_validator("required_categories")
    @classmethod
    def _normalize_required_categories(cls, value: dict[str, list[str]]) -> dict[str, list[str]]:
        out: dict[str, list[str]] = {}
        seen_categories: set[str] = set()
        for role_raw, categories_raw in dict(value or {}).items():
            role = str(role_raw or "").strip().lower()
            if not role:
                raise ValueError("required_categories keys must be non-empty")
            categories: list[str] = []
            for category_raw in list(categories_raw or []):
                category = str(category_raw or "").strip().lower()
                if not category or category in categories:
                    continue
                if category in seen_categories:
                    raise ValueError("required_categories groups must not overlap")
                categories.append(category)
                seen_categories.add(category)
            if not categories:
                raise ValueError("required_categories groups must contain at least one category")
            out[role] = categories
        if len(out) != 2:
            raise ValueError("required_categories must contain exactly two groups")
        return out

    @field_validator("event_id_prefix")
    @classmethod
    def _normalize_relation_event_id_prefix(cls, value: str) -> str:
        return str(value or "").strip().lower() or "rel"

    @model_validator(mode="after")
    def _validate_relation_constraints(self) -> "VisionSpatialRelationEventConfig":
        if float(self.exit_distance_meters) < float(self.enter_distance_meters):
            raise ValueError("exit_distance_meters must be >= enter_distance_meters")
        if float(self.exit_image_center_distance) < float(self.enter_image_center_distance):
            raise ValueError("exit_image_center_distance must be >= enter_image_center_distance")
        if float(self.dwell_seconds) >= float(self.stale_timeout_seconds):
            raise ValueError("dwell_seconds must be lower than stale_timeout_seconds")
        if float(self.close_grace_seconds) > float(self.stale_timeout_seconds):
            raise ValueError("close_grace_seconds must be <= stale_timeout_seconds")
        return self


class VisionSegmentInstancesConfig(BaseModel):
    model_config = ConfigDict(extra="forbid")

    model_id: str = ""
    categories: list[str] = Field(default_factory=list)
    input_artifact_name: str = ""
    attach_mask_artifacts: bool = True
    attach_polygons: bool = False
    max_instances_per_frame: int = Field(default=16, ge=1, le=512)

    @field_validator("model_id", "input_artifact_name")
    @classmethod
    def _trim_strings(cls, value: str) -> str:
        return str(value or "").strip()

    @field_validator("categories")
    @classmethod
    def _normalize_categories(cls, value: list[str]) -> list[str]:
        out: list[str] = []
        seen: set[str] = set()
        for raw in value:
            category = str(raw or "").strip().lower()
            if not category or category in seen:
                continue
            out.append(category)
            seen.add(category)
        return out


class VisionPoseEstimateConfig(BaseModel):
    model_config = ConfigDict(extra="forbid")

    model_id: str = ""
    input_artifact_name: str = ""
    estimate_hands: bool = False
    max_poses_per_frame: int = Field(default=16, ge=1, le=512)

    @field_validator("model_id", "input_artifact_name")
    @classmethod
    def _trim_strings(cls, value: str) -> str:
        return str(value or "").strip()
