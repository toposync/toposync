from __future__ import annotations

from toposync.runtime.pipelines.image_geometry import transformed_geometry

import asyncio
import base64
import hashlib
import hmac
import math
import struct
import time
from collections import deque
from copy import deepcopy
from dataclasses import dataclass, replace
from typing import Annotated, Any, Literal

from pydantic import BaseModel, ConfigDict, Field, field_validator, model_validator

from toposync.runtime.config_store import ConfigStore
from toposync.runtime.pipelines.execution import (
    PipelineRuntimeDependencies,
    TransformOperatorRuntime,
)
from toposync.runtime.pipelines.images import (
    MAIN_ARTIFACT_NAME,
    normalize_artifact_name,
    resolve_image_artifact_for_data,
)
from toposync.runtime.pipelines.operator_registry import (
    OperatorDiagnostic,
    OperatorRegistry,
    payload_path_hint,
)
from toposync.runtime.pipelines.packet_contract import (
    get_media_descriptor,
    get_source_descriptor,
    resolve_media_ts,
    resolve_frame_freshness,
    resolve_media_dimensions,
    resolve_source_device_id,
    resolve_source_id,
)
from toposync.runtime.pipelines.runtime import Artifact, Lifecycle, Packet
from toposync.runtime.pipelines.safe_expression import SafeExpression
from toposync.runtime.services import ServiceRegistry
from toposync.runtime.pipelines.inspection import inspect_packet_visuals
from .inspection import mapping_visual, zone_visual
from ..processing.composition_revision import calibration_revision
from ..processing.motion import verified_motion_geometry

from ..processing.mapping import (
    _point_in_convex_polygon,
    ControlPointBoundaryRefinementPoint,
    ControlPointMapper,
    ControlPointPair,
    ControlPointRefinementPoint,
    ControlPointSet,
    ControlPointSetSelection,
    GroundCalibrationPoint,
    GroundLens,
    GroundProjectionSpec,
    GroundPlaneMapper,
    HomographyEstimationConfig,
    PanTiltZoomState,
    PoseReference,
    PoseSelectionConfig,
    VisualPoseMatch,
    VisualPoseSignature,
    align_image_point_to_visual_pose_reference,
    build_calibration_mapper,
    compute_boundary_refinement_points_signature,
    compute_control_points_signature,
    compute_refinement_points_signature,
    normalize_move_status,
    select_control_point_set,
    select_control_point_set_by_unique_numeric_pose,
    select_control_point_set_by_visual_signature,
)


def _frame_crop_expression_hints() -> list[Any]:
    return [
        payload_path_hint(
            "payload.image_region", value_type="object",
            description="Capture-bound detection rectangle in pixels; motion mode keeps the image unchanged.",
        ),
        payload_path_hint(
            "payload.frame_crop",
            value_type="object",
            description="Crop metadata for the generated frame artifact.",
        ),
        payload_path_hint(
            "payload.frame_crop.bbox01",
            value_type="array",
            description="Configured normalized crop rectangle.",
        ),
        payload_path_hint(
            "payload.frame_crop.bbox01_current",
            value_type="array",
            description="Normalized crop rectangle applied to the current frame.",
        ),
        payload_path_hint(
            "payload.frame_crop.units",
            value_type="string",
            description="Units used to interpret crop values.",
        ),
        payload_path_hint(
            "payload.frame_crop.output_artifact_name",
            value_type="string",
            description="Artifact name emitted by the crop operator.",
        ),
    ]


def _frame_privacy_expression_hints() -> list[Any]:
    return [
        payload_path_hint(
            "payload.frame_privacy",
            value_type="object",
            description="Privacy-region metadata for the generated frame artifact.",
        ),
        payload_path_hint(
            "payload.frame_privacy.bbox01",
            value_type="array",
            description="Normalized privacy rectangle applied to the current frame.",
        ),
        payload_path_hint(
            "payload.frame_privacy.units",
            value_type="string",
            description="Units used to interpret the configured privacy region.",
        ),
        payload_path_hint(
            "payload.frame_privacy.effect",
            value_type="string",
            description="Privacy effect applied inside the region.",
        ),
        payload_path_hint(
            "payload.frame_privacy.output_artifact_name",
            value_type="string",
            description="Artifact name emitted by the privacy operator.",
        ),
    ]


def _artifact_privacy_expression_hints() -> list[Any]:
    return [
        payload_path_hint(
            "payload.artifact_privacy",
            value_type="object",
            description="Artifact-sanitization metadata attached when privacy stripping matches.",
        ),
        payload_path_hint(
            "payload.artifact_privacy.applied",
            value_type="boolean",
            description="Whether image-artifact stripping ran for the current packet.",
        ),
        payload_path_hint(
            "payload.artifact_privacy.mode",
            value_type="string",
            description="Privacy action applied to the packet artifacts.",
        ),
        payload_path_hint(
            "payload.artifact_privacy.removed_artifact_names",
            value_type="array",
            description="Artifact names removed from the packet to reduce image exposure.",
        ),
        payload_path_hint(
            "payload.artifact_privacy.requested_artifact_names",
            value_type="array",
            description="Configured artifact names the privacy operator tried to sanitize.",
        ),
    ]


def _frame_warp_expression_hints() -> list[Any]:
    return [
        payload_path_hint(
            "payload.frame_warp",
            value_type="object",
            description="Perspective warp metadata for the generated artifact.",
        ),
        payload_path_hint(
            "payload.frame_warp.source_frame_width",
            value_type="number",
            description="Source frame width before the warp.",
        ),
        payload_path_hint(
            "payload.frame_warp.source_frame_height",
            value_type="number",
            description="Source frame height before the warp.",
        ),
        payload_path_hint(
            "payload.frame_warp.dest_frame_width",
            value_type="number",
            description="Output frame width after the warp.",
        ),
        payload_path_hint(
            "payload.frame_warp.dest_frame_height",
            value_type="number",
            description="Output frame height after the warp.",
        ),
        payload_path_hint(
            "payload.frame_warp.output_artifact_name",
            value_type="string",
            description="Artifact name emitted by the perspective crop.",
        ),
    ]


def _world_mapping_expression_hints() -> list[Any]:
    return [
        payload_path_hint(
            "payload.world",
            value_type="object",
            description="World-space coordinates mapped from the image plane.",
        ),
        payload_path_hint(
            "payload.world.x", value_type="number", description="Mapped world X coordinate."
        ),
        payload_path_hint(
            "payload.world.z", value_type="number", description="Mapped world Z coordinate."
        ),
        payload_path_hint(
            "payload.mapping",
            value_type="object",
            description="Mapping metadata produced alongside world coordinates.",
        ),
    ]


def _camera_mapping_diagnostics(
    config: dict[str, Any], context: dict[str, Any]
) -> list[OperatorDiagnostic]:
    parsed = CameraMappingConfig.model_validate(config)
    if _control_point_sets_from_calibrated_view_models(
        parsed.calibrated_views
    ) or _control_point_sets_from_models(parsed.control_point_sets):
        return []

    camera_id = parsed.camera_id or _infer_camera_mapping_camera_id(context)
    if not camera_id:
        return []

    raw_compositions = context.get("compositions")
    if not isinstance(raw_compositions, list):
        return []

    composition_id = parsed.composition_id
    if composition_id:
        composition = _find_diagnostic_composition(raw_compositions, composition_id)
        if composition is None:
            return [
                OperatorDiagnostic(
                    severity="error",
                    code="camera_mapping_composition_missing",
                    message=f"Camera Mapping references composition '{composition_id}', but that composition does not exist.",
                    suggestion="Select an existing composition or clear composition_id to use any calibrated composition for this camera.",
                    details={"composition_id": composition_id},
                )
            ]
        return _diagnose_camera_mapping_composition(
            composition=composition,
            camera_id=camera_id,
            selected_composition=True,
        )

    matched_camera = False
    matched_without_mapping: list[Any] = []
    for composition in raw_compositions:
        result = _camera_mapping_composition_status(composition=composition, camera_id=camera_id)
        if not result["found"]:
            continue
        matched_camera = True
        if result["has_mapping"]:
            return []
        matched_without_mapping.append(composition)

    if matched_camera:
        composition_names = ", ".join(
            _diagnostic_composition_label(item) for item in matched_without_mapping
        )
        return [
            OperatorDiagnostic(
                severity="error",
                code="camera_mapping_control_points_missing",
                message=(
                    f"Camera '{camera_id}' is in composition(s) {composition_names}, "
                    "but none has a valid calibrated view."
                ),
                suggestion="Calibrate a camera view in the composition, or provide inline calibrated_views.",
                details={
                    "camera_id": camera_id,
                    "composition_labels": [
                        _diagnostic_composition_label(item) for item in matched_without_mapping
                    ],
                },
            )
        ]

    return [
        OperatorDiagnostic(
            severity="error",
            code="camera_mapping_camera_not_in_composition",
            message=f"Camera '{camera_id}' is not placed in any composition available to Camera Mapping.",
            suggestion="Add the camera to a composition and calibrate a camera view.",
            details={"camera_id": camera_id, "scope_kind": "any"},
        )
    ]


def _infer_camera_mapping_camera_id(context: dict[str, Any]) -> str:
    upstream_nodes = context.get("upstream_nodes")
    if not isinstance(upstream_nodes, list):
        return ""
    camera_ids: set[str] = set()
    for item in upstream_nodes:
        if not isinstance(item, dict):
            continue
        if str(item.get("operator_id") or "").strip() != "camera.source":
            continue
        cfg = item.get("normalized_config")
        if not isinstance(cfg, dict):
            continue
        camera_id = str(cfg.get("camera_id") or "").strip()
        if camera_id:
            camera_ids.add(camera_id)
    if len(camera_ids) == 1:
        return next(iter(camera_ids))
    return ""


def _find_diagnostic_composition(compositions: list[Any], composition_id: str) -> Any | None:
    wanted = str(composition_id or "").strip()
    for composition in compositions:
        if _diagnostic_get(composition, "id") == wanted:
            return composition
    return None


def _diagnose_camera_mapping_composition(
    *,
    composition: Any,
    camera_id: str,
    selected_composition: bool,
) -> list[OperatorDiagnostic]:
    result = _camera_mapping_composition_status(composition=composition, camera_id=camera_id)
    composition_label = _diagnostic_composition_label(composition)
    if not result["found"]:
        scope = (
            f"selected composition {composition_label}"
            if selected_composition
            else f"composition {composition_label}"
        )
        return [
            OperatorDiagnostic(
                severity="error",
                code="camera_mapping_camera_not_in_composition",
                message=f"Camera '{camera_id}' is not placed in the {scope}.",
                suggestion="Add the camera to the selected composition or choose a composition that contains this camera.",
                details={
                    "camera_id": camera_id,
                    "scope_kind": "selected" if selected_composition else "composition",
                    "composition_label": composition_label,
                },
            )
        ]
    if not result["has_mapping"]:
        return [
            OperatorDiagnostic(
                severity="error",
                code="camera_mapping_control_points_missing",
                message=(
                    f"Camera '{camera_id}' is in composition {composition_label}, "
                    "but it does not have a valid calibrated view."
                ),
                suggestion="Calibrate a camera view in the composition, or provide inline calibrated_views.",
                details={"camera_id": camera_id, "composition_labels": [composition_label]},
            )
        ]
    return []


def _camera_mapping_composition_status(*, composition: Any, camera_id: str) -> dict[str, bool]:
    found = False
    has_mapping = False
    elements = _diagnostic_get(composition, "elements", default=[])
    if not isinstance(elements, list):
        return {"found": False, "has_mapping": False}
    for element in elements:
        props = _diagnostic_get(element, "props", default={})
        if not isinstance(props, dict):
            continue
        if str(props.get("camera_id") or "").strip() != camera_id:
            continue
        found = True
        panorama = props.get("panorama_mapping")
        if (
            isinstance(panorama, dict)
            and panorama.get("status") == "ready"
            and isinstance(panorama.get("job_id"), str)
            and bool(panorama["job_id"].strip())
            and isinstance(panorama.get("source_id"), str)
            and bool(panorama["source_id"].strip())
            and type(panorama.get("revision")) is int
            and panorama["revision"] > 0
        ):
            # Compilation sees only the reference. Runtime revalidates the
            # private calibration and the current camera/source configuration.
            has_mapping = True
            break
        control_point_sets = _parse_mapping_control_point_sets_from_props(props)
        if any(len(item.control_points) >= 4 for item in control_point_sets):
            has_mapping = True
            break
    return {"found": found, "has_mapping": has_mapping}


def _diagnostic_composition_label(composition: Any) -> str:
    name = _diagnostic_get(composition, "name")
    composition_id = _diagnostic_get(composition, "id")
    if name and composition_id and name != composition_id:
        return f"'{name}' ({composition_id})"
    return f"'{composition_id or name or 'unknown'}'"


def _diagnostic_get(value: Any, key: str, default: Any = "") -> Any:
    if isinstance(value, dict):
        return value.get(key, default)
    return getattr(value, key, default)


def _area_restriction_expression_hints() -> list[Any]:
    return [
        payload_path_hint("payload.area_observation_started_at", value_type="number",
            description="Start of the current uninterrupted admission to the selected region."),
        payload_path_hint("payload.area_id", value_type="string", description="Primary matched area identifier when configured; never inferred from its label."),
        payload_path_hint(
            "payload.area_label",
            value_type="string",
            description="Primary matched world area label.",
        ),
        payload_path_hint(
            "payload.area_labels", value_type="array", description="All matched world area labels."
        ),
        payload_path_hint(
            "payload.area_labels[0]",
            value_type="string",
            description="First matched world area label.",
        ),
    ]


def _velocity_expression_hints() -> list[Any]:
    return [
        payload_path_hint("payload.velocity.vector_mps", value_type="object",
            description="Signed x/z world velocity over the same window as speed; not a motor command."),
        payload_path_hint("payload.velocity.vector_mps.x", value_type="number",
            description="Signed velocity along the world's x axis in meters per second."),
        payload_path_hint("payload.velocity.vector_mps.z", value_type="number",
            description="Signed velocity along the world's z axis in meters per second."),
        payload_path_hint("payload.velocity.vector_raw_mps", value_type="object",
            description="Signed x/z velocity between the two most recent world samples."),
        payload_path_hint("payload.velocity.world_reference", value_type="object",
            description="Source and mapping identity used by the velocity samples."),
        payload_path_hint("payload.velocity.time_basis", value_type="string",
            description="Timestamp field used for elapsed time; not proof of physical exposure timing."),
        payload_path_hint(
            "payload.velocity.arrival_evidence", value_type="object",
            description="Recent movement within the same capture continuity; not a confirmed arrival or stop.",
        ),
        payload_path_hint(
            "payload.velocity",
            value_type="object",
            description="Velocity estimate derived from world coordinates.",
        ),
        payload_path_hint(
            "payload.velocity.speed",
            value_type="number",
            description="Velocity magnitude in native operator units.",
        ),
        payload_path_hint(
            "payload.velocity.speed_mps",
            value_type="number",
            description="Velocity magnitude in meters per second.",
        ),
        payload_path_hint(
            "payload.velocity.speed_kmh",
            value_type="number",
            description="Velocity magnitude in kilometers per hour.",
        ),
        payload_path_hint(
            "payload.velocity.distance",
            value_type="number",
            description="Accumulated travel distance in native operator units.",
        ),
        payload_path_hint(
            "payload.velocity.distance_m",
            value_type="number",
            description="Accumulated travel distance in meters.",
        ),
        payload_path_hint(
            "payload.velocity.elapsed_seconds",
            value_type="number",
            description="Elapsed time used for the current estimate.",
        ),
        payload_path_hint(
            "payload.velocity.moving",
            value_type="boolean",
            description="Whether the tracked object is moving.",
        ),
        payload_path_hint(
            "payload.velocity.stopped",
            value_type="boolean",
            description="Whether the tracked object is considered stopped.",
        ),
        payload_path_hint(
            "payload.velocity.valid",
            value_type="boolean",
            description="Whether the current velocity estimate is valid.",
        ),
        payload_path_hint(
            "payload.velocity.ever_stopped",
            value_type="boolean",
            description="Whether the tracked object has ever been stopped.",
        ),
        payload_path_hint(
            "payload.velocity.reason",
            value_type="string",
            description="Reason or status message for the current estimate.",
        ),
    ]


class ImageResizeConfig(BaseModel):
    model_config = ConfigDict(extra="forbid")
    input_artifact_name: str = ""
    max_edge_px: int = Field(default=1280, ge=16, le=16384)
    allow_upscale: bool = False


class ImageCropSnapshotBinding(BaseModel):
    """Decoder continuity only; this does not certify physical camera position."""

    model_config = ConfigDict(extra="forbid", strict=True, str_strip_whitespace=True)
    camera_id: str = Field(min_length=1)
    source_id: str = Field(min_length=1)
    capture_instance: str = Field(min_length=1)
    generation: int = Field(ge=0)
    width: int = Field(gt=1)
    height: int = Field(gt=1)


class ImageCropConfig(BaseModel):
    model_config = ConfigDict(extra="forbid")
    region_mode: Literal["fixed", "motion"] = "fixed"
    input_artifact_name: str = ""
    units: Literal["percent", "pixels"] = "percent"
    left: float = Field(default=0.0, ge=0.0)
    top: float = Field(default=0.0, ge=0.0)
    right: float = Field(default=100.0, ge=0.0)
    bottom: float = Field(default=100.0, ge=0.0)

    output_artifact_name: str = MAIN_ARTIFACT_NAME
    min_crop_size_px: int = Field(default=8, ge=1, le=4096)
    snapshot_binding: ImageCropSnapshotBinding | None = None

    @model_validator(mode="after")
    def _validate_bound_region(self) -> ImageCropConfig:
        if self.region_mode == "motion" and self.output_artifact_name != MAIN_ARTIFACT_NAME:
            raise ValueError("Motion framing emits region metadata; remove output_artifact_name")
        if self.region_mode == "motion" and self.snapshot_binding is not None:
            raise ValueError("Motion framing cannot use a fixed snapshot binding")
        if self.snapshot_binding is not None:
            max_x = 100 if self.units == "percent" else self.snapshot_binding.width
            max_y = 100 if self.units == "percent" else self.snapshot_binding.height
            if not (self.left < self.right <= max_x and self.top < self.bottom <= max_y):
                raise ValueError("Snapshot region must be ordered and inside the selected image")
        return self

    @field_validator("output_artifact_name")
    @classmethod
    def _validate_output_artifact_name(cls, value: str) -> str:
        name = str(value or "").strip()
        if not name:
            raise ValueError("output_artifact_name is required")
        return name


class ImagePrivacyConfig(BaseModel):
    model_config = ConfigDict(extra="forbid")
    input_artifact_name: str = ""
    units: Literal["percent", "pixels"] = "percent"
    left: float = Field(default=0.0, ge=0.0)
    top: float = Field(default=0.0, ge=0.0)
    right: float = Field(default=0.0, ge=0.0)
    bottom: float = Field(default=0.0, ge=0.0)
    effect: Literal["black", "white", "gray", "blur_medium", "blur_high"] = "blur_medium"

    output_artifact_name: str = MAIN_ARTIFACT_NAME
    min_region_size_px: int = Field(default=8, ge=1, le=4096)
    preserve_alpha: bool = True

    @field_validator("effect")
    @classmethod
    def _normalize_effect(cls, value: str) -> str:
        effect = str(value or "").strip().lower()
        allowed = {"black", "white", "gray", "blur_medium", "blur_high"}
        if effect in allowed:
            return effect
        if not effect:
            return "blur_medium"
        raise ValueError("effect must be one of: black, white, gray, blur_medium, blur_high")

    @field_validator("output_artifact_name")
    @classmethod
    def _validate_output_artifact_name(cls, value: str) -> str:
        name = str(value or "").strip()
        if not name:
            raise ValueError("output_artifact_name is required")
        return name


class ArtifactPrivacyConfig(BaseModel):
    model_config = ConfigDict(extra="forbid")
    enabled: bool = True
    expression: str = Field(
        default="",
        description="Boolean expression evaluated against payload/metadata. When it matches, selected image artifacts are removed from the packet.",
    )
    invert: bool = False
    artifact_names: list[str] = Field(default_factory=lambda: [MAIN_ARTIFACT_NAME])

    @field_validator("expression")
    @classmethod
    def _trim_expression(cls, value: str) -> str:
        return str(value or "").strip()

    @field_validator("expression")
    @classmethod
    def _validate_expression_is_safe(cls, value: str) -> str:
        if not value:
            return value
        SafeExpression.compile(value)
        return value


class ImagePerspectiveCropConfig(BaseModel):
    model_config = ConfigDict(extra="forbid")
    input_artifact_name: str = ""

    units: Literal["percent", "pixels"] = "percent"
    points: list[tuple[float, float]] = Field(
        default_factory=lambda: [(0.0, 0.0), (100.0, 0.0), (100.0, 100.0), (0.0, 100.0)],
        description="Four points (x, y) describing a quadrilateral region to be rectified.",
    )

    output_ratio_preset: Literal["auto", "1:1", "4:3", "16:9", "3:4", "9:16"] = "auto"
    interpolation: Literal["linear", "cubic", "area", "nearest"] = "linear"
    border_mode: Literal["constant", "replicate"] = "constant"
    border_value: int = Field(default=0, ge=0, le=255)

    output_artifact_name: str = MAIN_ARTIFACT_NAME
    min_output_edge_px: int = Field(default=8, ge=1, le=4096)
    max_output_edge_px: int = Field(
        default=0, ge=0, le=16384, description="0 disables downscaling."
    )

    @field_validator("points", mode="before")
    @classmethod
    def _normalize_points(cls, value: Any) -> Any:
        if value is None:
            return value
        if not isinstance(value, list):
            raise ValueError("points must be a list of 4 (x, y) pairs")
        out: list[tuple[float, float]] = []
        for item in value:
            if isinstance(item, dict):
                try:
                    x = float(item.get("x"))
                    y = float(item.get("y"))
                except Exception as exc:  # noqa: BLE001
                    raise ValueError("points must contain x/y numbers") from exc
                out.append((x, y))
                continue
            if isinstance(item, (list, tuple)) and len(item) >= 2:
                try:
                    x = float(item[0])
                    y = float(item[1])
                except Exception as exc:  # noqa: BLE001
                    raise ValueError("points must contain numeric (x, y) pairs") from exc
                out.append((x, y))
                continue
            raise ValueError("points must contain (x, y) pairs")
        return out

    @model_validator(mode="after")
    def _validate_points_len(self) -> "ImagePerspectiveCropConfig":
        if len(self.points) != 4:
            raise ValueError("points must contain exactly 4 points")
        return self

    @field_validator("output_artifact_name")
    @classmethod
    def _validate_output_artifact_name(cls, value: str) -> str:
        name = str(value or "").strip()
        if not name:
            raise ValueError("output_artifact_name is required")
        return name


class ImageAdjustConfig(BaseModel):
    model_config = ConfigDict(extra="forbid")
    input_artifact_name: str = ""
    output_artifact_name: str = MAIN_ARTIFACT_NAME

    saturation: float = Field(default=1.0, ge=0.0, le=3.0)
    brightness: float = Field(default=0.0, ge=-1.0, le=1.0)
    contrast: float = Field(default=1.0, ge=0.0, le=3.0)
    gamma: float = Field(default=1.0, ge=0.1, le=5.0)
    preserve_alpha: bool = True

    @field_validator("output_artifact_name")
    @classmethod
    def _validate_output_artifact_name(cls, value: str) -> str:
        name = str(value or "").strip()
        if not name:
            raise ValueError("output_artifact_name is required")
        return name


class LocalContrastCLAHEConfig(BaseModel):
    model_config = ConfigDict(extra="forbid")
    input_artifact_name: str = ""
    output_artifact_name: str = MAIN_ARTIFACT_NAME

    clip_limit: float = Field(default=2.0, ge=0.1, le=10.0)
    tile_grid_size: tuple[int, int] = Field(default=(8, 8), description="(tiles_x, tiles_y)")
    colorspace: Literal["lab", "ycrcb"] = "lab"
    preserve_alpha: bool = True

    @field_validator("tile_grid_size", mode="before")
    @classmethod
    def _normalize_tile_grid_size(cls, value: Any) -> Any:
        if value is None:
            return value
        if isinstance(value, (list, tuple)) and len(value) >= 2:
            try:
                return (int(value[0]), int(value[1]))
            except Exception as exc:  # noqa: BLE001
                raise ValueError("tile_grid_size must contain two integers") from exc
        raise ValueError("tile_grid_size must be a (tiles_x, tiles_y) pair")

    @model_validator(mode="after")
    def _validate_tile_grid_size(self) -> "LocalContrastCLAHEConfig":
        tx, ty = self.tile_grid_size
        if tx <= 0 or ty <= 0:
            raise ValueError("tile_grid_size values must be > 0")
        if tx > 64 or ty > 64:
            raise ValueError("tile_grid_size values must be <= 64")
        return self

    @field_validator("output_artifact_name")
    @classmethod
    def _validate_output_artifact_name(cls, value: str) -> str:
        name = str(value or "").strip()
        if not name:
            raise ValueError("output_artifact_name is required")
        return name


class UnsharpMaskConfig(BaseModel):
    model_config = ConfigDict(extra="forbid")
    input_artifact_name: str = ""
    output_artifact_name: str = MAIN_ARTIFACT_NAME

    amount: float = Field(default=0.35, ge=0.0, le=2.0)
    sigma: float = Field(default=1.0, ge=0.1, le=10.0)
    threshold: int = Field(
        default=0, ge=0, le=255, description="Apply sharpening only when |src-blur| > threshold."
    )
    luma_only: bool = True
    preserve_alpha: bool = True

    @field_validator("output_artifact_name")
    @classmethod
    def _validate_output_artifact_name(cls, value: str) -> str:
        name = str(value or "").strip()
        if not name:
            raise ValueError("output_artifact_name is required")
        return name


class DenoiseLumaConfig(BaseModel):
    model_config = ConfigDict(extra="forbid")
    input_artifact_name: str = ""
    output_artifact_name: str = MAIN_ARTIFACT_NAME

    method: Literal["bilateral", "nlmeans"] = "bilateral"
    bilateral_diameter: int = Field(default=5, ge=1, le=31)
    bilateral_sigma_color: float = Field(default=25.0, ge=0.0, le=250.0)
    bilateral_sigma_space: float = Field(default=25.0, ge=0.0, le=250.0)

    nlmeans_h: float = Field(default=3.5, ge=0.0, le=30.0)
    nlmeans_template_window_size: int = Field(default=7, ge=3, le=21)
    nlmeans_search_window_size: int = Field(default=21, ge=7, le=51)
    preserve_alpha: bool = True

    @field_validator("output_artifact_name")
    @classmethod
    def _validate_output_artifact_name(cls, value: str) -> str:
        name = str(value or "").strip()
        if not name:
            raise ValueError("output_artifact_name is required")
        return name

    @model_validator(mode="after")
    def _validate_nlmeans_sizes(self) -> "DenoiseLumaConfig":
        if self.method != "nlmeans":
            return self
        if int(self.nlmeans_template_window_size) % 2 == 0:
            raise ValueError("nlmeans_template_window_size must be odd")
        if int(self.nlmeans_search_window_size) % 2 == 0:
            raise ValueError("nlmeans_search_window_size must be odd")
        if int(self.nlmeans_search_window_size) < int(self.nlmeans_template_window_size):
            raise ValueError("nlmeans_search_window_size must be >= nlmeans_template_window_size")
        return self


class AutoGammaConfig(BaseModel):
    model_config = ConfigDict(extra="forbid")
    input_artifact_name: str = ""
    output_artifact_name: str = MAIN_ARTIFACT_NAME

    measurement: Literal["mean", "p50"] = "p50"
    target_luma: float = Field(default=0.5, ge=0.05, le=0.95)
    min_gamma: float = Field(default=0.5, ge=0.1, le=5.0)
    max_gamma: float = Field(default=2.5, ge=0.1, le=5.0)
    smoothing: float = Field(
        default=0.9,
        ge=0.0,
        le=0.99,
        description="EMA factor for gamma: next = smoothing*prev + (1-smoothing)*new.",
    )
    epsilon: float = Field(
        default=1e-3, ge=1e-6, le=0.05, description="Clamps luminance away from 0/1."
    )
    preserve_alpha: bool = True

    @model_validator(mode="after")
    def _validate_gamma_range(self) -> "AutoGammaConfig":
        if float(self.max_gamma) < float(self.min_gamma):
            raise ValueError("max_gamma must be >= min_gamma")
        return self

    @field_validator("output_artifact_name")
    @classmethod
    def _validate_output_artifact_name(cls, value: str) -> str:
        name = str(value or "").strip()
        if not name:
            raise ValueError("output_artifact_name is required")
        return name


class GlobalStabilizeConfig(BaseModel):
    model_config = ConfigDict(extra="forbid")
    input_artifact_name: str = ""
    output_artifact_name: str = MAIN_ARTIFACT_NAME

    response_threshold: float = Field(
        default=0.2,
        ge=0.0,
        le=1.0,
        description="Phase correlation response threshold; lower values skip stabilization.",
    )
    max_translation_px: float = Field(
        default=12.0,
        ge=0.0,
        le=250.0,
        description="Maximum absolute translation allowed (pixels). 0 disables the check.",
    )
    smoothing: float = Field(
        default=0.0,
        ge=0.0,
        le=0.99,
        description="EMA factor for translation (dx/dy). Use >0 to reduce jitter in the warp itself.",
    )
    interpolation: Literal["linear", "nearest"] = "linear"
    border_mode: Literal["constant", "replicate"] = "replicate"
    border_value: int = Field(default=0, ge=0, le=255)
    reset_on_lifecycle: bool = True
    preserve_alpha: bool = True

    @field_validator("output_artifact_name")
    @classmethod
    def _validate_output_artifact_name(cls, value: str) -> str:
        name = str(value or "").strip()
        if not name:
            raise ValueError("output_artifact_name is required")
        return name


class LensUndistortConfig(BaseModel):
    model_config = ConfigDict(extra="forbid")
    input_artifact_name: str = ""
    output_artifact_name: str = MAIN_ARTIFACT_NAME

    camera_matrix: list[list[float]] = Field(
        default_factory=lambda: [[1.0, 0.0, 0.0], [0.0, 1.0, 0.0], [0.0, 0.0, 1.0]],
        description="3x3 camera intrinsic matrix.",
    )
    dist_coeffs: list[float] = Field(
        default_factory=lambda: [0.0, 0.0, 0.0, 0.0, 0.0],
        description="Distortion coefficients (k1,k2,p1,p2[,k3...]).",
    )
    alpha: float = Field(
        default=0.0,
        ge=0.0,
        le=1.0,
        description="Free scaling parameter for optimal new camera matrix: 0=crop, 1=keep all pixels.",
    )
    use_optimal_new_camera_matrix: bool = False
    crop_to_valid_roi: bool = False
    interpolation: Literal["linear", "nearest", "cubic", "area"] = "linear"
    border_mode: Literal["constant", "replicate"] = "constant"
    border_value: int = Field(default=0, ge=0, le=255)
    preserve_alpha: bool = True

    @model_validator(mode="after")
    def _validate_calibration(self) -> "LensUndistortConfig":
        if len(self.camera_matrix) != 3 or any(len(row) != 3 for row in self.camera_matrix):
            raise ValueError("camera_matrix must be a 3x3 list")
        if len(self.dist_coeffs) < 4:
            raise ValueError("dist_coeffs must contain at least 4 values")
        return self

    @field_validator("output_artifact_name")
    @classmethod
    def _validate_output_artifact_name(cls, value: str) -> str:
        name = str(value or "").strip()
        if not name:
            raise ValueError("output_artifact_name is required")
        return name


class CameraMappingControlPointImage(BaseModel):
    x: float = Field(ge=0.0, le=1.0)
    y: float = Field(ge=0.0, le=1.0)


class CameraMappingControlPointWorld(BaseModel):
    x: float
    z: float


class CameraMappingControlPoint(BaseModel):
    image: CameraMappingControlPointImage
    world: CameraMappingControlPointWorld


class CameraMappingPoseReference(BaseModel):
    pan: float | None = None
    tilt: float | None = None
    zoom: float | None = None
    preset_token: str | None = None
    preset_name: str | None = None

    @field_validator("preset_token", "preset_name", mode="before")
    @classmethod
    def _trim_optional_text(cls, value: Any) -> str | None:
        if value is None:
            return None
        normalized = str(value).strip()
        return normalized or None


class CameraMappingControlPointSet(BaseModel):
    id: str
    label: str = ""
    pose_reference: CameraMappingPoseReference | None = None
    control_points: list[CameraMappingControlPoint] = Field(default_factory=list)

    @field_validator("id", mode="before")
    @classmethod
    def _validate_id(cls, value: Any) -> str:
        normalized = str(value or "").strip()
        if not normalized:
            raise ValueError("id is required")
        return normalized

    @field_validator("label", mode="before")
    @classmethod
    def _trim_label(cls, value: Any) -> str:
        return str(value or "").strip()


class CameraMappingImageRegion(BaseModel):
    top_left: CameraMappingControlPointImage = Field(
        default_factory=lambda: CameraMappingControlPointImage(x=0.0, y=0.0)
    )
    bottom_right: CameraMappingControlPointImage = Field(
        default_factory=lambda: CameraMappingControlPointImage(x=1.0, y=1.0)
    )


class CameraMappingWorldQuad(BaseModel):
    top_left: CameraMappingControlPointWorld
    top_right: CameraMappingControlPointWorld
    bottom_right: CameraMappingControlPointWorld
    bottom_left: CameraMappingControlPointWorld


class CameraMappingProjectionRefinementPoint(BaseModel):
    model_config = ConfigDict(extra="forbid")
    id: str
    image: CameraMappingControlPointImage
    world: CameraMappingControlPointWorld

    @field_validator("id", mode="before")
    @classmethod
    def _validate_id(cls, value: Any) -> str:
        normalized = str(value or "").strip()
        if not normalized:
            raise ValueError("id is required")
        return normalized


class CameraMappingProjectionRefinement(BaseModel):
    model_config = ConfigDict(extra="forbid")
    model: Literal["local_rbf_v1"] = "local_rbf_v1"
    points: list[CameraMappingProjectionRefinementPoint] = Field(
        default_factory=list, max_length=24
    )


class CameraMappingProjectionBoundaryPoint(BaseModel):
    model_config = ConfigDict(extra="forbid")
    id: str
    edge: Literal["top", "right", "bottom", "left"]
    t: float = Field(ge=0.0, le=1.0)
    image: CameraMappingControlPointImage | None = None
    world: CameraMappingControlPointWorld

    @field_validator("id", mode="before")
    @classmethod
    def _validate_id(cls, value: Any) -> str:
        normalized = str(value or "").strip()
        if not normalized:
            raise ValueError("id is required")
        return normalized


class CameraMappingProjectionBoundaryRefinement(BaseModel):
    model_config = ConfigDict(extra="forbid")
    model: Literal["edge_handles_v1"] = "edge_handles_v1"
    points: list[CameraMappingProjectionBoundaryPoint] = Field(default_factory=list, max_length=32)


class CameraMappingVisualPoseSignature(BaseModel):
    model_config = ConfigDict(extra="forbid")
    algorithm: Literal["orb_hamming_v1"] = "orb_hamming_v1"
    keypoint_count: int = Field(ge=16, le=320)
    keypoints_base64: str = Field(min_length=88, max_length=2048)
    descriptors_base64: str = Field(min_length=684, max_length=14000)
    original_width: int = Field(ge=2, le=50000)
    original_height: int = Field(ge=2, le=50000)
    digest_sha256: str = Field(min_length=64, max_length=64, pattern=r"^[0-9a-f]{64}$")

    @field_validator("keypoints_base64", "descriptors_base64", "digest_sha256", mode="before")
    @classmethod
    def _trim_signature_text(cls, value: Any) -> str:
        return str(value or "").strip()

    @model_validator(mode="after")
    def _validate_signature_payload(self) -> "CameraMappingVisualPoseSignature":
        if int(self.original_width) * int(self.original_height) > 50_000_000:
            raise ValueError("visual pose signature image dimensions are too large")
        try:
            keypoint_bytes = base64.b64decode(self.keypoints_base64, validate=True)
            descriptor_bytes = base64.b64decode(self.descriptors_base64, validate=True)
        except Exception as exc:  # noqa: BLE001
            raise ValueError("visual pose signature must contain strict base64") from exc
        if len(keypoint_bytes) != int(self.keypoint_count) * 4:
            raise ValueError("visual pose keypoint payload length does not match keypoint_count")
        if len(descriptor_bytes) != int(self.keypoint_count) * 32:
            raise ValueError("visual pose descriptor payload length does not match keypoint_count")
        digest_payload = (
            b"orb_hamming_v1\0"
            + struct.pack(
                "<III",
                int(self.original_width),
                int(self.original_height),
                int(self.keypoint_count),
            )
            + keypoint_bytes
            + descriptor_bytes
        )
        expected_digest = hashlib.sha256(digest_payload).hexdigest()
        if not hmac.compare_digest(self.digest_sha256, expected_digest):
            raise ValueError("visual pose signature digest is invalid")
        return self


class CameraMappingProjectionModel(BaseModel):
    model_config = ConfigDict(extra="forbid")
    type: Literal["image_quad_on_world"] = "image_quad_on_world"
    image_region: CameraMappingImageRegion = Field(default_factory=CameraMappingImageRegion)
    world_quad: CameraMappingWorldQuad
    refinement: CameraMappingProjectionRefinement | None = None
    boundary_refinement: CameraMappingProjectionBoundaryRefinement | None = None
    visual_pose_signature: CameraMappingVisualPoseSignature | None = None


class CameraMappingIdentityRectilinearLens(BaseModel):
    model_config = ConfigDict(extra="forbid")
    type: Literal["identity_rectilinear_v1"] = "identity_rectilinear_v1"


class CameraMappingRectilinearBrownLens(BaseModel):
    model_config = ConfigDict(extra="forbid")
    type: Literal["rectilinear_brown_v1"] = "rectilinear_brown_v1"
    fx: float = Field(gt=0.02, le=20.0)
    fy: float = Field(gt=0.02, le=20.0)
    cx: float = Field(ge=-0.25, le=1.25)
    cy: float = Field(ge=-0.25, le=1.25)
    coefficients: list[float] = Field(min_length=4, max_length=8)

    @field_validator("coefficients")
    @classmethod
    def _finite_coefficients(cls, value: list[float]) -> list[float]:
        if not all(math.isfinite(float(item)) for item in value):
            raise ValueError("lens coefficients must be finite")
        return value


class CameraMappingFisheyeKb4Lens(BaseModel):
    model_config = ConfigDict(extra="forbid")
    type: Literal["fisheye_kb4_v1"] = "fisheye_kb4_v1"
    fx: float = Field(gt=0.02, le=20.0)
    fy: float = Field(gt=0.02, le=20.0)
    cx: float = Field(ge=-0.25, le=1.25)
    cy: float = Field(ge=-0.25, le=1.25)
    coefficients: list[float] = Field(min_length=4, max_length=4)

    @field_validator("coefficients")
    @classmethod
    def _finite_coefficients(cls, value: list[float]) -> list[float]:
        if not all(math.isfinite(float(item)) for item in value):
            raise ValueError("lens coefficients must be finite")
        return value


CameraMappingGroundLens = Annotated[
    CameraMappingIdentityRectilinearLens
    | CameraMappingRectilinearBrownLens
    | CameraMappingFisheyeKb4Lens,
    Field(discriminator="type"),
]


class CameraMappingGroundCorrespondence(BaseModel):
    model_config = ConfigDict(extra="forbid")
    id: str
    role: Literal["fit", "check"] = "fit"
    origin: Literal["manual", "automatic"] = "manual"
    image: CameraMappingControlPointImage
    world: CameraMappingControlPointWorld

    @field_validator("id", mode="before")
    @classmethod
    def _validate_id(cls, value: Any) -> str:
        normalized = str(value or "").strip()
        if not normalized:
            raise ValueError("id is required")
        return normalized


class CameraMappingSourceGeometry(BaseModel):
    model_config = ConfigDict(extra="forbid")
    width: int = Field(ge=2, le=50000)
    height: int = Field(ge=2, le=50000)
    content_rect: CameraMappingImageRegion = Field(default_factory=CameraMappingImageRegion)
    rotation_degrees: Literal[0, 90, 180, 270] = 0
    mirror_x: bool = False
    mirror_y: bool = False


class CameraMappingRayGroundProjectionModel(BaseModel):
    model_config = ConfigDict(extra="forbid")
    type: Literal["camera_ray_ground_v2"] = "camera_ray_ground_v2"
    solver_version: Literal[1] = 1
    source_geometry: CameraMappingSourceGeometry
    lens: CameraMappingGroundLens
    correspondences: list[CameraMappingGroundCorrespondence] = Field(min_length=4, max_length=24)
    visual_pose_signature: CameraMappingVisualPoseSignature | None = None


CameraMappingProjection = Annotated[
    CameraMappingProjectionModel | CameraMappingRayGroundProjectionModel,
    Field(discriminator="type"),
]


class CameraMappingStreamScope(BaseModel):
    model_config = ConfigDict(extra="forbid")
    compatible_roles: list[str] = Field(default_factory=lambda: ["main", "sub"])
    compatible_source_ids: list[str] = Field(default_factory=list)
    compatible_view_ids: list[str] = Field(default_factory=list)
    physical_view_id: str = ""

    @field_validator("compatible_roles", "compatible_source_ids", "compatible_view_ids", mode="before")
    @classmethod
    def _normalize_string_list(cls, value: Any) -> list[str]:
        if not isinstance(value, list):
            return []
        out: list[str] = []
        for item in value:
            normalized = str(item or "").strip()
            if normalized and normalized not in out:
                out.append(normalized)
        return out


class CameraMappingProjectionQuality(BaseModel):
    model_config = ConfigDict(extra="ignore")
    status: Literal["ready", "estimated", "incomplete"] | None = None
    estimated: bool = False
    note: str | None = None
    calibration_digest: str | None = None
    fit_points: int | None = None
    fit_inliers: int | None = None
    check_points: int | None = None
    check_errors_meters: list[float] = Field(default_factory=list)
    image_coverage_ratio: float | None = None
    solver: str | None = None


class CameraMappingCalibratedView(BaseModel):
    model_config = ConfigDict(extra="forbid")
    id: str
    label: str = ""
    editor_view_rotation_degrees: Literal[0, 90, 180, 270] = 0
    pose_reference: CameraMappingPoseReference | None = None
    requires_pose_evidence: bool = False
    stream_scope: CameraMappingStreamScope = Field(default_factory=CameraMappingStreamScope)
    projection_model: CameraMappingProjection
    projection_quality: CameraMappingProjectionQuality = Field(
        default_factory=CameraMappingProjectionQuality
    )

    @field_validator("id", mode="before")
    @classmethod
    def _validate_id(cls, value: Any) -> str:
        normalized = str(value or "").strip()
        if not normalized:
            raise ValueError("id is required")
        return normalized

    @field_validator("label", mode="before")
    @classmethod
    def _trim_label(cls, value: Any) -> str:
        return str(value or "").strip()


class CameraMappingPoseSelectionConfig(BaseModel):
    model_config = ConfigDict(extra="forbid")
    sigma_pan: float = Field(default=0.04, gt=0.0, le=1000.0)
    sigma_tilt: float = Field(default=0.04, gt=0.0, le=1000.0)
    sigma_zoom: float = Field(default=0.06, gt=0.0, le=1000.0)
    max_distance: float = Field(default=3.0, ge=0.0, le=1000.0)
    fallback_mode: Literal["default_set", "nearest_set", "none"] = "none"
    min_shared_axes: int = Field(default=1, ge=1, le=3)


class CameraMappingMotionPolicyConfig(BaseModel):
    model_config = ConfigDict(extra="forbid")
    mode: Literal["skip_when_moving", "use_last_idle_pose", "allow_when_confident"] = (
        "skip_when_moving"
    )


class CameraMappingHomographyConfig(BaseModel):
    model_config = ConfigDict(extra="forbid")
    method: Literal["usac_magsac", "usac_default", "ransac", "dlt"] = "usac_magsac"
    normalized_image_threshold: float = Field(default=0.005, gt=0.0, le=1.0)
    confidence: float = Field(default=0.999, gt=0.0, le=1.0)
    max_iterations: int = Field(default=10000, ge=1, le=200000)


class CameraMappingPtzStateFetchConfig(BaseModel):
    model_config = ConfigDict(extra="forbid")
    enabled: bool = True
    cache_ttl_seconds: float = Field(default=0.75, ge=0.0, le=60.0)
    moving_cache_ttl_seconds: float = Field(default=0.25, ge=0.0, le=60.0)
    unavailable_cache_ttl_seconds: float = Field(default=5.0, ge=0.0, le=300.0)
    attach_to_payload: bool = True


class PreparedCompositionMapping(BaseModel):
    """A processing-host snapshot derived from the origin's saved composition."""

    model_config = ConfigDict(extra="forbid")
    revision: str = Field(pattern=r"^[0-9a-f]{64}$")
    control_point_sets: tuple[ControlPointSet, ...] = ()
    panorama: dict[str, Any] | None = None


class CameraMappingConfig(BaseModel):
    model_config = ConfigDict(extra="forbid")
    qualify_passage_exposure: bool = False
    attach_region_support: bool = False
    calibration_signature: str | None = Field(default=None, pattern=r"^[0-9a-f]{64}$")
    prepared_composition_mapping: PreparedCompositionMapping | None = None
    camera_id: str = ""
    composition_id: str = ""
    calibrated_views: list[CameraMappingCalibratedView] = Field(default_factory=list)
    control_point_sets: list[CameraMappingControlPointSet] = Field(default_factory=list)
    bbox_field: str = "subject.bbox01"
    image_uv_field: str = "image_uv"
    world_field: str = "world"
    pose_state_field: str = "pan_tilt_zoom_state"
    pose_selection: CameraMappingPoseSelectionConfig = Field(
        default_factory=CameraMappingPoseSelectionConfig
    )
    motion_policy: CameraMappingMotionPolicyConfig = Field(
        default_factory=CameraMappingMotionPolicyConfig
    )
    homography: CameraMappingHomographyConfig = Field(default_factory=CameraMappingHomographyConfig)
    ptz_state_fetch: CameraMappingPtzStateFetchConfig = Field(
        default_factory=CameraMappingPtzStateFetchConfig
    )
    attach_mapping_metadata: bool = True
    attach_metric_camera: bool = False

    @field_validator(
        "camera_id",
        "composition_id",
        "bbox_field",
        "image_uv_field",
        "world_field",
        "pose_state_field",
    )
    @classmethod
    def _trim(cls, value: str) -> str:
        return str(value or "").strip()


@dataclass(slots=True)
class _CameraMappingPtzStateCacheEntry:
    state: PanTiltZoomState | None
    expires_monotonic: float


class AreaRestrictionPoint(BaseModel):
    x: float
    z: float


class AreaRestrictionPolygon(BaseModel):
    id: str | None = Field(default=None, min_length=1, max_length=512)
    name: str
    points: list[AreaRestrictionPoint] = Field(default_factory=list, min_length=3)

    @field_validator("name")
    @classmethod
    def _validate_name(cls, value: str) -> str:
        name = str(value or "").strip()
        if not name:
            raise ValueError("Area name is required")
        return name


def resolve_composition_area(compositions, *, composition_id, area_id):
    """Resolve the selected structural area, never a same-named replacement."""
    matches = []
    for composition in compositions:
        if _diagnostic_get(composition, "id") != composition_id:
            continue
        for element in _diagnostic_get(composition, "elements", []):
            if (_diagnostic_get(element, "id") != area_id
                    or _diagnostic_get(element, "type") != "com.toposync.structural.area"):
                continue
            props = _diagnostic_get(element, "props", {})
            try:
                area = AreaRestrictionPolygon.model_validate({
                    "id": area_id, "name": _diagnostic_get(element, "name") or area_id,
                    "points": props.get("vertices"),
                })
                if not all(math.isfinite(axis) for point in area.points for axis in (point.x, point.z)):
                    return None
                matches.append(area)
            except (ValueError, TypeError, AttributeError):
                return None
    return matches[0] if len(matches) == 1 else None


class AreaRestrictionConfig(BaseModel):
    model_config = ConfigDict(extra="forbid")
    areas: list[AreaRestrictionPolygon] = Field(default_factory=list)
    composition_id: str = ""
    include_area_names: list[str] = Field(default_factory=list)
    exclude_area_names: list[str] = Field(default_factory=list)
    world_field: str = "world"
    output_area_label_field: str = "area_label"
    output_area_labels_field: str = "area_labels"
    drop_when_unmapped: bool = False

    @model_validator(mode="after")
    def _validate_map_reference(self):
        self.composition_id = self.composition_id.strip()
        if self.composition_id and (not self.areas or any(area.id is None for area in self.areas)):
            raise ValueError("A mapped area restriction requires area identifiers")
        return self

    @field_validator("include_area_names", "exclude_area_names", mode="after")
    @classmethod
    def _normalize_area_names(cls, value: list[str]) -> list[str]:
        out: list[str] = []
        seen: set[str] = set()
        for raw in value:
            name = str(raw or "").strip()
            if not name or name in seen:
                continue
            out.append(name)
            seen.add(name)
        return out

    @field_validator("world_field", "output_area_label_field", "output_area_labels_field")
    @classmethod
    def _trim(cls, value: str) -> str:
        return str(value or "").strip()


def _resolve_area_restriction_references(config, compositions):
    if not isinstance(compositions, list):
        return None
    areas = []
    for area in config.areas:
        current = resolve_composition_area(compositions, composition_id=config.composition_id, area_id=area.id)
        if current is None:
            return None
        areas.append(current)
    return areas


def _area_restriction_diagnostics(config, context):
    parsed = AreaRestrictionConfig.model_validate(config)
    if not parsed.composition_id:
        return []
    compositions = context.get("compositions")
    if compositions is None and not context.get("check_runtime_prerequisites"):
        return []
    if _resolve_area_restriction_references(parsed, compositions) is not None:
        return []
    return [OperatorDiagnostic(
        severity="error", code="camera_area_unavailable",
        message="The selected map area is missing or no longer has a valid boundary.",
        suggestion="Create a new recipe using the current map area before enabling it.",
    )]


class VelocityEstimationConfig(BaseModel):
    model_config = ConfigDict(extra="forbid")
    stopped_speed_threshold: float = Field(default=0.04, ge=0.0, le=1000.0)
    min_elapsed_seconds: float = Field(default=0.001, ge=0.0001, le=10.0)
    evidence_timeout_seconds: float = Field(default=5.0, gt=0.0, le=3600.0, allow_inf_nan=False)
    filter_mode: str = "annotate"

    @field_validator("filter_mode")
    @classmethod
    def _validate_filter_mode(cls, value: str) -> str:
        mode = str(value or "").strip().lower()
        if mode not in {"annotate", "stopped_once", "always_moving", "stopped_now", "moving_now"}:
            raise ValueError(
                "filter_mode must be annotate, stopped_once, always_moving, stopped_now, or moving_now"
            )
        return mode

    @field_validator("min_elapsed_seconds")
    @classmethod
    def _normalize_min_elapsed_seconds(cls, value: float) -> float:
        return float(value)


class ImageCropRuntime(TransformOperatorRuntime):
    def __init__(self, config: dict[str, Any], dependencies: PipelineRuntimeDependencies) -> None:
        self._config = ImageCropConfig.model_validate(config)
        self._dependencies = dependencies
        self._motion_regions: dict[str, dict[str, Any]] = {}

    async def shutdown(self) -> None:
        self._motion_regions.clear()

    def _padded_motion_region(
        self, box: tuple[float, float, float, float], width: int, height: int
    ) -> tuple[float, float, float, float]:
        x1, y1, x2, y2 = box[0] * width, box[1] * height, box[2] * width, box[3] * height
        side = max(640, self._config.min_crop_size_px, (x2 - x1) * 1.5, (y2 - y1) * 1.5)
        crop_width, crop_height = min(width, side), min(height, side)
        left = max(0, min(width - crop_width, (x1 + x2 - crop_width) / 2))
        top = max(0, min(height - crop_height, (y1 + y2 - crop_height) / 2))
        if crop_width * crop_height >= width * height * 0.65:
            return (0.0, 0.0, 1.0, 1.0)
        return left / width, top / height, (left + crop_width) / width, (top + crop_height) / height

    def _motion_region(
        self, packet: Packet, name: str, width: int, height: int
    ) -> tuple[tuple[float, float, float, float], str]:
        full = (0.0, 0.0, 1.0, 1.0)
        motion = packet.payload.get("motion")
        if not isinstance(motion, dict):
            raise ValueError("Motion framing requires camera.motion_gate before camera.image_crop")
        geometry = packet.artifacts[name].metadata.get("image_geometry")
        evidence = packet.payload.get("capture_evidence")
        timestamp = packet.payload.get("frame_ts")
        ptz = packet.payload.get("pan_tilt_zoom_state")
        ptz = ptz if isinstance(ptz, dict) else {}
        if not verified_motion_geometry(packet, name, width, height):
            self._motion_regions.pop(packet.stream_id, None)
            return full, "unverified_motion"
        provenance = (
            resolve_source_device_id(packet),
            resolve_source_id(packet),
            name,
            width,
            height,
            evidence.get("capture_instance"),
            evidence.get("generation"),
            ptz.get("motion_epoch"),
            geometry.get("to_source"),
        )
        state = self._motion_regions.get(packet.stream_id)
        if (
            state is None
            or state["provenance"] != provenance
            or timestamp <= state["timestamp"]
            or evidence["sequence"] <= state["sequence"]
        ):
            if len(self._motion_regions) >= 64:
                self._motion_regions.pop(next(iter(self._motion_regions)))
            state = dict(
                provenance=provenance,
                timestamp=timestamp,
                last_full=-math.inf,
                boxes=deque(maxlen=32),
                inspected=deque(maxlen=32),
            )
            self._motion_regions[packet.stream_id] = state
        state["timestamp"] = timestamp
        state["sequence"] = evidence["sequence"]
        history = state["boxes"]
        while history and timestamp - history[0][0] > 0.75:
            history.popleft()
        boxes = motion.get("bboxes01")
        if not isinstance(boxes, (list, tuple)):
            history.clear()
            return full, "invalid_motion"
        # Legacy producers do not distinguish a full list from discarded moving objects.
        truncated = motion.get("bboxes_truncated")
        if truncated is not None and type(truncated) is not bool:
            history.clear()
            return full, "invalid_motion"
        if truncated or len(boxes) > 6 or (len(boxes) == 6 and truncated is None):
            history.clear()
            return full, "distributed_motion"
        current = []
        for box in boxes:
            if (
                not isinstance(box, (list, tuple))
                or len(box) != 4
                or any(type(v) not in (float, int) or not math.isfinite(v) for v in box)
                or not (0 <= box[0] < box[2] <= 1 and 0 <= box[1] < box[3] <= 1)
            ):
                history.clear()
                return full, "invalid_motion"
            current.append(box)
        if current:
            history.append((timestamp, tuple(tuple(box) for box in current)))
        elif not motion.get("hold_active"):
            history.clear()
        # A global observation replaces a crop, never adds an inference.
        if timestamp - state["last_full"] >= 1.0:
            state["last_full"] = timestamp
            return full, "global_observation"
        if not history:
            return full, "no_recent_motion"
        candidates = {box for _, boxes in history for box in boxes}
        union = (
            min(b[0] for b in candidates),
            min(b[1] for b in candidates),
            max(b[2] for b in candidates),
            max(b[3] for b in candidates),
        )
        region = self._padded_motion_region(union, width, height)
        if region == full:
            if any(self._padded_motion_region(box, width, height) == full for box in candidates):
                return full, "distributed_motion"

            def last_inspected(box):
                return max(
                    (
                        at for at, prior in state["inspected"]
                        if prior[0] <= box[0] and prior[1] <= box[1]
                        and prior[2] >= box[2] and prior[3] >= box[3]
                    ),
                    default=-math.inf,
                )

            # Rotate separated regions; vegetation must not monopolize local resolution.
            selected = min(candidates, key=lambda box: (last_inspected(box), box))
            region = self._padded_motion_region(selected, width, height)
        state["inspected"].append((timestamp, region))
        return region, "motion"

    def _snapshot_issue(self, packet: Packet, binding: ImageCropSnapshotBinding) -> str | None:
        # PTZ requires a separate, observed pose binding, not decoder continuity.
        if "pan_tilt_zoom_state" in packet.payload:
            return "ext.cameras.cat.regionPtzUnavailable"
        if (
            resolve_source_device_id(packet) != binding.camera_id
            or resolve_source_id(packet) != binding.source_id
        ):
            return "ext.cameras.cat.regionReconfirm"
        name, frame = _resolve_input_image(
            packet, input_artifact_name=self._config.input_artifact_name
        )
        if getattr(frame, "shape", ())[:2] != (binding.height, binding.width):
            return "ext.cameras.cat.regionReconfirm"
        artifact = packet.artifacts.get(name)
        geometry = artifact.metadata.get("image_geometry") if artifact is not None else None
        evidence = packet.payload.get("capture_evidence")
        if not isinstance(geometry, dict) or not isinstance(evidence, dict):
            return "ext.cameras.cat.regionReconfirm"
        matches = (
            evidence.get("capture_instance") == binding.capture_instance
            and type(evidence.get("generation")) is int
            and evidence["generation"] == binding.generation
            and geometry.get("capture_evidence") == evidence
            and geometry.get("source_size") == [binding.width, binding.height]
            and geometry.get("image_size") == [binding.width, binding.height]
            and geometry.get("to_source") == [[1, 0, 0], [0, 1, 0], [0, 0, 1]]
        )
        return None if matches else "ext.cameras.cat.regionReconfirm"

    async def process_packet(self, packet: Packet, context) -> list[Packet]:  # noqa: ANN001, ARG002
        if self._config.region_mode == "motion" and packet.lifecycle == Lifecycle.CLOSE:
            self._motion_regions.pop(packet.stream_id, None)
            return [packet]
        binding = self._config.snapshot_binding
        if binding is not None:
            issue = self._snapshot_issue(packet, binding)
            metrics = getattr(context, "metrics", None)
            if metrics is not None:
                metrics.unavailable_reason = issue
                if issue is not None:
                    metrics.dropped_packets += 1
            if issue is not None:
                return []
        packet = _ensure_original_artifact(packet)
        selected_name, frame = _resolve_input_image(
            packet,
            input_artifact_name=self._config.input_artifact_name,
        )
        if frame is None:
            return [packet]
        if isinstance(frame, (bytes, bytearray, memoryview)):
            return [packet]

        snapshot_store = getattr(self._dependencies, "pipeline_snapshot_store", None)
        if snapshot_store is not None and packet.lifecycle != Lifecycle.CLOSE:
            camera_id = str(
                packet.payload.get("camera_id") or packet.metadata.get("camera_id") or ""
            ).strip()
            source_id = camera_id or str(packet.stream_id or "").strip() or "-"
            occurrences = getattr(context, "stats_node_occurrences", None)
            if isinstance(occurrences, (list, tuple)) and occurrences:
                for pipeline_name, node_id in occurrences:
                    snapshot_store.schedule_input_snapshot(
                        context=context,
                        packet_created_at=float(packet.created_at),
                        pipeline_name=str(pipeline_name or ""),
                        node_id=str(node_id or ""),
                        source_id=source_id,
                        image=frame,
                        interval_seconds=60.0,
                        fmt="png",
                        jpeg_quality=85,
                    )
            else:
                snapshot_store.schedule_input_snapshot(
                    context=context,
                    packet_created_at=float(packet.created_at),
                    pipeline_name=str(getattr(context, "pipeline_name", "") or ""),
                    node_id=str(getattr(context, "node_id", "") or ""),
                    source_id=source_id,
                    image=frame,
                    interval_seconds=60.0,
                    fmt="png",
                    jpeg_quality=85,
                )

        shape = getattr(frame, "shape", None)
        if not shape or len(shape) < 2:
            return [packet]
        try:
            height = int(shape[0])
            width = int(shape[1])
        except Exception:
            return [packet]
        if height <= 1 or width <= 1:
            return [packet]

        left = float(self._config.left)
        top = float(self._config.top)
        right = float(self._config.right)
        bottom = float(self._config.bottom)

        if self._config.units == "pixels":
            bbox01_current = _normalize_bbox01(
                (
                    left / float(width),
                    top / float(height),
                    right / float(width),
                    bottom / float(height),
                ),
            )
        else:
            bbox01_current = _normalize_bbox01(
                (
                    left / 100.0,
                    top / 100.0,
                    right / 100.0,
                    bottom / 100.0,
                ),
            )

        if self._config.region_mode == "motion":
            bbox01_current, reason = self._motion_region(packet, selected_name, width, height)
            rectangle = _bbox01_to_px(bbox01_current, width=width, height=height)
            area_ratio = ((rectangle[2] - rectangle[0]) * (rectangle[3] - rectangle[1])) / (width * height)
            observe = getattr(context, "observe_telemetry_numeric", None)
            if callable(observe):
                observe("camera.crop.area_ratio", area_ratio)
                observe("camera.crop.unverified_motion", float(reason == "unverified_motion"))
            payload = dict(packet.payload)
            payload["image_region"] = {
                "artifact_name": selected_name,
                "bbox_px": list(rectangle),
                "image_geometry": packet.artifacts[selected_name].metadata.get("image_geometry"),
                "capture_evidence": packet.payload.get("capture_evidence"),
                "frame_ts": packet.payload.get("frame_ts"),
                "reason": reason,
                "area_ratio": area_ratio,
            }
            return [replace(packet, payload=payload)]

        crop = _crop_bbox01(
            image=frame, bbox01=bbox01_current, min_crop_size_px=self._config.min_crop_size_px
        )
        if crop is None:
            if binding is not None and metrics is not None:
                metrics.unavailable_reason = "ext.cameras.cat.regionReconfirm"
                metrics.dropped_packets += 1
            return [] if binding is not None else [packet]

        base_bbox01 = (0.0, 0.0, 1.0, 1.0)
        existing_crop = packet.payload.get("frame_crop")
        if isinstance(existing_crop, dict):
            raw = existing_crop.get("bbox01")
            if isinstance(raw, (list, tuple)) and len(raw) >= 4:
                try:
                    values = [float(raw[0]), float(raw[1]), float(raw[2]), float(raw[3])]
                except Exception:
                    values = []
                if values:
                    base_bbox01 = _normalize_bbox01((values[0], values[1], values[2], values[3]))

        base_x1, base_y1, base_x2, base_y2 = base_bbox01
        base_w = max(0.0, base_x2 - base_x1)
        base_h = max(0.0, base_y2 - base_y1)
        cur_x1, cur_y1, cur_x2, cur_y2 = bbox01_current
        bbox01_total = _normalize_bbox01(
            (
                base_x1 + (cur_x1 * base_w),
                base_y1 + (cur_y1 * base_h),
                base_x1 + (cur_x2 * base_w),
                base_y1 + (cur_y2 * base_h),
            ),
        )

        artifact_meta: dict[str, Any] = {
            "source": "camera.image_crop",
            "source_artifact_name": selected_name,
            "bbox01_current": list(bbox01_current),
            "bbox01_total": list(bbox01_total),
            "units": str(self._config.units),
            "left": float(self._config.left),
            "top": float(self._config.top),
            "right": float(self._config.right),
            "bottom": float(self._config.bottom),
        }

        from toposync.runtime.pipelines.image_geometry import transformed_geometry

        left_pixel, top_pixel, _, _ = _bbox01_to_px(bbox01_current, width=width, height=height)
        artifact_meta.update(transformed_geometry(
            packet.artifacts.get(selected_name),
            [[1, 0, -left_pixel], [0, 1, -top_pixel], [0, 0, 1]], crop.shape[1], crop.shape[0]))

        artifact_meta["bbox_px_total"] = list(
            _bbox01_to_px(bbox01_total, width=width, height=height)
        )

        out = packet.with_artifact(
            Artifact(
                name=self._config.output_artifact_name,
                data=crop,
                mime_type="image/raw",
                metadata=artifact_meta,
            ),
        )

        payload = dict(out.payload)
        payload["frame_crop"] = {
            "bbox01": list(bbox01_total),
            "bbox01_current": list(bbox01_current),
            "units": str(self._config.units),
            "left": float(self._config.left),
            "top": float(self._config.top),
            "right": float(self._config.right),
            "bottom": float(self._config.bottom),
            "output_artifact_name": self._config.output_artifact_name,
        }

        if self._config.output_artifact_name == MAIN_ARTIFACT_NAME:
            cshape = getattr(crop, "shape", None)
            if cshape and len(cshape) >= 2:
                try:
                    payload["frame_height"] = int(cshape[0])
                    payload["frame_width"] = int(cshape[1])
                except Exception:
                    pass

        payload = _annotate_artifact_contract(
            payload,
            packet=out,
            input_artifact_name=self._config.input_artifact_name,
            selected_input_artifact_name=selected_name,
            latest_artifact_name=self._config.output_artifact_name,
        )
        return [replace(out, payload=payload)]


class ImagePrivacyRuntime(TransformOperatorRuntime):
    def __init__(self, config: dict[str, Any]) -> None:
        self._config = ImagePrivacyConfig.model_validate(config)

    async def process_packet(self, packet: Packet, context) -> list[Packet]:  # noqa: ANN001, ARG002
        packet = _ensure_original_artifact(packet)
        selected_name, image = _resolve_input_image(
            packet,
            input_artifact_name=self._config.input_artifact_name,
        )
        payload = dict(packet.payload)

        shape = getattr(image, "shape", None)
        if (
            image is None
            or isinstance(image, (bytes, bytearray, memoryview))
            or not shape
            or len(shape) < 2
        ):
            payload = _annotate_artifact_contract(
                payload,
                packet=packet,
                input_artifact_name=self._config.input_artifact_name,
                selected_input_artifact_name=selected_name,
            )
            return [replace(packet, payload=payload)]

        try:
            height = int(shape[0])
            width = int(shape[1])
        except Exception:
            payload = _annotate_artifact_contract(
                payload,
                packet=packet,
                input_artifact_name=self._config.input_artifact_name,
                selected_input_artifact_name=selected_name,
            )
            return [replace(packet, payload=payload)]
        if height <= 1 or width <= 1:
            payload = _annotate_artifact_contract(
                payload,
                packet=packet,
                input_artifact_name=self._config.input_artifact_name,
                selected_input_artifact_name=selected_name,
            )
            return [replace(packet, payload=payload)]

        if self._config.units == "pixels":
            bbox01 = _normalize_bbox01(
                (
                    float(self._config.left) / float(width),
                    float(self._config.top) / float(height),
                    float(self._config.right) / float(width),
                    float(self._config.bottom) / float(height),
                ),
            )
        else:
            bbox01 = _normalize_bbox01(
                (
                    float(self._config.left) / 100.0,
                    float(self._config.top) / 100.0,
                    float(self._config.right) / 100.0,
                    float(self._config.bottom) / 100.0,
                ),
            )

        px1, py1, px2, py2 = _bbox01_to_px(bbox01, width=width, height=height)
        if (px2 - px1) < int(self._config.min_region_size_px) or (py2 - py1) < int(
            self._config.min_region_size_px
        ):
            payload["frame_privacy"] = {
                "enabled": False,
                "bbox01": list(bbox01),
                "units": str(self._config.units),
                "left": float(self._config.left),
                "top": float(self._config.top),
                "right": float(self._config.right),
                "bottom": float(self._config.bottom),
                "effect": str(self._config.effect),
                "output_artifact_name": self._config.output_artifact_name,
            }
            payload = _annotate_artifact_contract(
                payload,
                packet=packet,
                input_artifact_name=self._config.input_artifact_name,
                selected_input_artifact_name=selected_name,
            )
            return [replace(packet, payload=payload)]

        effect = str(self._config.effect)
        preserve_alpha = bool(self._config.preserve_alpha)
        run_blocking = getattr(context, "run_blocking", None)
        if callable(run_blocking):
            redacted = await run_blocking(
                _apply_privacy_region_opencv,
                image,
                bbox01,
                effect=effect,
                preserve_alpha=preserve_alpha,
                min_region_size_px=int(self._config.min_region_size_px),
            )
        else:
            redacted = await asyncio.to_thread(
                _apply_privacy_region_opencv,
                image,
                bbox01,
                effect=effect,
                preserve_alpha=preserve_alpha,
                min_region_size_px=int(self._config.min_region_size_px),
            )
        if redacted is None:
            payload = _annotate_artifact_contract(
                payload,
                packet=packet,
                input_artifact_name=self._config.input_artifact_name,
                selected_input_artifact_name=selected_name,
            )
            return [replace(packet, payload=payload)]

        out = packet.with_artifact(
            Artifact(
                name=self._config.output_artifact_name,
                data=redacted,
                mime_type="image/raw",
                metadata={
                    **transformed_geometry(packet.artifacts.get(selected_name), [[1, 0, 0], [0, 1, 0], [0, 0, 1]], redacted.shape[1], redacted.shape[0]),
                    "source": "camera.image_privacy",
                    "source_artifact_name": selected_name,
                    "bbox01": list(bbox01),
                    "bbox_px": [int(px1), int(py1), int(px2), int(py2)],
                    "units": str(self._config.units),
                    "left": float(self._config.left),
                    "top": float(self._config.top),
                    "right": float(self._config.right),
                    "bottom": float(self._config.bottom),
                    "effect": effect,
                },
            ),
        )

        payload = dict(out.payload)
        payload["frame_privacy"] = {
            "enabled": True,
            "bbox01": list(bbox01),
            "bbox_px": [int(px1), int(py1), int(px2), int(py2)],
            "units": str(self._config.units),
            "left": float(self._config.left),
            "top": float(self._config.top),
            "right": float(self._config.right),
            "bottom": float(self._config.bottom),
            "effect": effect,
            "output_artifact_name": self._config.output_artifact_name,
        }

        if self._config.output_artifact_name == MAIN_ARTIFACT_NAME:
            redacted_shape = getattr(redacted, "shape", None)
            if redacted_shape and len(redacted_shape) >= 2:
                try:
                    payload["frame_height"] = int(redacted_shape[0])
                    payload["frame_width"] = int(redacted_shape[1])
                except Exception:
                    pass

        payload = _annotate_artifact_contract(
            payload,
            packet=out,
            input_artifact_name=self._config.input_artifact_name,
            selected_input_artifact_name=selected_name,
            latest_artifact_name=self._config.output_artifact_name,
        )
        return [replace(out, payload=payload)]


class ArtifactPrivacyRuntime(TransformOperatorRuntime):
    def __init__(self, config: dict[str, Any]) -> None:
        parsed = ArtifactPrivacyConfig.model_validate(config)
        self._config = parsed
        self._expr = SafeExpression.compile(parsed.expression) if parsed.expression else None

    def _matches(self, packet: Packet) -> bool:
        if not self._config.enabled:
            return False
        ok = True
        if self._expr is not None:
            ok = self._expr.evaluate(
                payload=packet.payload,
                metadata=packet.metadata,
                stream_id=packet.stream_id,
                lifecycle=packet.lifecycle.value,
                artifacts=set(packet.artifacts.keys()),
            )
        if self._config.invert:
            return not bool(ok)
        return bool(ok)

    def _resolve_requested_artifacts(self, packet: Packet) -> list[str]:
        out: list[str] = []
        seen: set[str] = set()
        for raw_name in self._config.artifact_names:
            artifact_name = normalize_artifact_name(str(raw_name or "").strip(), default="")
            if not artifact_name or artifact_name in seen:
                continue
            seen.add(artifact_name)
            out.append(artifact_name)
        return out

    async def process_packet(self, packet: Packet, context) -> list[Packet]:  # noqa: ANN001, ARG002
        if not self._matches(packet):
            return [packet]

        requested_artifact_names = self._resolve_requested_artifacts(packet)
        if not requested_artifact_names:
            return [packet]

        artifacts = dict(packet.artifacts)
        removed_artifact_names: list[str] = []
        for artifact_name in requested_artifact_names:
            if artifact_name not in artifacts:
                continue
            artifacts.pop(artifact_name, None)
            removed_artifact_names.append(artifact_name)

        payload = dict(packet.payload)
        payload["artifact_privacy"] = {
            "applied": True,
            "matched": True,
            "mode": "strip",
            "requested_artifact_names": requested_artifact_names,
            "removed_artifact_names": removed_artifact_names,
        }

        metadata = dict(packet.metadata)
        metadata["artifact_privacy"] = {
            "applied": True,
            "mode": "strip",
            "removed_artifact_names": removed_artifact_names,
        }
        return [replace(packet, payload=payload, artifacts=artifacts, metadata=metadata)]


class ImagePerspectiveCropRuntime(TransformOperatorRuntime):
    def __init__(self, config: dict[str, Any], dependencies: PipelineRuntimeDependencies) -> None:
        self._config = ImagePerspectiveCropConfig.model_validate(config)
        self._dependencies = dependencies

    async def process_packet(self, packet: Packet, context) -> list[Packet]:  # noqa: ANN001
        packet = _ensure_original_artifact(packet)
        selected_name, frame = _resolve_input_image(
            packet,
            input_artifact_name=self._config.input_artifact_name,
        )
        if frame is None:
            return [packet]
        if isinstance(frame, (bytes, bytearray, memoryview)):
            return [packet]

        snapshot_store = getattr(self._dependencies, "pipeline_snapshot_store", None)
        if snapshot_store is not None and packet.lifecycle != Lifecycle.CLOSE:
            camera_id = str(
                packet.payload.get("camera_id") or packet.metadata.get("camera_id") or ""
            ).strip()
            source_id = camera_id or str(packet.stream_id or "").strip() or "-"
            occurrences = getattr(context, "stats_node_occurrences", None)
            if isinstance(occurrences, (list, tuple)) and occurrences:
                for pipeline_name, node_id in occurrences:
                    snapshot_store.schedule_input_snapshot(
                        context=context,
                        packet_created_at=float(packet.created_at),
                        pipeline_name=str(pipeline_name or ""),
                        node_id=str(node_id or ""),
                        source_id=source_id,
                        image=frame,
                        interval_seconds=60.0,
                        fmt="png",
                        jpeg_quality=85,
                    )
            else:
                snapshot_store.schedule_input_snapshot(
                    context=context,
                    packet_created_at=float(packet.created_at),
                    pipeline_name=str(getattr(context, "pipeline_name", "") or ""),
                    node_id=str(getattr(context, "node_id", "") or ""),
                    source_id=source_id,
                    image=frame,
                    interval_seconds=60.0,
                    fmt="png",
                    jpeg_quality=85,
                )

        shape = getattr(frame, "shape", None)
        if not shape or len(shape) < 2:
            return [packet]
        try:
            src_h = int(shape[0])
            src_w = int(shape[1])
        except Exception:
            return [packet]
        if src_h <= 1 or src_w <= 1:
            return [packet]

        points_px = _points_to_pixels(
            list(self._config.points),
            units=str(self._config.units),
            width=src_w,
            height=src_h,
        )
        if points_px is None:
            return [packet]

        ordered = _order_quad_points(points_px)
        if ordered is None:
            return [packet]

        size = _resolve_perspective_output_size(
            ordered,
            output_ratio_preset=str(self._config.output_ratio_preset),
            min_output_edge_px=int(self._config.min_output_edge_px),
            max_output_edge_px=int(self._config.max_output_edge_px),
        )
        if size is None:
            return [packet]
        dst_w, dst_h = size

        run_blocking = getattr(context, "run_blocking", None)
        if callable(run_blocking):
            result = await run_blocking(
                _warp_perspective_opencv,
                frame,
                ordered,
                dst_w,
                dst_h,
                interpolation=str(self._config.interpolation),
                border_mode=str(self._config.border_mode),
                border_value=int(self._config.border_value),
            )
        else:
            result = _warp_perspective_opencv(
                frame,
                ordered,
                dst_w,
                dst_h,
                interpolation=str(self._config.interpolation),
                border_mode=str(self._config.border_mode),
                border_value=int(self._config.border_value),
            )

        from toposync.runtime.pipelines.image_geometry import transformed_geometry

        warped = result.get("image")
        if warped is None:
            return [packet]

        out = packet.with_artifact(
            Artifact(
                name=self._config.output_artifact_name,
                data=warped,
                mime_type="image/raw",
                metadata={
                    "source": "camera.image_perspective_crop",
                    **transformed_geometry(packet.artifacts.get(selected_name), result["homography"], dst_w, dst_h),
                    "source_artifact_name": selected_name,
                    "units": str(self._config.units),
                    "points": [list(p) for p in self._config.points],
                    "ordered_points_px": [list(p) for p in ordered],
                    "output_size_px": [int(dst_w), int(dst_h)],
                    "output_ratio_preset": str(self._config.output_ratio_preset),
                    "interpolation": str(self._config.interpolation),
                    "border_mode": str(self._config.border_mode),
                    "border_value": int(self._config.border_value),
                },
            ),
        )

        payload = dict(out.payload)
        payload["frame_warp"] = {
            "kind": "perspective",
            "source": "camera.image_perspective_crop",
            "units": str(self._config.units),
            "points": [list(p) for p in self._config.points],
            "ordered_points_px": [list(p) for p in ordered],
            "source_frame_width": int(src_w),
            "source_frame_height": int(src_h),
            "dest_frame_width": int(dst_w),
            "dest_frame_height": int(dst_h),
            "homography": result.get("homography"),
            "homography_inv": result.get("homography_inv"),
            "output_ratio_preset": str(self._config.output_ratio_preset),
            "interpolation": str(self._config.interpolation),
            "border_mode": str(self._config.border_mode),
            "border_value": int(self._config.border_value),
            "output_artifact_name": self._config.output_artifact_name,
        }

        if self._config.output_artifact_name == MAIN_ARTIFACT_NAME:
            wshape = getattr(warped, "shape", None)
            if wshape and len(wshape) >= 2:
                try:
                    payload["frame_height"] = int(wshape[0])
                    payload["frame_width"] = int(wshape[1])
                except Exception:
                    pass

        payload = _annotate_artifact_contract(
            payload,
            packet=out,
            input_artifact_name=self._config.input_artifact_name,
            selected_input_artifact_name=selected_name,
            latest_artifact_name=self._config.output_artifact_name,
        )
        return [replace(out, payload=payload)]


class ImageAdjustRuntime(TransformOperatorRuntime):
    def __init__(self, config: dict[str, Any]) -> None:
        self._config = ImageAdjustConfig.model_validate(config)

    async def process_packet(self, packet: Packet, context) -> list[Packet]:  # noqa: ANN001, ARG002
        packet = _ensure_original_artifact(packet)
        selected_name, image = _resolve_input_image(
            packet,
            input_artifact_name=self._config.input_artifact_name,
        )
        if image is None:
            payload = _annotate_artifact_contract(
                packet.payload,
                packet=packet,
                input_artifact_name=self._config.input_artifact_name,
                selected_input_artifact_name=selected_name,
            )
            return [replace(packet, payload=payload)]

        if isinstance(image, (bytes, bytearray, memoryview)):
            return [packet]

        from toposync.runtime.pipelines.image_geometry import transformed_geometry

        saturation = float(self._config.saturation)
        brightness = float(self._config.brightness)
        contrast = float(self._config.contrast)
        gamma = float(self._config.gamma)
        preserve_alpha = bool(self._config.preserve_alpha)
        run_blocking = getattr(context, "run_blocking", None)
        if callable(run_blocking):
            bgr = await run_blocking(
                _adjust_image_opencv,
                image,
                saturation=saturation,
                brightness=brightness,
                contrast=contrast,
                gamma=gamma,
                preserve_alpha=preserve_alpha,
            )
        else:
            bgr = await asyncio.to_thread(
                _adjust_image_opencv,
                image,
                saturation=saturation,
                brightness=brightness,
                contrast=contrast,
                gamma=gamma,
                preserve_alpha=preserve_alpha,
            )
        if bgr is None:
            return [packet]

        out = packet.with_artifact(
            Artifact(
                name=self._config.output_artifact_name,
                data=bgr,
                mime_type="image/raw",
                metadata={
                    "source_artifact_name": selected_name,
                    **transformed_geometry(packet.artifacts.get(selected_name), [[1, 0, 0], [0, 1, 0], [0, 0, 1]], bgr.shape[1], bgr.shape[0]),
                    "saturation": float(saturation),
                    "brightness": float(brightness),
                    "contrast": float(contrast),
                    "gamma": float(gamma),
                },
            ),
        )

        payload = dict(out.payload)
        if self._config.output_artifact_name == MAIN_ARTIFACT_NAME:
            shape = getattr(bgr, "shape", None)
            if shape and len(shape) >= 2:
                try:
                    payload["frame_height"] = int(shape[0])
                    payload["frame_width"] = int(shape[1])
                except Exception:
                    pass

        payload = _annotate_artifact_contract(
            payload,
            packet=out,
            input_artifact_name=self._config.input_artifact_name,
            selected_input_artifact_name=selected_name,
            latest_artifact_name=self._config.output_artifact_name,
        )
        return [replace(out, payload=payload)]


def _adjust_image_opencv(
    image: Any,
    *,
    saturation: float,
    brightness: float,
    contrast: float,
    gamma: float,
    preserve_alpha: bool,
) -> Any | None:
    try:
        import cv2  # type: ignore
        import numpy as np  # type: ignore
    except Exception as exc:  # noqa: BLE001
        raise RuntimeError("camera.image_adjust requires opencv-python-headless and numpy") from exc

    arr = np.asarray(image)
    if arr.size == 0:
        return None
    if arr.dtype != np.uint8:
        arr = arr.astype(np.uint8, copy=False)
    if arr.ndim == 2:
        arr = cv2.cvtColor(arr, cv2.COLOR_GRAY2BGR)
    elif arr.ndim != 3:
        return None

    alpha: Any | None = None
    if int(arr.shape[2]) == 4 and preserve_alpha:
        alpha = arr[..., 3].copy()
        arr = arr[..., :3]
    elif int(arr.shape[2]) != 3:
        return None

    bgr = np.ascontiguousarray(arr)

    if float(saturation) != 1.0:
        hsv = cv2.cvtColor(bgr, cv2.COLOR_BGR2HSV).astype(np.float32)
        hsv[..., 1] = np.clip(hsv[..., 1] * float(saturation), 0.0, 255.0)
        bgr = cv2.cvtColor(hsv.astype(np.uint8), cv2.COLOR_HSV2BGR)

    if float(contrast) != 1.0 or float(brightness) != 0.0 or float(gamma) != 1.0:
        f = bgr.astype(np.float32) / 255.0
        if float(contrast) != 1.0:
            f = (f - 0.5) * float(contrast) + 0.5
        if float(brightness) != 0.0:
            f = f + float(brightness)
        f = np.clip(f, 0.0, 1.0)
        if float(gamma) != 1.0 and float(gamma) > 0.0:
            f = np.power(f, 1.0 / float(gamma))
        bgr = np.clip(np.round(f * 255.0), 0.0, 255.0).astype(np.uint8)

    if alpha is not None:
        try:
            bgr = np.dstack([bgr, alpha])
        except Exception:
            pass
    return bgr


def _apply_privacy_region_opencv(
    image: Any,
    bbox01: tuple[float, float, float, float],
    *,
    effect: str,
    preserve_alpha: bool,
    min_region_size_px: int,
) -> Any | None:
    try:
        import cv2  # type: ignore
        import numpy as np  # type: ignore
    except Exception as exc:  # noqa: BLE001
        raise RuntimeError(
            "camera.image_privacy requires opencv-python-headless and numpy"
        ) from exc

    arr = np.asarray(image)
    if arr.size == 0:
        return None
    if arr.dtype != np.uint8:
        arr = arr.astype(np.uint8, copy=False)

    original_ndim = int(arr.ndim)
    original_channels = int(arr.shape[2]) if original_ndim == 3 else 1
    if original_ndim == 2:
        working = cv2.cvtColor(arr, cv2.COLOR_GRAY2BGR)
    elif original_ndim == 3 and original_channels == 4:
        working = np.ascontiguousarray(arr[..., :3])
    elif original_ndim == 3 and original_channels == 3:
        working = np.ascontiguousarray(arr)
    else:
        return None

    alpha: Any | None = None
    if original_ndim == 3 and original_channels == 4 and preserve_alpha:
        alpha = np.ascontiguousarray(arr[..., 3])

    height = int(working.shape[0])
    width = int(working.shape[1])
    if width <= 1 or height <= 1:
        return None

    px1, py1, px2, py2 = _bbox01_to_px(bbox01, width=width, height=height)
    if (px2 - px1) < int(min_region_size_px) or (py2 - py1) < int(min_region_size_px):
        return None

    out = working.copy()
    roi = out[py1:py2, px1:px2]
    if roi.size == 0:
        return None

    normalized_effect = str(effect or "").strip().lower() or "blur_medium"
    if normalized_effect == "black":
        roi[...] = 0
    elif normalized_effect == "white":
        roi[...] = 255
    elif normalized_effect == "gray":
        roi[...] = 128
    elif normalized_effect in {"blur_medium", "blur_high"}:
        sigma = 8.0 if normalized_effect == "blur_medium" else 16.0
        blurred = cv2.GaussianBlur(roi, (0, 0), sigmaX=sigma, sigmaY=sigma)
        roi[...] = blurred
    else:
        return None

    if original_ndim == 2:
        return cv2.cvtColor(out, cv2.COLOR_BGR2GRAY)
    if alpha is not None:
        try:
            return np.dstack([out, alpha])
        except Exception:
            return out
    return out


class LocalContrastCLAHERuntime(TransformOperatorRuntime):
    def __init__(self, config: dict[str, Any]) -> None:
        self._config = LocalContrastCLAHEConfig.model_validate(config)

    async def process_packet(self, packet: Packet, context) -> list[Packet]:  # noqa: ANN001, ARG002
        packet = _ensure_original_artifact(packet)
        selected_name, image = _resolve_input_image(
            packet,
            input_artifact_name=self._config.input_artifact_name,
        )
        if image is None:
            payload = _annotate_artifact_contract(
                packet.payload,
                packet=packet,
                input_artifact_name=self._config.input_artifact_name,
                selected_input_artifact_name=selected_name,
            )
            return [replace(packet, payload=payload)]

        if isinstance(image, (bytes, bytearray, memoryview)):
            return [packet]

        run_blocking = getattr(context, "run_blocking", None)
        clip_limit = float(self._config.clip_limit)
        tile_grid_size = tuple(self._config.tile_grid_size)
        colorspace = str(self._config.colorspace)
        preserve_alpha = bool(self._config.preserve_alpha)
        if callable(run_blocking):
            out_image = await run_blocking(
                _clahe_image_opencv,
                image,
                clip_limit=clip_limit,
                tile_grid_size=tile_grid_size,
                colorspace=colorspace,
                preserve_alpha=preserve_alpha,
            )
        else:
            out_image = await asyncio.to_thread(
                _clahe_image_opencv,
                image,
                clip_limit=clip_limit,
                tile_grid_size=tile_grid_size,
                colorspace=colorspace,
                preserve_alpha=preserve_alpha,
            )

        if out_image is None:
            return [packet]

        out = packet.with_artifact(
            Artifact(
                name=self._config.output_artifact_name,
                data=out_image,
                mime_type="image/raw",
                metadata={
                    **transformed_geometry(packet.artifacts.get(selected_name), [[1, 0, 0], [0, 1, 0], [0, 0, 1]], out_image.shape[1], out_image.shape[0]),
                    "source_artifact_name": selected_name,
                    "clip_limit": float(clip_limit),
                    "tile_grid_size": [int(tile_grid_size[0]), int(tile_grid_size[1])],
                    "colorspace": str(colorspace),
                },
            ),
        )

        payload = dict(out.payload)
        shape = getattr(out_image, "shape", None)
        if self._config.output_artifact_name == MAIN_ARTIFACT_NAME:
            if shape and len(shape) >= 2:
                try:
                    payload["frame_height"] = int(shape[0])
                    payload["frame_width"] = int(shape[1])
                except Exception:
                    pass

        payload = _annotate_artifact_contract(
            payload,
            packet=out,
            input_artifact_name=self._config.input_artifact_name,
            selected_input_artifact_name=selected_name,
            latest_artifact_name=self._config.output_artifact_name,
        )
        return [replace(out, payload=payload)]


def _clahe_image_opencv(
    image: Any,
    *,
    clip_limit: float,
    tile_grid_size: tuple[int, int],
    colorspace: str,
    preserve_alpha: bool,
) -> Any | None:
    try:
        import cv2  # type: ignore
        import numpy as np  # type: ignore
    except Exception as exc:  # noqa: BLE001
        raise RuntimeError(
            "camera.local_contrast_clahe requires opencv-python-headless and numpy"
        ) from exc

    arr = np.asarray(image)
    if arr.size == 0:
        return None
    if arr.dtype != np.uint8:
        arr = arr.astype(np.uint8, copy=False)

    alpha: Any | None = None
    if arr.ndim == 3 and int(arr.shape[2]) == 4 and preserve_alpha:
        alpha = arr[..., 3].copy()
        arr = arr[..., :3]

    clahe = cv2.createCLAHE(
        clipLimit=float(clip_limit), tileGridSize=(int(tile_grid_size[0]), int(tile_grid_size[1]))
    )

    if arr.ndim == 2:
        out = clahe.apply(np.ascontiguousarray(arr))
        if alpha is not None:
            try:
                out = np.dstack([out, alpha])
            except Exception:
                pass
        return out

    if arr.ndim != 3 or int(arr.shape[2]) != 3:
        return None

    bgr = np.ascontiguousarray(arr)
    key = str(colorspace or "").strip().lower()
    if key == "ycrcb":
        converted = cv2.cvtColor(bgr, cv2.COLOR_BGR2YCrCb)
        channels = list(cv2.split(converted))
        channels[0] = clahe.apply(channels[0])
        merged = cv2.merge(channels)
        out_bgr = cv2.cvtColor(merged, cv2.COLOR_YCrCb2BGR)
    else:
        converted = cv2.cvtColor(bgr, cv2.COLOR_BGR2LAB)
        channels = list(cv2.split(converted))
        channels[0] = clahe.apply(channels[0])
        merged = cv2.merge(channels)
        out_bgr = cv2.cvtColor(merged, cv2.COLOR_LAB2BGR)

    if alpha is not None:
        try:
            out_bgr = np.dstack([out_bgr, alpha])
        except Exception:
            pass
    return out_bgr


class UnsharpMaskRuntime(TransformOperatorRuntime):
    def __init__(self, config: dict[str, Any]) -> None:
        self._config = UnsharpMaskConfig.model_validate(config)

    async def process_packet(self, packet: Packet, context) -> list[Packet]:  # noqa: ANN001, ARG002
        packet = _ensure_original_artifact(packet)
        selected_name, image = _resolve_input_image(
            packet,
            input_artifact_name=self._config.input_artifact_name,
        )
        if image is None:
            payload = _annotate_artifact_contract(
                packet.payload,
                packet=packet,
                input_artifact_name=self._config.input_artifact_name,
                selected_input_artifact_name=selected_name,
            )
            return [replace(packet, payload=payload)]

        if isinstance(image, (bytes, bytearray, memoryview)):
            return [packet]

        run_blocking = getattr(context, "run_blocking", None)
        amount = float(self._config.amount)
        sigma = float(self._config.sigma)
        threshold = int(self._config.threshold)
        luma_only = bool(self._config.luma_only)
        preserve_alpha = bool(self._config.preserve_alpha)
        if callable(run_blocking):
            out_image = await run_blocking(
                _unsharp_mask_image_opencv,
                image,
                amount=amount,
                sigma=sigma,
                threshold=threshold,
                luma_only=luma_only,
                preserve_alpha=preserve_alpha,
            )
        else:
            out_image = await asyncio.to_thread(
                _unsharp_mask_image_opencv,
                image,
                amount=amount,
                sigma=sigma,
                threshold=threshold,
                luma_only=luma_only,
                preserve_alpha=preserve_alpha,
            )

        if out_image is None:
            return [packet]

        out = packet.with_artifact(
            Artifact(
                name=self._config.output_artifact_name,
                data=out_image,
                mime_type="image/raw",
                metadata={
                    **transformed_geometry(packet.artifacts.get(selected_name), [[1, 0, 0], [0, 1, 0], [0, 0, 1]], out_image.shape[1], out_image.shape[0]),
                    "source_artifact_name": selected_name,
                    "amount": float(amount),
                    "sigma": float(sigma),
                    "threshold": int(threshold),
                    "luma_only": bool(luma_only),
                },
            ),
        )

        payload = dict(out.payload)
        shape = getattr(out_image, "shape", None)
        if self._config.output_artifact_name == MAIN_ARTIFACT_NAME:
            if shape and len(shape) >= 2:
                try:
                    payload["frame_height"] = int(shape[0])
                    payload["frame_width"] = int(shape[1])
                except Exception:
                    pass

        payload = _annotate_artifact_contract(
            payload,
            packet=out,
            input_artifact_name=self._config.input_artifact_name,
            selected_input_artifact_name=selected_name,
            latest_artifact_name=self._config.output_artifact_name,
        )
        return [replace(out, payload=payload)]


def _unsharp_mask_image_opencv(
    image: Any,
    *,
    amount: float,
    sigma: float,
    threshold: int,
    luma_only: bool,
    preserve_alpha: bool,
) -> Any | None:
    try:
        import cv2  # type: ignore
        import numpy as np  # type: ignore
    except Exception as exc:  # noqa: BLE001
        raise RuntimeError("camera.unsharp_mask requires opencv-python-headless and numpy") from exc

    arr = np.asarray(image)
    if arr.size == 0:
        return None
    if arr.dtype != np.uint8:
        arr = arr.astype(np.uint8, copy=False)

    alpha: Any | None = None
    if arr.ndim == 3 and int(arr.shape[2]) == 4 and preserve_alpha:
        alpha = arr[..., 3].copy()
        arr = arr[..., :3]

    if arr.ndim == 2:
        src = np.ascontiguousarray(arr)
        blur = cv2.GaussianBlur(src, (0, 0), float(sigma))
        sharp = cv2.addWeighted(src, 1.0 + float(amount), blur, -float(amount), 0.0)
        if int(threshold) > 0:
            diff = cv2.absdiff(src, blur)
            mask = diff > int(threshold)
            out = src.copy()
            out[mask] = sharp[mask]
        else:
            out = sharp
        if alpha is not None:
            try:
                out = np.dstack([out, alpha])
            except Exception:
                pass
        return out

    if arr.ndim != 3 or int(arr.shape[2]) != 3:
        return None

    bgr = np.ascontiguousarray(arr)
    if bool(luma_only):
        ycc = cv2.cvtColor(bgr, cv2.COLOR_BGR2YCrCb)
        y, cr, cb = cv2.split(ycc)
        blur = cv2.GaussianBlur(y, (0, 0), float(sigma))
        sharp = cv2.addWeighted(y, 1.0 + float(amount), blur, -float(amount), 0.0)
        if int(threshold) > 0:
            diff = cv2.absdiff(y, blur)
            mask = diff > int(threshold)
            y_out = y.copy()
            y_out[mask] = sharp[mask]
        else:
            y_out = sharp
        merged = cv2.merge([y_out, cr, cb])
        out_bgr = cv2.cvtColor(merged, cv2.COLOR_YCrCb2BGR)
    else:
        blur = cv2.GaussianBlur(bgr, (0, 0), float(sigma))
        sharp = cv2.addWeighted(bgr, 1.0 + float(amount), blur, -float(amount), 0.0)
        if int(threshold) > 0:
            diff = cv2.absdiff(bgr, blur)
            mask = diff > int(threshold)
            out_bgr = bgr.copy()
            out_bgr[mask] = sharp[mask]
        else:
            out_bgr = sharp

    if alpha is not None:
        try:
            out_bgr = np.dstack([out_bgr, alpha])
        except Exception:
            pass
    return out_bgr


class DenoiseLumaRuntime(TransformOperatorRuntime):
    def __init__(self, config: dict[str, Any]) -> None:
        self._config = DenoiseLumaConfig.model_validate(config)

    async def process_packet(self, packet: Packet, context) -> list[Packet]:  # noqa: ANN001, ARG002
        packet = _ensure_original_artifact(packet)
        selected_name, image = _resolve_input_image(
            packet,
            input_artifact_name=self._config.input_artifact_name,
        )
        if image is None:
            payload = _annotate_artifact_contract(
                packet.payload,
                packet=packet,
                input_artifact_name=self._config.input_artifact_name,
                selected_input_artifact_name=selected_name,
            )
            return [replace(packet, payload=payload)]

        if isinstance(image, (bytes, bytearray, memoryview)):
            return [packet]

        run_blocking = getattr(context, "run_blocking", None)
        method = str(self._config.method)
        if callable(run_blocking):
            out_image = await run_blocking(
                _denoise_luma_image_opencv,
                image,
                method=method,
                bilateral_diameter=int(self._config.bilateral_diameter),
                bilateral_sigma_color=float(self._config.bilateral_sigma_color),
                bilateral_sigma_space=float(self._config.bilateral_sigma_space),
                nlmeans_h=float(self._config.nlmeans_h),
                nlmeans_template_window_size=int(self._config.nlmeans_template_window_size),
                nlmeans_search_window_size=int(self._config.nlmeans_search_window_size),
                preserve_alpha=bool(self._config.preserve_alpha),
            )
        else:
            out_image = await asyncio.to_thread(
                _denoise_luma_image_opencv,
                image,
                method=method,
                bilateral_diameter=int(self._config.bilateral_diameter),
                bilateral_sigma_color=float(self._config.bilateral_sigma_color),
                bilateral_sigma_space=float(self._config.bilateral_sigma_space),
                nlmeans_h=float(self._config.nlmeans_h),
                nlmeans_template_window_size=int(self._config.nlmeans_template_window_size),
                nlmeans_search_window_size=int(self._config.nlmeans_search_window_size),
                preserve_alpha=bool(self._config.preserve_alpha),
            )

        if out_image is None:
            return [packet]

        out = packet.with_artifact(
            Artifact(
                name=self._config.output_artifact_name,
                data=out_image,
                mime_type="image/raw",
                metadata={
                    **transformed_geometry(packet.artifacts.get(selected_name), [[1, 0, 0], [0, 1, 0], [0, 0, 1]], out_image.shape[1], out_image.shape[0]),
                    "source_artifact_name": selected_name,
                    "method": str(method),
                    "bilateral_diameter": int(self._config.bilateral_diameter),
                    "bilateral_sigma_color": float(self._config.bilateral_sigma_color),
                    "bilateral_sigma_space": float(self._config.bilateral_sigma_space),
                    "nlmeans_h": float(self._config.nlmeans_h),
                },
            ),
        )

        payload = dict(out.payload)
        shape = getattr(out_image, "shape", None)
        if self._config.output_artifact_name == MAIN_ARTIFACT_NAME:
            if shape and len(shape) >= 2:
                try:
                    payload["frame_height"] = int(shape[0])
                    payload["frame_width"] = int(shape[1])
                except Exception:
                    pass

        payload = _annotate_artifact_contract(
            payload,
            packet=out,
            input_artifact_name=self._config.input_artifact_name,
            selected_input_artifact_name=selected_name,
            latest_artifact_name=self._config.output_artifact_name,
        )
        return [replace(out, payload=payload)]


def _denoise_luma_image_opencv(
    image: Any,
    *,
    method: str,
    bilateral_diameter: int,
    bilateral_sigma_color: float,
    bilateral_sigma_space: float,
    nlmeans_h: float,
    nlmeans_template_window_size: int,
    nlmeans_search_window_size: int,
    preserve_alpha: bool,
) -> Any | None:
    try:
        import cv2  # type: ignore
        import numpy as np  # type: ignore
    except Exception as exc:  # noqa: BLE001
        raise RuntimeError("camera.denoise_luma requires opencv-python-headless and numpy") from exc

    arr = np.asarray(image)
    if arr.size == 0:
        return None
    if arr.dtype != np.uint8:
        arr = arr.astype(np.uint8, copy=False)

    alpha: Any | None = None
    if arr.ndim == 3 and int(arr.shape[2]) == 4 and preserve_alpha:
        alpha = arr[..., 3].copy()
        arr = arr[..., :3]

    key = str(method or "").strip().lower()
    if arr.ndim == 2:
        gray = np.ascontiguousarray(arr)
        if key == "nlmeans":
            out = cv2.fastNlMeansDenoising(
                gray,
                None,
                float(nlmeans_h),
                int(nlmeans_template_window_size),
                int(nlmeans_search_window_size),
            )
        else:
            out = cv2.bilateralFilter(
                gray,
                d=int(bilateral_diameter),
                sigmaColor=float(bilateral_sigma_color),
                sigmaSpace=float(bilateral_sigma_space),
            )
        if alpha is not None:
            try:
                out = np.dstack([out, alpha])
            except Exception:
                pass
        return out

    if arr.ndim != 3 or int(arr.shape[2]) != 3:
        return None

    bgr = np.ascontiguousarray(arr)
    ycc = cv2.cvtColor(bgr, cv2.COLOR_BGR2YCrCb)
    y, cr, cb = cv2.split(ycc)
    if key == "nlmeans":
        y_out = cv2.fastNlMeansDenoising(
            y,
            None,
            float(nlmeans_h),
            int(nlmeans_template_window_size),
            int(nlmeans_search_window_size),
        )
    else:
        y_out = cv2.bilateralFilter(
            y,
            d=int(bilateral_diameter),
            sigmaColor=float(bilateral_sigma_color),
            sigmaSpace=float(bilateral_sigma_space),
        )
    merged = cv2.merge([y_out, cr, cb])
    out_bgr = cv2.cvtColor(merged, cv2.COLOR_YCrCb2BGR)
    if alpha is not None:
        try:
            out_bgr = np.dstack([out_bgr, alpha])
        except Exception:
            pass
    return out_bgr


class AutoGammaRuntime(TransformOperatorRuntime):
    def __init__(self, config: dict[str, Any]) -> None:
        self._config = AutoGammaConfig.model_validate(config)
        self._gamma_by_stream: dict[str, float] = {}

    async def process_packet(self, packet: Packet, context) -> list[Packet]:  # noqa: ANN001
        packet = _ensure_original_artifact(packet)
        selected_name, image = _resolve_input_image(
            packet,
            input_artifact_name=self._config.input_artifact_name,
        )
        if image is None:
            payload = _annotate_artifact_contract(
                packet.payload,
                packet=packet,
                input_artifact_name=self._config.input_artifact_name,
                selected_input_artifact_name=selected_name,
            )
            return [replace(packet, payload=payload)]

        if isinstance(image, (bytes, bytearray, memoryview)):
            return [packet]

        stream_key = str(packet.stream_id or "").strip() or "stream"
        prev_gamma = float(self._gamma_by_stream.get(stream_key, 1.0))

        run_blocking = getattr(context, "run_blocking", None)
        if callable(run_blocking):
            result = await run_blocking(
                _auto_gamma_image_opencv,
                image,
                prev_gamma=prev_gamma,
                measurement=str(self._config.measurement),
                target_luma=float(self._config.target_luma),
                min_gamma=float(self._config.min_gamma),
                max_gamma=float(self._config.max_gamma),
                smoothing=float(self._config.smoothing),
                epsilon=float(self._config.epsilon),
                preserve_alpha=bool(self._config.preserve_alpha),
            )
        else:
            result = await asyncio.to_thread(
                _auto_gamma_image_opencv,
                image,
                prev_gamma=prev_gamma,
                measurement=str(self._config.measurement),
                target_luma=float(self._config.target_luma),
                min_gamma=float(self._config.min_gamma),
                max_gamma=float(self._config.max_gamma),
                smoothing=float(self._config.smoothing),
                epsilon=float(self._config.epsilon),
                preserve_alpha=bool(self._config.preserve_alpha),
            )

        if not isinstance(result, dict):
            return [packet]
        out_image = result.get("image")
        if out_image is None:
            return [packet]

        gamma_next = float(result.get("gamma") or prev_gamma)
        self._gamma_by_stream[stream_key] = gamma_next
        if packet.lifecycle == Lifecycle.CLOSE:
            self._gamma_by_stream.pop(stream_key, None)

        out = packet.with_artifact(
            Artifact(
                name=self._config.output_artifact_name,
                data=out_image,
                mime_type="image/raw",
                metadata={
                    **transformed_geometry(packet.artifacts.get(selected_name), [[1, 0, 0], [0, 1, 0], [0, 0, 1]], out_image.shape[1], out_image.shape[0]),
                    "source_artifact_name": selected_name,
                    "measurement": str(self._config.measurement),
                    "target_luma": float(self._config.target_luma),
                    "measured_luma": float(result.get("measured_luma") or 0.0),
                    "gamma_raw": float(result.get("gamma_raw") or 1.0),
                    "gamma": float(gamma_next),
                    "smoothing": float(self._config.smoothing),
                },
            ),
        )

        payload = dict(out.payload)
        shape = getattr(out_image, "shape", None)
        if self._config.output_artifact_name == MAIN_ARTIFACT_NAME:
            if shape and len(shape) >= 2:
                try:
                    payload["frame_height"] = int(shape[0])
                    payload["frame_width"] = int(shape[1])
                except Exception:
                    pass

        payload = _annotate_artifact_contract(
            payload,
            packet=out,
            input_artifact_name=self._config.input_artifact_name,
            selected_input_artifact_name=selected_name,
            latest_artifact_name=self._config.output_artifact_name,
        )
        return [replace(out, payload=payload)]


def _auto_gamma_image_opencv(
    image: Any,
    *,
    prev_gamma: float,
    measurement: str,
    target_luma: float,
    min_gamma: float,
    max_gamma: float,
    smoothing: float,
    epsilon: float,
    preserve_alpha: bool,
) -> dict[str, Any]:
    try:
        import cv2  # type: ignore
        import numpy as np  # type: ignore
    except Exception as exc:  # noqa: BLE001
        raise RuntimeError("camera.auto_gamma requires opencv-python-headless and numpy") from exc

    arr = np.asarray(image)
    if arr.size == 0:
        return {"image": None}
    if arr.dtype != np.uint8:
        arr = arr.astype(np.uint8, copy=False)

    alpha: Any | None = None
    if arr.ndim == 3 and int(arr.shape[2]) == 4 and preserve_alpha:
        alpha = arr[..., 3].copy()
        arr = arr[..., :3]

    if arr.ndim == 2:
        gray = np.ascontiguousarray(arr)
        bgr = cv2.cvtColor(gray, cv2.COLOR_GRAY2BGR)
    elif arr.ndim == 3 and int(arr.shape[2]) == 3:
        bgr = np.ascontiguousarray(arr)
        gray = cv2.cvtColor(bgr, cv2.COLOR_BGR2GRAY)
    else:
        return {"image": None}

    key = str(measurement or "").strip().lower()
    if key == "mean":
        measured = float(np.mean(gray)) / 255.0
    else:
        measured = float(np.percentile(gray, 50.0)) / 255.0

    eps = max(1e-6, min(0.1, float(epsilon)))
    measured = max(eps, min(1.0 - eps, measured))
    target = max(eps, min(1.0 - eps, float(target_luma)))

    gamma_raw = 1.0
    try:
        gamma_raw = float(math.log(measured) / math.log(target))
    except Exception:
        gamma_raw = 1.0
    if not math.isfinite(gamma_raw) or gamma_raw <= 0.0:
        gamma_raw = 1.0

    lo = float(min_gamma)
    hi = float(max_gamma)
    if hi < lo:
        lo, hi = hi, lo
    gamma_raw = max(lo, min(hi, gamma_raw))

    smooth = max(0.0, min(0.999, float(smoothing)))
    prev = float(prev_gamma)
    if not math.isfinite(prev) or prev <= 0.0:
        prev = 1.0
    prev = max(lo, min(hi, prev))
    gamma = (smooth * prev) + ((1.0 - smooth) * gamma_raw)
    gamma = max(lo, min(hi, gamma))

    f = bgr.astype(np.float32) / 255.0
    f = np.clip(f, 0.0, 1.0)
    if float(gamma) != 1.0:
        f = np.power(f, 1.0 / float(gamma))
    out_bgr = np.clip(np.round(f * 255.0), 0.0, 255.0).astype(np.uint8)
    if arr.ndim == 2:
        out = cv2.cvtColor(out_bgr, cv2.COLOR_BGR2GRAY)
    else:
        out = out_bgr
    if alpha is not None:
        try:
            out = np.dstack([out, alpha])
        except Exception:
            pass
    return {"image": out, "measured_luma": measured, "gamma_raw": gamma_raw, "gamma": gamma}


class GlobalStabilizeRuntime(TransformOperatorRuntime):
    def __init__(self, config: dict[str, Any]) -> None:
        self._config = GlobalStabilizeConfig.model_validate(config)
        self._reference_by_stream: dict[str, dict[str, Any]] = {}

    async def shutdown(self) -> None:
        self._reference_by_stream.clear()
        return None

    async def process_packet(self, packet: Packet, context) -> list[Packet]:  # noqa: ANN001
        packet = _ensure_original_artifact(packet)
        selected_name, image = _resolve_input_image(
            packet,
            input_artifact_name=self._config.input_artifact_name,
        )
        if image is None:
            payload = _annotate_artifact_contract(
                packet.payload,
                packet=packet,
                input_artifact_name=self._config.input_artifact_name,
                selected_input_artifact_name=selected_name,
            )
            return [replace(packet, payload=payload)]

        if isinstance(image, (bytes, bytearray, memoryview)):
            return [packet]

        stream_key = str(packet.stream_id or "").strip() or "stream"
        if bool(self._config.reset_on_lifecycle) and packet.lifecycle in (
            Lifecycle.OPEN,
            Lifecycle.CLOSE,
        ):
            self._reference_by_stream.pop(stream_key, None)

        state = self._reference_by_stream.get(stream_key) or {}
        reference_gray = state.get("reference_gray")
        prev_dx = float(state.get("dx") or 0.0)
        prev_dy = float(state.get("dy") or 0.0)

        run_blocking = getattr(context, "run_blocking", None)
        if callable(run_blocking):
            result = await run_blocking(
                _stabilize_global_translation_opencv,
                image,
                reference_gray=reference_gray,
                prev_dx=prev_dx,
                prev_dy=prev_dy,
                response_threshold=float(self._config.response_threshold),
                max_translation_px=float(self._config.max_translation_px),
                smoothing=float(self._config.smoothing),
                interpolation=str(self._config.interpolation),
                border_mode=str(self._config.border_mode),
                border_value=int(self._config.border_value),
                preserve_alpha=bool(self._config.preserve_alpha),
            )
        else:
            result = await asyncio.to_thread(
                _stabilize_global_translation_opencv,
                image,
                reference_gray=reference_gray,
                prev_dx=prev_dx,
                prev_dy=prev_dy,
                response_threshold=float(self._config.response_threshold),
                max_translation_px=float(self._config.max_translation_px),
                smoothing=float(self._config.smoothing),
                interpolation=str(self._config.interpolation),
                border_mode=str(self._config.border_mode),
                border_value=int(self._config.border_value),
                preserve_alpha=bool(self._config.preserve_alpha),
            )

        if not isinstance(result, dict):
            return [packet]
        out_image = result.get("image")
        reference_next = result.get("reference_gray")
        if out_image is None:
            return [packet]

        if reference_next is not None:
            self._reference_by_stream[stream_key] = {
                "reference_gray": reference_next,
                "dx": float(result.get("dx") or 0.0),
                "dy": float(result.get("dy") or 0.0),
            }

        if packet.lifecycle == Lifecycle.CLOSE:
            self._reference_by_stream.pop(stream_key, None)

        out = packet.with_artifact(
            Artifact(
                name=self._config.output_artifact_name,
                data=out_image,
                mime_type="image/raw",
                metadata={
                    **transformed_geometry(packet.artifacts.get(selected_name), [[1, 0, -float(result.get("dx") or 0)], [0, 1, -float(result.get("dy") or 0)], [0, 0, 1]], out_image.shape[1], out_image.shape[0]),
                    "source_artifact_name": selected_name,
                    "dx": float(result.get("dx") or 0.0),
                    "dy": float(result.get("dy") or 0.0),
                    "response": float(result.get("response") or 0.0),
                },
            ),
        )

        payload = dict(out.payload)
        shape = getattr(out_image, "shape", None)
        if self._config.output_artifact_name == MAIN_ARTIFACT_NAME:
            if shape and len(shape) >= 2:
                try:
                    payload["frame_height"] = int(shape[0])
                    payload["frame_width"] = int(shape[1])
                except Exception:
                    pass

        payload = _annotate_artifact_contract(
            payload,
            packet=out,
            input_artifact_name=self._config.input_artifact_name,
            selected_input_artifact_name=selected_name,
            latest_artifact_name=self._config.output_artifact_name,
        )
        return [replace(out, payload=payload)]


def _stabilize_global_translation_opencv(
    image: Any,
    *,
    reference_gray: Any | None,
    prev_dx: float,
    prev_dy: float,
    response_threshold: float,
    max_translation_px: float,
    smoothing: float,
    interpolation: str,
    border_mode: str,
    border_value: int,
    preserve_alpha: bool,
) -> dict[str, Any]:
    try:
        import cv2  # type: ignore
        import numpy as np  # type: ignore
    except Exception as exc:  # noqa: BLE001
        raise RuntimeError(
            "camera.global_stabilize requires opencv-python-headless and numpy"
        ) from exc

    arr = np.asarray(image)
    if arr.size == 0:
        return {"image": None, "reference_gray": reference_gray}
    if arr.dtype != np.uint8:
        arr = arr.astype(np.uint8, copy=False)

    alpha: Any | None = None
    if arr.ndim == 3 and int(arr.shape[2]) == 4 and preserve_alpha:
        alpha = arr[..., 3]
        bgr = np.ascontiguousarray(arr[..., :3])
        gray_u8 = cv2.cvtColor(bgr, cv2.COLOR_BGR2GRAY)
    elif arr.ndim == 3 and int(arr.shape[2]) == 3:
        bgr = np.ascontiguousarray(arr)
        gray_u8 = cv2.cvtColor(bgr, cv2.COLOR_BGR2GRAY)
    elif arr.ndim == 2:
        gray_u8 = np.ascontiguousarray(arr)
        bgr = cv2.cvtColor(gray_u8, cv2.COLOR_GRAY2BGR)
    else:
        return {"image": None, "reference_gray": reference_gray}

    gray_f = gray_u8.astype(np.float32)
    if reference_gray is None:
        return {"image": arr, "reference_gray": gray_f, "dx": 0.0, "dy": 0.0, "response": 0.0}

    ref = np.asarray(reference_gray)
    if ref.shape != gray_f.shape:
        return {"image": arr, "reference_gray": gray_f, "dx": 0.0, "dy": 0.0, "response": 0.0}

    try:
        shift, response = cv2.phaseCorrelate(ref.astype(np.float32, copy=False), gray_f)
        dx, dy = float(shift[0]), float(shift[1])
    except Exception:
        return {"image": arr, "reference_gray": gray_f, "dx": 0.0, "dy": 0.0, "response": 0.0}

    if not math.isfinite(dx) or not math.isfinite(dy):
        return {
            "image": arr,
            "reference_gray": gray_f,
            "dx": 0.0,
            "dy": 0.0,
            "response": float(response or 0.0),
        }

    resp = float(response or 0.0)
    if resp < float(response_threshold):
        return {"image": arr, "reference_gray": gray_f, "dx": 0.0, "dy": 0.0, "response": resp}

    limit = float(max_translation_px)
    if limit > 0.0 and math.hypot(dx, dy) > limit:
        return {"image": arr, "reference_gray": gray_f, "dx": 0.0, "dy": 0.0, "response": resp}

    smooth = max(0.0, min(0.999, float(smoothing)))
    dx_s = (smooth * float(prev_dx)) + ((1.0 - smooth) * dx)
    dy_s = (smooth * float(prev_dy)) + ((1.0 - smooth) * dy)

    interp = str(interpolation or "").strip().lower()
    if interp == "nearest":
        flags = cv2.INTER_NEAREST
    else:
        flags = cv2.INTER_LINEAR

    border = str(border_mode or "").strip().lower()
    if border == "replicate":
        bmode = cv2.BORDER_REPLICATE
    else:
        bmode = cv2.BORDER_CONSTANT

    M = np.asarray([[1.0, 0.0, -dx_s], [0.0, 1.0, -dy_s]], dtype=np.float32)
    h, w = int(gray_u8.shape[0]), int(gray_u8.shape[1])
    out_bgr = cv2.warpAffine(
        bgr, M, (w, h), flags=flags, borderMode=bmode, borderValue=int(border_value)
    )
    out_gray = cv2.warpAffine(
        gray_f, M, (w, h), flags=flags, borderMode=bmode, borderValue=float(border_value)
    )

    if arr.ndim == 2:
        out = cv2.cvtColor(out_bgr, cv2.COLOR_BGR2GRAY)
    else:
        out = out_bgr
        if alpha is not None:
            try:
                out_alpha = cv2.warpAffine(
                    alpha, M, (w, h), flags=flags, borderMode=bmode, borderValue=255
                )
                out = np.dstack([out_bgr, out_alpha])
            except Exception:
                pass

    return {"image": out, "reference_gray": out_gray, "dx": dx_s, "dy": dy_s, "response": resp}


class LensUndistortRuntime(TransformOperatorRuntime):
    def __init__(self, config: dict[str, Any]) -> None:
        self._config = LensUndistortConfig.model_validate(config)

    async def process_packet(self, packet: Packet, context) -> list[Packet]:  # noqa: ANN001, ARG002
        packet = _ensure_original_artifact(packet)
        selected_name, image = _resolve_input_image(
            packet,
            input_artifact_name=self._config.input_artifact_name,
        )
        if image is None:
            payload = _annotate_artifact_contract(
                packet.payload,
                packet=packet,
                input_artifact_name=self._config.input_artifact_name,
                selected_input_artifact_name=selected_name,
            )
            return [replace(packet, payload=payload)]

        if isinstance(image, (bytes, bytearray, memoryview)):
            return [packet]

        run_blocking = getattr(context, "run_blocking", None)
        if callable(run_blocking):
            result = await run_blocking(
                _undistort_image_opencv,
                image,
                camera_matrix=list(self._config.camera_matrix),
                dist_coeffs=list(self._config.dist_coeffs),
                alpha=float(self._config.alpha),
                use_optimal_new_camera_matrix=bool(self._config.use_optimal_new_camera_matrix),
                crop_to_valid_roi=bool(self._config.crop_to_valid_roi),
                interpolation=str(self._config.interpolation),
                border_mode=str(self._config.border_mode),
                border_value=int(self._config.border_value),
                preserve_alpha=bool(self._config.preserve_alpha),
            )
        else:
            result = await asyncio.to_thread(
                _undistort_image_opencv,
                image,
                camera_matrix=list(self._config.camera_matrix),
                dist_coeffs=list(self._config.dist_coeffs),
                alpha=float(self._config.alpha),
                use_optimal_new_camera_matrix=bool(self._config.use_optimal_new_camera_matrix),
                crop_to_valid_roi=bool(self._config.crop_to_valid_roi),
                interpolation=str(self._config.interpolation),
                border_mode=str(self._config.border_mode),
                border_value=int(self._config.border_value),
                preserve_alpha=bool(self._config.preserve_alpha),
            )

        if not isinstance(result, dict):
            return [packet]
        out_image = result.get("image")
        if out_image is None:
            return [packet]

        out = packet.with_artifact(
            Artifact(
                name=self._config.output_artifact_name,
                data=out_image,
                mime_type="image/raw",
                metadata={
                    "source_artifact_name": selected_name,
                    "alpha": float(self._config.alpha),
                    "use_optimal_new_camera_matrix": bool(
                        self._config.use_optimal_new_camera_matrix
                    ),
                    "crop_to_valid_roi": bool(self._config.crop_to_valid_roi),
                    "roi": result.get("roi"),
                },
            ),
        )

        payload = dict(out.payload)
        shape = getattr(out_image, "shape", None)
        if self._config.output_artifact_name == MAIN_ARTIFACT_NAME:
            if shape and len(shape) >= 2:
                try:
                    payload["frame_height"] = int(shape[0])
                    payload["frame_width"] = int(shape[1])
                except Exception:
                    pass

        payload = _annotate_artifact_contract(
            payload,
            packet=out,
            input_artifact_name=self._config.input_artifact_name,
            selected_input_artifact_name=selected_name,
            latest_artifact_name=self._config.output_artifact_name,
        )
        return [replace(out, payload=payload)]


def _undistort_image_opencv(
    image: Any,
    *,
    camera_matrix: list[list[float]],
    dist_coeffs: list[float],
    alpha: float,
    use_optimal_new_camera_matrix: bool,
    crop_to_valid_roi: bool,
    interpolation: str,
    border_mode: str,
    border_value: int,
    preserve_alpha: bool,
) -> dict[str, Any]:
    try:
        import cv2  # type: ignore
        import numpy as np  # type: ignore
    except Exception as exc:  # noqa: BLE001
        raise RuntimeError(
            "camera.lens_undistort requires opencv-python-headless and numpy"
        ) from exc

    arr = np.asarray(image)
    if arr.size == 0:
        return {"image": None}
    if arr.dtype != np.uint8:
        arr = arr.astype(np.uint8, copy=False)

    alpha_channel: Any | None = None
    if arr.ndim == 3 and int(arr.shape[2]) == 4 and preserve_alpha:
        alpha_channel = arr[..., 3].copy()
        arr = arr[..., :3]

    if arr.ndim == 2:
        img = np.ascontiguousarray(arr)
    elif arr.ndim == 3 and int(arr.shape[2]) == 3:
        img = np.ascontiguousarray(arr)
    else:
        return {"image": None}

    h, w = int(img.shape[0]), int(img.shape[1])
    if h <= 1 or w <= 1:
        return {"image": None}

    K = np.asarray(camera_matrix, dtype=np.float64)
    dist = np.asarray(dist_coeffs, dtype=np.float64).reshape(-1, 1)
    if K.shape != (3, 3):
        return {"image": None}
    if not np.isfinite(K).all() or not np.isfinite(dist).all():
        return {"image": None}

    roi = None
    newK = K
    if bool(use_optimal_new_camera_matrix):
        try:
            newK, roi = cv2.getOptimalNewCameraMatrix(K, dist, (w, h), float(alpha), (w, h))
        except Exception:
            newK, roi = K, None

    interp = str(interpolation or "").strip().lower()
    if interp == "nearest":
        flags = cv2.INTER_NEAREST
    elif interp == "cubic":
        flags = cv2.INTER_CUBIC
    elif interp == "area":
        flags = cv2.INTER_AREA
    else:
        flags = cv2.INTER_LINEAR

    border = str(border_mode or "").strip().lower()
    if border == "replicate":
        bmode = cv2.BORDER_REPLICATE
    else:
        bmode = cv2.BORDER_CONSTANT

    map1 = None
    map2 = None
    try:
        map1, map2 = cv2.initUndistortRectifyMap(K, dist, None, newK, (w, h), cv2.CV_16SC2)
        undistorted = cv2.remap(
            img, map1, map2, interpolation=flags, borderMode=bmode, borderValue=int(border_value)
        )
    except Exception:
        try:
            undistorted = cv2.undistort(img, K, dist, None, newK)
        except Exception:
            return {"image": None}

    if bool(crop_to_valid_roi) and roi is not None:
        try:
            x, y, rw, rh = [int(v) for v in roi]
            if rw > 0 and rh > 0:
                undistorted = undistorted[max(0, y) : max(0, y) + rh, max(0, x) : max(0, x) + rw]
                roi = [x, y, rw, rh]
            else:
                roi = None
        except Exception:
            roi = None
    else:
        roi = [int(v) for v in roi] if isinstance(roi, (list, tuple)) and len(roi) >= 4 else None

    out: Any = undistorted
    if alpha_channel is not None:
        try:
            if map1 is not None and map2 is not None:
                out_alpha = cv2.remap(
                    alpha_channel,
                    map1,
                    map2,
                    interpolation=flags,
                    borderMode=bmode,
                    borderValue=255,
                )
            else:
                out_alpha = cv2.undistort(alpha_channel, K, dist, None, newK)
            if bool(crop_to_valid_roi) and roi is not None:
                x, y, rw, rh = roi
                out_alpha = out_alpha[max(0, y) : max(0, y) + rh, max(0, x) : max(0, x) + rw]
            out = np.dstack([undistorted, out_alpha])
        except Exception:
            pass
    return {"image": out, "roi": roi}


class ImageResizeRuntime(TransformOperatorRuntime):
    def __init__(self, config: dict[str, Any]) -> None:
        self._config = ImageResizeConfig.model_validate(config)

    async def process_packet(self, packet: Packet, context) -> list[Packet]:  # noqa: ANN001
        packet = _ensure_original_artifact(packet)
        run_blocking = getattr(context, "run_blocking", None)
        if callable(run_blocking):
            out = await run_blocking(
                _resize_packet_artifacts_opencv,
                packet,
                artifact_name=self._config.input_artifact_name,
                max_edge_px=int(self._config.max_edge_px),
                allow_upscale=bool(self._config.allow_upscale),
            )
        else:
            out = await asyncio.to_thread(
                _resize_packet_artifacts_opencv,
                packet,
                artifact_name=self._config.input_artifact_name,
                max_edge_px=int(self._config.max_edge_px),
                allow_upscale=bool(self._config.allow_upscale),
            )
        return [out]


class FrameAttachConfig(BaseModel):
    model_config = ConfigDict(extra="forbid")
    artifact_names: list[str] = Field(default_factory=lambda: [MAIN_ARTIFACT_NAME])
    overwrite: bool = True
    wait_timeout_s: float = Field(
        default=0.0,
        ge=0.0,
        le=5.0,
        description="Optional time to wait for a frame on the 'frames' input when none is available yet.",
    )
    max_delta_seconds: float = Field(
        default=2.0,
        ge=0.0,
        le=60.0,
        description="Maximum allowed |frame_ts(in) - frame_ts(frames)| to attach. 0 disables the check.",
    )
    update_frame_dimensions: bool = True
    annotate_metadata: bool = True


class FrameAttachRuntime(TransformOperatorRuntime):
    def __init__(self, config: dict[str, Any]) -> None:
        self._config = FrameAttachConfig.model_validate(config)
        self._last_frame_packet: Packet | None = None

    async def _consume_frames(self, context) -> None:  # noqa: ANN001
        frames_channel = context.inputs.get("frames")
        if frames_channel is None:
            return
        while True:
            result = await frames_channel.get(timeout_s=0.0, cancel_event=context.cancel_event)
            if not result.accepted:
                break
            packet = result.item
            if packet is None:
                continue
            self._last_frame_packet = packet

    def _resolve_frame_ts(self, packet: Packet) -> float | None:
        value = float(resolve_media_ts(packet))
        if not math.isfinite(value) or value <= 0:
            return None
        return float(value)

    async def process_packet(self, packet: Packet, context) -> list[Packet]:  # noqa: ANN001
        await self._consume_frames(context)
        if self._last_frame_packet is None:
            frames_channel = context.inputs.get("frames")
            if frames_channel is not None and float(self._config.wait_timeout_s) > 0:
                result = await frames_channel.get(
                    timeout_s=float(self._config.wait_timeout_s), cancel_event=context.cancel_event
                )
                if result.accepted and result.item is not None:
                    self._last_frame_packet = result.item
        frame_packet = self._last_frame_packet
        if frame_packet is None:
            return [packet]

        in_ts = self._resolve_frame_ts(packet)
        frame_ts = self._resolve_frame_ts(frame_packet)
        delta_s: float | None = None
        if in_ts is not None and frame_ts is not None:
            delta_s = abs(float(in_ts) - float(frame_ts))
            max_delta = float(self._config.max_delta_seconds)
            if max_delta > 0 and delta_s > max_delta:
                if self._config.annotate_metadata:
                    meta = dict(packet.metadata)
                    meta["frame_attach"] = {
                        "status": "skipped_delta_too_large",
                        "delta_s": float(delta_s),
                        "max_delta_s": float(max_delta),
                        "frames_stream_id": str(frame_packet.stream_id),
                    }
                    return [replace(packet, metadata=meta)]
                return [packet]

        artifacts = dict(packet.artifacts)
        imported: list[str] = []
        for name_raw in self._config.artifact_names:
            name = str(name_raw or "").strip()
            if not name:
                continue
            src_artifact = frame_packet.artifacts.get(name)
            if src_artifact is None:
                continue
            if not self._config.overwrite and name in artifacts:
                continue
            if src_artifact.data is None and not src_artifact.reference:
                continue
            meta = dict(src_artifact.metadata) if isinstance(src_artifact.metadata, dict) else {}
            meta["attached_from_stream_id"] = str(frame_packet.stream_id)
            meta["attached_from_camera_id"] = resolve_source_device_id(frame_packet) or None
            if frame_ts is not None:
                meta["attached_frame_ts"] = float(frame_ts)
            artifacts[name] = replace(src_artifact, metadata=meta)
            imported.append(name)

        if not imported:
            return [packet]

        payload = dict(packet.payload)
        if self._config.update_frame_dimensions:
            ref = artifacts.get(MAIN_ARTIFACT_NAME)
            if ref is not None:
                width = ref.metadata.get("width") if isinstance(ref.metadata, dict) else None
                height = ref.metadata.get("height") if isinstance(ref.metadata, dict) else None
                try:
                    if width is not None:
                        payload["frame_width"] = int(width)
                    if height is not None:
                        payload["frame_height"] = int(height)
                except Exception:
                    pass

        if self._config.annotate_metadata:
            meta = dict(packet.metadata)
            meta["frame_attach"] = {
                "status": "attached",
                "delta_s": float(delta_s) if delta_s is not None else None,
                "frames_stream_id": str(frame_packet.stream_id),
                "imported_artifacts": list(imported),
            }
            return [replace(packet, payload=payload, artifacts=artifacts, metadata=meta)]

        return [replace(packet, payload=payload, artifacts=artifacts)]


def _resize_packet_artifacts_opencv(
    packet: Packet,
    *,
    artifact_name: str | None,
    max_edge_px: int,
    allow_upscale: bool,
) -> Packet:
    try:
        import cv2  # type: ignore
        import numpy as np  # type: ignore
    except Exception as exc:  # noqa: BLE001
        raise RuntimeError("camera.image_resize requires opencv-python-headless and numpy") from exc

    out = packet
    target_edge = int(max_edge_px)
    if target_edge <= 0:
        return out

    name = normalize_artifact_name(artifact_name)
    artifact = out.artifacts.get(name)
    if artifact is None:
        return out
    if artifact.reference:
        # Avoid inconsistency: the artifact is already persisted and referenced (resize happens in memory).
        return out
    if artifact.data is None:
        return out
    if isinstance(artifact.data, (bytes, bytearray, memoryview)):
        return out

    shape = getattr(artifact.data, "shape", None)
    if not shape or len(shape) < 2:
        return out

    try:
        height = int(shape[0])
        width = int(shape[1])
    except Exception:
        return out
    if height <= 0 or width <= 0:
        return out

    max_edge = max(height, width)
    if max_edge <= 0:
        return out

    if not allow_upscale and max_edge <= target_edge:
        return out

    scale = float(target_edge) / float(max_edge)
    if not allow_upscale and scale >= 1.0:
        return out

    new_width = max(1, int(round(float(width) * scale)))
    new_height = max(1, int(round(float(height) * scale)))
    if new_width == width and new_height == height:
        return out

    arr = np.asarray(artifact.data)
    if arr.size == 0:
        return out
    arr = np.ascontiguousarray(arr)
    interpolation = cv2.INTER_AREA if scale < 1.0 else cv2.INTER_LINEAR
    resized = cv2.resize(arr, (new_width, new_height), interpolation=interpolation)

    metadata = dict(artifact.metadata)
    from toposync.runtime.pipelines.image_geometry import transformed_geometry

    scale_x, scale_y = new_width / width, new_height / height
    metadata.update(transformed_geometry(artifact,
        [[scale_x, 0, (scale_x - 1) / 2], [0, scale_y, (scale_y - 1) / 2], [0, 0, 1]], new_width, new_height))
    metadata["resized_from"] = {"width": width, "height": height}
    metadata["resized_to"] = {"width": new_width, "height": new_height}
    return out.with_artifact(replace(artifact, data=resized, metadata=metadata))


def _support_radius_meters(point, anchor, bbox, project, *, image_error=0.0, ground_error=0.0):
    """Project a small support-point envelope. This is an operational tolerance, not a confidence interval."""
    if point is None or anchor is None or not isinstance(bbox, (list, tuple)) or len(bbox) != 4:
        return None
    if not all(type(value) in (int, float) and math.isfinite(value) for value in bbox):
        return None
    # A support point on a truncated bounding box need not be on the ground.
    if bbox[3] >= 1.0 or bbox[3] <= bbox[1] or bbox[2] <= bbox[0]:
        return None
    horizontal = max(image_error, 0.05 * (bbox[2] - bbox[0]), 0.001)
    vertical = max(image_error, 0.05 * (bbox[3] - bbox[1]), 0.001)
    distances = []
    for dx, dz in ((-horizontal, -vertical), (horizontal, -vertical),
                   (-horizontal, vertical), (horizontal, vertical)):
        probe = (point[0] + dx, point[1] + dz)
        if not (0 <= probe[0] <= 1 and 0 <= probe[1] <= 1):
            return None
        projected = project(probe)
        if projected is None:
            return None
        distances.append(math.dist((anchor["x"], anchor["z"]), projected))
    radius = max(distances) + ground_error
    return radius if math.isfinite(radius) else None


def _source_geometry_mismatch(geometry: dict, width: int | None, height: int | None) -> str | None:
    expected_width, expected_height = geometry.get("width"), geometry.get("height")
    if not all(isinstance(v, (int, float)) and math.isfinite(v) and v > 1
               for v in (width, height, expected_width, expected_height)):
        return "metric_source_dimensions_required"
    if not math.isclose(width / height, expected_width / expected_height, rel_tol=1e-5):
        return "metric_source_aspect_ratio_changed"
    content = geometry.get("content_rect") or {}
    if (geometry.get("rotation_degrees", 0) or geometry.get("mirror_x") or geometry.get("mirror_y")
            or (content and content != {"top_left": {"x": 0.0, "y": 0.0}, "bottom_right": {"x": 1.0, "y": 1.0}})):
        return "metric_source_transform_requires_calibration"
    return None


class CameraMappingRuntime(TransformOperatorRuntime):
    def __init__(self, config: dict[str, Any], dependencies: PipelineRuntimeDependencies) -> None:
        self._config = CameraMappingConfig.model_validate(config)
        self._dependencies = dependencies
        self._last_profile_view: tuple[ControlPointSet, str] | None = None
        self._prepared_mapping = (
            self._config.prepared_composition_mapping
            if getattr(dependencies, "processing_emit_projected_event", None) is not None
            else None
        )
        self._inline_control_point_sets = _control_point_sets_from_calibrated_view_models(
            self._config.calibrated_views
        ) or _control_point_sets_from_models(self._config.control_point_sets)
        self._homography_config = HomographyEstimationConfig(
            method=self._config.homography.method,
            normalized_image_threshold=float(self._config.homography.normalized_image_threshold),
            confidence=float(self._config.homography.confidence),
            max_iterations=int(self._config.homography.max_iterations),
        )
        self._homography_config_signature = "|".join(
            [
                self._homography_config.method,
                f"{self._homography_config.normalized_image_threshold:.12g}",
                f"{self._homography_config.confidence:.12g}",
                str(int(self._homography_config.max_iterations)),
            ]
        )
        self._pose_selection_config = PoseSelectionConfig(
            sigma_pan=float(self._config.pose_selection.sigma_pan),
            sigma_tilt=float(self._config.pose_selection.sigma_tilt),
            sigma_zoom=float(self._config.pose_selection.sigma_zoom),
            max_distance=float(self._config.pose_selection.max_distance),
            fallback_mode=self._config.pose_selection.fallback_mode,
            min_shared_axes=int(self._config.pose_selection.min_shared_axes),
        )
        self._resolved_sets_cache: dict[
            str, tuple[Any, str | None, tuple[ControlPointSet, ...], str | None]
        ] = {}
        self._mapper_cache: dict[str, ControlPointMapper | GroundPlaneMapper | None] = {}
        self._metric_camera_cache: dict[str, dict[str, Any]] = {}
        self._ptz_state_cache: dict[str, _CameraMappingPtzStateCacheEntry] = {}
        self._ptz_state_tasks: dict[str, asyncio.Task[PanTiltZoomState | None]] = {}
        self._ptz_device_by_camera_source: dict[str, str] = {}

    def _mapping_confidence(
        self, *, selection: Any, mapper: ControlPointMapper | GroundPlaneMapper
    ) -> float:
        confidence = 0.85
        quality = getattr(mapper, "quality", None)
        quality_payload: dict[str, Any] = {}
        if quality is not None and hasattr(quality, "as_dict"):
            try:
                raw_quality = quality.as_dict()
            except Exception:
                raw_quality = {}
            if isinstance(raw_quality, dict):
                quality_payload = raw_quality
        status = str(quality_payload.get("status") or "").strip().lower()
        if status == "ready":
            confidence = 0.95
        elif status == "estimated":
            confidence = 0.72
        elif status == "incomplete":
            confidence = 0.35
        if bool(quality_payload.get("estimated")):
            confidence = min(confidence, 0.72)

        pose_distance = getattr(selection, "pose_distance", None)
        if pose_distance is not None:
            try:
                distance = max(0.0, float(pose_distance))
            except Exception:
                distance = 0.0
            max_distance = max(1e-6, float(self._pose_selection_config.max_distance))
            confidence *= max(0.35, 1.0 - min(1.0, distance / max_distance) * 0.65)

        move_status = str(getattr(selection, "move_status", "") or "").strip().lower()
        if move_status == "moving":
            confidence *= 0.55
        return max(0.05, min(1.0, float(confidence)))

    def _world_for_point(
        self,
        mapper: ControlPointMapper | GroundPlaneMapper,
        *,
        point: tuple[float, float],
        confidence: float,
    ) -> dict[str, float] | None:
        mapped = mapper.map(float(point[0]), float(point[1]))
        if mapped is None:
            return None
        return {
            "x": float(mapped[0]),
            "z": float(mapped[1]),
            "confidence": max(0.0, min(1.0, float(confidence))),
        }

    def _reference_image_point(
        self,
        point: tuple[float, float],
        *,
        visual_pose_match: VisualPoseMatch | None,
    ) -> tuple[float, float] | None:
        if visual_pose_match is None:
            return float(point[0]), float(point[1])
        return align_image_point_to_visual_pose_reference(point, visual_pose_match)

    def _annotate_detection_world_anchors(
        self,
        payload: dict[str, Any],
        *,
        mapper: ControlPointMapper | GroundPlaneMapper,
        confidence: float,
        visual_pose_match: VisualPoseMatch | None,
    ) -> None:
        quality = mapper.quality.as_dict()
        stable = not quality.get("is_numerically_unstable") and not quality.get("is_near_collinear")
        if isinstance(mapper, GroundPlaneMapper):
            stable = stable and quality.get("status") == "ready"

        def project_in_calibration(image_point):
            reference = self._reference_image_point(image_point, visual_pose_match=visual_pose_match)
            if reference is None or not _point_in_convex_polygon(reference, mapper.image_polygon):
                return None
            return mapper.map(*reference)

        vision_raw = payload.get("vision")
        if isinstance(vision_raw, dict):
            vision = dict(vision_raw)
            for key in ("tracks", "detections", "segmentations"):
                raw_items = vision_raw.get(key)
                if not isinstance(raw_items, list):
                    continue
                annotations: list[Any] = []
                for raw_item in raw_items:
                    if not isinstance(raw_item, dict):
                        annotations.append(raw_item)
                        continue
                    annotation = dict(raw_item)
                    # A packet can be replayed through this operator after a camera moves.
                    # Do not leave an anchor from an older, now-invalid projection behind.
                    annotation.pop("world_anchor", None)
                    metadata = dict(annotation.get("metadata") or {})
                    metadata.pop("world_projection", None)
                    annotation["metadata"] = metadata
                    source_point = _image_point_from_bbox01(annotation.get("bbox01"))
                    point = source_point
                    if point is not None:
                        point = self._reference_image_point(
                            point,
                            visual_pose_match=visual_pose_match,
                        )
                    if point is not None:
                        world_anchor = self._world_for_point(
                            mapper,
                            point=point,
                            confidence=confidence,
                        )
                        if world_anchor is not None:
                            annotation["world_anchor"] = dict(world_anchor)
                            bounded = stable and _point_in_convex_polygon(point, mapper.image_polygon)
                            radius = _support_radius_meters(
                                source_point, world_anchor, annotation.get("bbox01"), project_in_calibration,
                                image_error=quality.get("p95_reprojection_error_uv") or 0,
                                ground_error=max(quality.get("check_errors_meters") or [0]),
                            ) if bounded else None
                            metadata["world_projection"] = {"extrapolated": not bounded,
                                "support_radius_m": radius, "status": "estimated"}
                    annotations.append(annotation)
                vision[key] = annotations
            payload["vision"] = vision

    def _unmapped_packet(
        self,
        packet: Packet,
        *,
        payload: dict[str, Any],
        composition_id: str | None,
        reason: str,
        applies: bool,
    ) -> Packet:
        """Fail closed for the bounded ground-plane model without changing legacy output."""
        if not applies:
            return replace(packet, payload=payload) if payload is not packet.payload else packet
        payload.pop(self._config.world_field, None)
        payload.pop("world_anchor", None)
        payload.pop("world_projection", None)
        vision_raw = payload.get("vision")
        if isinstance(vision_raw, dict):
            vision = dict(vision_raw)
            for key in ("tracks", "detections", "segmentations"):
                raw_items = vision_raw.get(key)
                if isinstance(raw_items, list):
                    items = []
                    for item in raw_items:
                        if isinstance(item, dict):
                            item = {k: v for k, v in item.items() if k != "world_anchor"}
                            if isinstance(item.get("metadata"), dict):
                                item["metadata"] = {k: v for k, v in item["metadata"].items() if k != "world_projection"}
                        items.append(item)
                    vision[key] = items
            payload["vision"] = vision
        payload["mapping"] = {
            "status": "unmapped",
            "reason": reason,
            "composition_id": composition_id,
        }
        return replace(packet, payload=payload)

    async def process_packet(self, packet: Packet, context) -> list[Packet]:
        outputs = await self._map_packet(packet, context)
        for output in outputs:
            await inspect_packet_visuals(context, output, lambda: [mapping_visual(output,
                world_field=self._config.world_field,
                produced=output.payload.get("mapping") is not packet.payload.get("mapping"))])
        return outputs

    async def _map_packet(self, packet: Packet, context) -> list[Packet]:
        if "passage_view" in packet.payload:
            packet = replace(packet, payload={k: v for k, v in packet.payload.items() if k != "passage_view"})
        external = "external_observation" in packet.payload
        if external and (packet.metadata.get("ptz_geometry_safe") is not True
                         or (self._config.camera_id and resolve_source_device_id(packet) != self._config.camera_id)):
            return [self._unmapped_packet(
                packet, payload=dict(packet.payload), composition_id=self._config.composition_id,
                reason="external_observation_geometry_unavailable", applies=True,
            )]
        if self._config.attach_metric_camera:
            spatial = dict(packet.payload.get("spatial") or {})
            spatial["camera"] = {
                "status": "unavailable", "reason": "matching_metric_calibration_required",
                "frame_packet_id": packet.packet_id,
            }
            packet = replace(packet, payload={**packet.payload, "spatial": spatial})
            if packet.lifecycle == Lifecycle.CLOSE:
                spatial["camera"]["reason"] = "subject_closed"
                return [packet]
        if self._prepared_mapping is not None and (
            not self._config.camera_id or resolve_source_device_id(packet) != self._config.camera_id
        ):
            return [self._unmapped_packet(
                packet, payload=dict(packet.payload), composition_id=self._config.composition_id,
                reason="composition_camera_reference_mismatch", applies=True,
            )]
        panorama_packet = await self._process_panorama_packet(packet)
        if panorama_packet is not None:
            mapping = panorama_packet.payload.get("mapping") or {}
            detections = (panorama_packet.payload.get("vision") or {}).get("detections") or []
            mapped = sum(isinstance(item, dict) and bool(item.get("world_anchor")) for item in detections)
            degraded = mapped < len(detections) or (
                mapping.get("status") == "unmapped"
                and mapping.get("reason") not in {"outside_calibrated_ground", "source_point_unavailable"}
            )
            metrics = getattr(context, "metrics", None)
            if metrics is not None:
                if mapping.get("reason") == "panorama_remote_reference_unavailable":
                    metrics.unavailable_reason = "ext.cameras.crossing.panorama_remote_reference_unavailable"
                else:
                    metrics.unavailable_reason = "ext.cameras.mapping.degraded" if degraded else None
            observe = getattr(context, "observe_telemetry_numeric", None)
            if callable(observe):
                observe("mapping.coverage_fraction", mapped / len(detections) if detections else float(not degraded))
            return [panorama_packet]
        point = _resolve_image_point(
            packet,
            bbox_field=self._config.bbox_field,
            image_uv_field=self._config.image_uv_field,
        )
        has_detection_points = False
        vision = packet.payload.get("vision")
        if isinstance(vision, dict):
            has_detection_points = any(
                isinstance(item, dict) and _image_point_from_bbox01(item.get("bbox01")) is not None
                for key in ("tracks", "detections", "segmentations")
                for item in (vision.get(key) or [])
            )
        if point is None and not has_detection_points and not self._config.qualify_passage_exposure:
            return [packet]

        camera_id = _resolve_camera_id(packet, camera_id_override=self._config.camera_id)
        composition_id, control_point_sets, map_revision = await self._resolve_control_point_sets(camera_id=camera_id)
        has_ground_projection = any(
            item.ground_projection is not None for item in control_point_sets
        )
        source_id, source_role, source_view_id = _resolve_camera_source_scope(packet)
        if external:
            # The current camera pose says nothing about a remote frame. Only
            # fixed, explicitly scoped calibrations attest the original framing.
            width, height = resolve_media_dimensions(packet)
            control_point_sets = tuple(
                item for item in control_point_sets
                if map_revision and composition_id and source_id in item.compatible_source_ids
                and item.physical_view_id and item.physical_view_id == source_view_id
                and item.pose_reference is None and not item.requires_pose_evidence
                and item.ground_projection is not None
                and _source_geometry_mismatch(item.ground_projection.source_geometry or {}, width, height) is None
            )
        # The old inline node has no camera identity field at all. Keep it
        # backward compatible while making every calibrated view explicit.
        inline_legacy_without_scope = self._inline_control_point_sets and all(
            item.ground_projection is None
            and not item.compatible_source_ids
            and not item.compatible_roles
            and not item.compatible_view_ids
            and item.physical_view_id is None
            for item in control_point_sets
        )
        if not inline_legacy_without_scope:
            control_point_sets = tuple(
                item
                for item in control_point_sets
                if _control_point_set_matches_source_scope(
                    item,
                    source_id=source_id,
                    source_role=source_role,
                    source_view_id=source_view_id,
                )
            )
        # A ready v2 ground projection becomes canonical for its exact physical
        # source. Keep legacy records for rollback/migration, but never let an
        # unscoped quad silently win over the new bounded calibration.
        if any(item.ground_projection is not None for item in control_point_sets):
            control_point_sets = tuple(
                item for item in control_point_sets if item.ground_projection is not None
            )
        if not control_point_sets:
            return [
                self._unmapped_packet(
                    packet,
                    payload=dict(packet.payload),
                    composition_id=composition_id,
                    reason="no_matching_calibrated_view",
                    applies=external or has_ground_projection or self._prepared_mapping is not None,
                )
            ]

        pose_state = _read_pan_tilt_zoom_state(packet.payload.get(self._config.pose_state_field))
        pose_state_fetched = False
        if pose_state is None:
            pose_state = await self._resolve_ptz_state_when_missing(
                camera_id=camera_id,
                camera_source_id=source_id,
                control_point_sets=control_point_sets,
            )
            pose_state_fetched = pose_state is not None

        payload = dict(packet.payload)
        if pose_state_fetched and self._config.ptz_state_fetch.attach_to_payload:
            payload[self._config.pose_state_field] = _pan_tilt_zoom_state_to_payload(pose_state)

        pose_state_for_selection = pose_state
        if pose_state is not None and any(
            getattr(pose_state, axis) is not None for axis in ("pan", "tilt", "zoom")
        ):
            pose_state_for_selection = replace(
                pose_state,
                preset_token=None,
                preset_name=None,
            )
        has_pose_bound_sets = any(
            item.pose_reference is not None or item.requires_pose_evidence
            for item in control_point_sets
        )
        missing_required_numeric_pose = any(
            item.requires_pose_evidence
            and (
                item.pose_reference is None
                or not any(
                    getattr(item.pose_reference, axis) is not None
                    for axis in ("pan", "tilt", "zoom")
                )
            )
            for item in control_point_sets
        )
        if missing_required_numeric_pose:
            return [
                self._unmapped_packet(
                    packet,
                    payload=payload,
                    composition_id=composition_id,
                    reason="calibration_requires_numeric_pose",
                    applies=has_ground_projection,
                )
            ]
        # v2 is introduced fail-closed. Legacy calibrated views keep their
        # compatibility behaviour during migration, including visual recovery.
        requires_strict_pose_safety = any(
            item.ground_projection is not None
            and (item.pose_reference is not None or item.requires_pose_evidence)
            for item in control_point_sets
        )
        if requires_strict_pose_safety and (
            pose_state is None
            or pose_state.geometry_safe is not True
            or normalize_move_status(pose_state.move_status) == "moving"
        ):
            return [
                self._unmapped_packet(
                    packet,
                    payload=payload,
                    composition_id=composition_id,
                    reason="pose_not_safe",
                    applies=has_ground_projection,
                )
            ]
        selection = select_control_point_set(
            list(control_point_sets),
            pose_state_for_selection,
            self._pose_selection_config,
            self._config.motion_policy.mode,
        )
        numeric_selection = select_control_point_set_by_unique_numeric_pose(
            control_point_sets,
            pose_state_for_selection,
            self._pose_selection_config,
            self._config.motion_policy.mode,
        )
        numeric_pose_evidence = numeric_selection is not None
        if numeric_selection is not None:
            selection = numeric_selection
        visual_pose_match = None
        if has_pose_bound_sets and not numeric_pose_evidence:
            if normalize_move_status(pose_state.move_status if pose_state is not None else None) == "moving":
                return [
                    self._unmapped_packet(
                        packet,
                        payload=payload,
                        composition_id=composition_id,
                        reason="camera_moving",
                        applies=has_ground_projection,
                    )
                ]
            _artifact_name, frame = resolve_image_artifact_for_data(
                packet,
                input_artifact_name=None,
            )
            visual_result = select_control_point_set_by_visual_signature(
                control_point_sets,
                frame,
            )
            if visual_result is None:
                return [
                    self._unmapped_packet(
                        packet,
                        payload=payload,
                        composition_id=composition_id,
                        reason="no_pose_evidence",
                        applies=has_ground_projection,
                    )
                ]
            visual_control_point_set, visual_pose_match = visual_result
            selection = ControlPointSetSelection(
                control_point_set=visual_control_point_set,
                pose_distance=None,
                pose_axes_used=("visual",),
                move_status=normalize_move_status(
                    pose_state.move_status if pose_state is not None else None
                ),
                reason="visual_signature_match",
            )

        if selection is None:
            return [
                self._unmapped_packet(
                    packet,
                    payload=payload,
                    composition_id=composition_id,
                    reason="no_matching_calibrated_view",
                    applies=has_ground_projection,
                )
            ]

        pose_evidence = (
            "visual_signature"
            if visual_pose_match is not None
            else "numeric_pose"
            if numeric_pose_evidence
            else None
        )

        mapper = self._resolve_mapper(
            camera_id=camera_id,
            composition_id=composition_id,
            control_point_set=selection.control_point_set,
        )
        if mapper is None:
            return [
                self._unmapped_packet(
                    packet,
                    payload=payload,
                    composition_id=composition_id,
                    reason="invalid_calibration",
                    applies=has_ground_projection,
                )
            ]

        confidence = self._mapping_confidence(selection=selection, mapper=mapper)
        if self._last_profile_view is None or self._last_profile_view[0] is not selection.control_point_set:
            self._last_profile_view = (selection.control_point_set, calibration_revision(selection.control_point_set))
        physical_revision = self._last_profile_view[1]
        movable_view = packet.metadata.get("ptz_view_requires_qualification") or "pan_tilt_zoom_state" in payload
        pose_qualified = not movable_view or (pose_evidence == "visual_signature" or
            (pose_evidence == "numeric_pose" and (payload.get("pan_tilt_zoom_state") or {}).get("geometry_safe") is True))
        if self._config.qualify_passage_exposure and map_revision and pose_qualified and packet.metadata.get("ptz_geometry_safe") is not False:
            from ..passage_exposure import qualified_ground_tiles
            from ..processing.mapping import _convex_hull, _point_in_convex_polygon

            quality = mapper.quality.as_dict()
            controls = selection.control_point_set.control_points
            hull = _convex_hull([(p.image_u, p.image_v) for p in controls])
            accepted = quality.get("status") == "ready" if isinstance(mapper, GroundPlaneMapper) else (
                not quality.get("is_numerically_unstable", True)
                and quality.get("inlier_ratio") == 1.0 and len(hull) >= 3)

            def ground(point):
                ref = self._reference_image_point(point, visual_pose_match=visual_pose_match)
                if ref is None or not _point_in_convex_polygon(ref, hull):
                    return None
                return mapper.map_image_to_world(*ref)

            if accepted:
                payload["passage_view"] = {
                    "composition_id": composition_id, "view_id": selection.control_point_set.id,
                    "mapping_revision": physical_revision, "map_revision": map_revision,
                    "tiles": qualified_ground_tiles(packet, ground),
                }
        if self._config.attach_metric_camera:
            self._attach_metric_geometry(
                payload, packet=packet, selection=selection, camera_id=camera_id,
                composition_id=composition_id, visual_pose_match=visual_pose_match,
                map_revision=map_revision,
            )
        self._annotate_detection_world_anchors(
            payload,
            mapper=mapper,
            confidence=confidence,
            visual_pose_match=visual_pose_match,
        )
        if point is not None:
            reference_point = self._reference_image_point(
                point,
                visual_pose_match=visual_pose_match,
            )
            if reference_point is None:
                return [
                    self._unmapped_packet(
                        packet,
                        payload=payload,
                        composition_id=composition_id,
                        reason="reference_point_unavailable",
                        applies=has_ground_projection,
                    )
                ]
            world_anchor = self._world_for_point(
                mapper,
                point=reference_point,
                confidence=confidence,
            )
            if world_anchor is None:
                return [
                    self._unmapped_packet(
                        packet,
                        payload=payload,
                        composition_id=composition_id,
                        reason="outside_calibrated_ground",
                        applies=has_ground_projection,
                    )
                ]
            payload[self._config.world_field] = {
                "x": float(world_anchor["x"]),
                "z": float(world_anchor["z"]),
            }
            payload["world_anchor"] = dict(world_anchor)
            mapping_payload: dict[str, Any] = {
                "status": "mapped",
                "map_revision": map_revision,
                "calibration_revision": physical_revision,
                "u": float(point[0]),
                "v": float(point[1]),
                "composition_id": composition_id,
                "control_point_set_id": selection.control_point_set.id,
                "calibrated_view_id": selection.control_point_set.id,
                "control_point_set_label": selection.control_point_set.label,
                "pose_distance": (
                    float(selection.pose_distance) if selection.pose_distance is not None else None
                ),
                "pose_axes_used": list(selection.pose_axes_used),
                "pose_evidence": pose_evidence,
                "move_status": selection.move_status,
                "motion_epoch": pose_state.motion_epoch if pose_state is not None else None,
                "confidence": float(confidence),
                "quality": mapper.quality.as_dict(),
            }
            if visual_pose_match is not None:
                mapping_payload["aligned_u"] = float(reference_point[0])
                mapping_payload["aligned_v"] = float(reference_point[1])
                mapping_payload["visual_alignment"] = {
                    "p95_reprojection_error_px": float(
                        visual_pose_match.p95_reprojection_error_px
                    ),
                    "overlap_ratio": float(visual_pose_match.overlap_ratio),
                    "median_displacement_diagonal_ratio": float(
                        visual_pose_match.median_displacement_diagonal_ratio
                    ),
                }
            payload["mapping"] = mapping_payload
        metadata = dict(packet.metadata)
        if self._config.attach_mapping_metadata:
            metadata["composition_id"] = composition_id
            metadata["control_point_set_id"] = selection.control_point_set.id
            metadata["calibrated_view_id"] = selection.control_point_set.id
            metadata["pose_evidence"] = pose_evidence
        return [replace(packet, payload=payload, metadata=metadata)]

    def _attach_metric_geometry(
        self, payload: dict[str, Any], *, packet: Packet, selection: ControlPointSetSelection,
        camera_id: str, composition_id: str | None, visual_pose_match: VisualPoseMatch | None,
        map_revision: str | None,
    ) -> None:
        from ..processing.metric_camera import solve_metric_camera

        projection = selection.control_point_set.ground_projection
        source_failure = None
        if projection is not None:
            geometry = projection.source_geometry or {}
            width, height = resolve_media_dimensions(packet)
            vision_size = (packet.payload.get("vision") or {}).get("pose_source_size")
            source_size = vision_size if vision_size is not None else (width, height)
            for artifact in packet.artifacts.values():
                artifact_geometry = artifact.metadata.get("image_geometry")
                if isinstance(artifact_geometry, dict) and "source_size" in artifact_geometry:
                    source_size = artifact_geometry["source_size"]
                    break
            if isinstance(source_size, (list, tuple)) and len(source_size) == 2:
                width, height = source_size
            else:
                width, height = None, None
            source_failure = _source_geometry_mismatch(geometry, width, height)
            selected = selection.control_point_set
            if selected.pose_reference is not None or selected.requires_pose_evidence:
                pose = packet.payload.get(self._config.pose_state_field) or {}
                captured = pose.get("physical_updated_at")
                if (not isinstance(captured, (int, float)) or not math.isfinite(captured)
                    or abs(captured - resolve_media_ts(packet)) > .25
                    or pose.get("geometry_safe") is not True or pose.get("move_status") != "idle"):
                    source_failure = "metric_pose_not_bound_to_frame"
        if source_failure:
            result = {"status": "unavailable", "reason": source_failure}
        elif projection is None or visual_pose_match is not None:
            # A 2D alignment is not sufficient to update metric extrinsics.
            reason = "metric_view_alignment_unavailable" if visual_pose_match is not None else "metric_ground_calibration_required"
            result = {"status": "unavailable", "reason": reason}
        else:
            digest = hashlib.sha256(repr(projection).encode()).hexdigest()
            result = self._metric_camera_cache.get(digest)
            if result is None:
                try:
                    geometry = solve_metric_camera(projection)
                    result = {"status": "ready", "geometry": geometry.to_dict()}
                except (ValueError, TypeError, ArithmeticError) as error:
                    result = {"status": "unavailable", "reason": str(error)}
                if len(self._metric_camera_cache) >= 64:
                    self._metric_camera_cache.clear()
                self._metric_camera_cache[digest] = result
        spatial = dict(payload.get("spatial") or {})
        spatial["camera"] = {
            **result, "frame_packet_id": packet.packet_id,
            "camera_id": camera_id, "composition_id": composition_id,
            "map_revision": map_revision,
            "calibrated_view_id": selection.control_point_set.id,
            "metric_calibration_id": selection.control_point_set.id,
            "physical_view_id": selection.control_point_set.physical_view_id,
            "source_stream_id": packet.stream_id,
        }
        payload["spatial"] = spatial

    async def _process_panorama_packet(self, packet: Packet) -> Packet | None:
        """Use the active, source-scoped panorama before any legacy projection."""
        services = self._dependencies.services
        camera_id = _resolve_camera_id(packet, camera_id_override=self._config.camera_id)
        if not camera_id or not isinstance(services, ServiceRegistry):
            return None
        source_id, _source_role, source_view = _resolve_camera_source_scope(packet)
        external = "external_observation" in packet.payload
        composition_id = self._config.composition_id or str(
            packet.metadata.get("composition_id") or ""
        ).strip()
        if self._prepared_mapping is not None:
            active = self._prepared_mapping.panorama
            if active is None:
                return None
        else:
            try:
                active = await services.call(
                    "cameras.panorama.get_active",
                    camera_id=camera_id,
                    source_id=source_id or "",
                    composition_id=composition_id,
                    **({"required_view_id": source_view or ""} if external else {}),
                )
            except KeyError as error:
                if error.args == ("Unknown service: cameras.panorama.get_active",):
                    return None
                active = {"applies": True, "reason": "panorama_unavailable"}
            except Exception:
                active = {"applies": True, "reason": "panorama_unavailable"}
        if isinstance(active, dict) and active.get("applies") is False:
            return None

        def unmapped(reason: str) -> Packet:
            result = self._unmapped_packet(
                packet,
                payload=dict(packet.payload),
                composition_id=composition_id or None,
                reason=reason,
                applies=True,
            )
            metadata = dict(result.metadata)
            for key in ("control_point_set_id", "calibrated_view_id", "pose_evidence", "panorama_revision"):
                metadata.pop(key, None)
            if self._config.attach_mapping_metadata:
                metadata["composition_id"] = composition_id or None
            return replace(result, metadata=metadata)

        if not isinstance(active, dict) or active.get("applies") is not True:
            return unmapped("panorama_unavailable")
        if active.get("reason"):
            return unmapped(str(active["reason"]))
        job = active.get("job")
        if not isinstance(job, dict):
            return unmapped("panorama_unavailable")
        if (
            not isinstance(job.get("id"), str)
            or not job["id"].strip()
            or type(job.get("revision")) is not int
            or job["revision"] < 1
        ):
            return unmapped("panorama_invalid_calibration")
        job_composition = str(job.get("composition_id") or "").strip()
        if not job_composition or (composition_id and composition_id != job_composition):
            return unmapped("panorama_composition_mismatch")
        composition_id = job_composition
        actual_camera_id = resolve_source_device_id(packet)
        if (
            not source_id
            or source_id != job.get("source_id")
            or (actual_camera_id and actual_camera_id != camera_id)
            or (job.get("camera_id") and job["camera_id"] != camera_id)
        ):
            return unmapped("panorama_source_mismatch")

        visual = bool(job.get("source_panorama"))
        localization = None
        pose = None
        profile, solution = job.get("profile"), job.get("solution")
        planar = isinstance(solution, dict) and solution.get("type") == "panorama_image_plane_v1"
        _artifact_name, frame = resolve_image_artifact_for_data(packet, input_artifact_name=None)
        artifact = packet.artifacts.get(_artifact_name)
        geometry = artifact.metadata.get("image_geometry") if artifact else None
        transformed = bool(packet.payload.get("frame_crop") or packet.payload.get("frame_warp")
                           or (artifact and artifact.metadata.get("resized_from")))
        if transformed and (not visual or geometry is None):
            return unmapped("panorama_source_geometry_changed")
        external_point = None
        if external:
            from .tracked_objects import original_observation_box

            # A sparse observation has no exposure or camera pose. Only a live,
            # source-validated static plane can project its original foot point.
            if (self._prepared_mapping is not None or not source_view
                    or actual_camera_id != camera_id or job.get("camera_id") != camera_id):
                return unmapped("panorama_source_mismatch")
            binding = job.get("source_panorama")
            if not planar or not isinstance(binding, dict) or binding.get("compatible") is not True:
                return unmapped("panorama_fixed_framing_required")
            reference = binding.get("geometry")
            if (not isinstance(reference, dict) or reference.get("framing") != "fixed"
                    or reference.get("projection") != "image_plane"
                    or reference.get("reference_frame") != "source_image"):
                return unmapped("panorama_fixed_framing_required")
            if (packet.payload.get(self._config.pose_state_field) is not None
                    or packet.metadata.get("ptz_view_requires_qualification")
                    or "ptz_motion_epoch" in packet.metadata):
                return unmapped("panorama_pose_not_safe")
            box = original_observation_box(packet)
            if (box is None or reference.get("source_size") != [box.width, box.height]
                    or binding.get("crop") != {"u_start": 0, "v_start": 0, "u_width": 1, "v_height": 1}):
                return unmapped("panorama_source_geometry_changed")
            external_point = _image_point_from_bbox01(box.normalized())
        elif visual:
            from ..processing.panorama_localization import frame_identity

            evidence = packet.payload.get("capture_evidence")
            if frame_identity(evidence) is None:
                return unmapped("panorama_frame_identity_missing")
            _artifact_name, frame = resolve_image_artifact_for_data(packet, input_artifact_name=None)
            if frame is None:
                return unmapped("panorama_frame_unavailable")
            if geometry is None:
                return unmapped("panorama_source_geometry_changed")
            transformed = transformed or geometry.get("to_source") != [[1, 0, 0], [0, 1, 0], [0, 0, 1]]
            if planar:
                binding_geometry = job["source_panorama"].get("geometry", {})
                # shortcut: movable cameras need visual framing proof; use an expanded reference for live projection.
                if binding_geometry.get("framing") != "fixed":
                    return unmapped("panorama_fixed_framing_required")
            else:
                try:
                    localization = await services.call(
                        "cameras.panorama.localize_frame", camera_id=camera_id, source_id=source_id,
                        job_id=job["id"], revision=job["revision"], image=frame, capture_evidence=evidence,
                        **({"image_geometry": geometry} if geometry is not None else {}),
                    )
                except Exception as error:
                    detail = getattr(error, "detail", None)
                    if self._prepared_mapping is not None and (
                        isinstance(error, (KeyError, FileNotFoundError, ValueError))
                        or (isinstance(detail, dict) and detail.get("code") in {
                            "unknown_job", "revision_conflict", "unknown_camera", "unknown_element",
                            "panorama_reference_invalid", "panorama_source_changed",
                        })
                    ):
                        return unmapped("panorama_remote_reference_unavailable")
                    return unmapped("panorama_visual_localization_failed")
                if not isinstance(localization, dict) or localization.get("status") != "localized":
                    return unmapped((localization or {}).get("reason", "panorama_visual_localization_failed") if isinstance(localization, dict) else "panorama_visual_localization_failed")
                binding = job["source_panorama"]
                if (localization.get("capture_evidence") != evidence
                    or localization.get("source_artifact_id") != binding.get("id")
                    or localization.get("geometry_digest") != binding.get("geometry", {}).get("model_digest")
                    or localization.get("source_id") != source_id
                    or localization.get("revision") != job["revision"]):
                    return unmapped("panorama_frame_binding_mismatch")
                profile = {"lens": localization.get("lens")}
        else:
            # Legacy numeric mode uses only the pose gate attached to this frame.
            raw_pose = packet.payload.get(self._config.pose_state_field)
            pose = _read_pan_tilt_zoom_state(raw_pose)
            if (
                pose is None or pose.geometry_safe is not True
                or normalize_move_status(pose.move_status) != "idle" or pose.error
                or any(getattr(pose, axis) is None for axis in ("pan", "tilt", "zoom"))
                or any(isinstance(raw_pose.get(axis), bool) for axis in ("pan", "tilt", "zoom"))
                or packet.metadata.get("ptz_geometry_safe") is False
                or ("ptz_motion_epoch" in packet.metadata
                    and packet.metadata["ptz_motion_epoch"] != pose.motion_epoch)
            ):
                return unmapped("panorama_pose_not_safe")
        if not isinstance(solution, dict) or (not planar and not isinstance(profile, dict)):
            return unmapped("panorama_invalid_calibration")
        quality = solution.get("quality")
        if not isinstance(quality, dict) or quality.get("status") != "ready":
            return unmapped("panorama_calibration_not_ready")

        try:
            from ..processing.panorama_mapping import image_pixel_to_ray, map_image_plane_point, map_ray_to_world, mapping_extrapolated, ray_to_panorama_pixel

            lens = None if planar else profile["lens"]
            width, height = job["source_panorama"]["geometry"]["source_size"] if planar else (int(lens["width"]), int(lens["height"]))
            media = packet.payload.get("media")
            media = media if isinstance(media, dict) else {}
            dimensions = [
                (media.get("width"), media.get("height")),
                (packet.payload.get("frame_width"), packet.payload.get("frame_height")),
            ]
            _artifact_name, frame = resolve_image_artifact_for_data(packet, input_artifact_name=None)
            shape = getattr(frame, "shape", None)
            if shape is not None and len(shape) >= 2:
                dimensions.append((shape[1], shape[0]))
            if visual and geometry is not None:
                from toposync.runtime.pipelines.image_geometry import geometry_matrix
                geometry_matrix(geometry, shape[1], shape[0])
                if geometry.get("capture_evidence") != evidence:
                    return unmapped("panorama_frame_binding_mismatch")
                dimensions = [tuple(geometry["source_size"])]
            known_dimensions = [(w, h) for w, h in dimensions if w is not None or h is not None]
            if not known_dimensions or any((w, h) != (width, height) for w, h in known_dimensions):
                return unmapped("panorama_source_geometry_changed")
            angles: list[float] = []
            if not visual:
                tolerance = float(profile["position_tolerance"])
                fixed_zoom = float(profile["zoom"])
                if not math.isfinite(tolerance) or not 0 < tolerance <= 0.2 or not math.isfinite(fixed_zoom):
                    return unmapped("panorama_invalid_calibration")
                if abs(float(pose.zoom) - fixed_zoom) > tolerance:
                    return unmapped("panorama_zoom_changed")
                for axis_name in ("pan", "tilt"):
                    axis = profile[f"{axis_name}_axis"]
                    low, high, angle_low, angle_high = (
                        float(axis[key])
                        for key in ("position_min", "position_max", "angle_min_radians", "angle_max_radians")
                    )
                    position = float(getattr(pose, axis_name))
                    if not all(math.isfinite(value) for value in (low, high, angle_low, angle_high)) or low >= high:
                        return unmapped("panorama_invalid_calibration")
                    if not low <= position <= high:
                        return unmapped("panorama_pose_outside_profile")
                    angles.append(angle_low + (position - low) / (high - low) * (angle_high - angle_low))

            def world_for_point(point: tuple[float, float] | None) -> tuple[dict[str, float] | None, dict]:
                if point is None:
                    return None, {"status": "unavailable", "reason": "source_point_unavailable"}
                if planar:
                    if not all(math.isfinite(value) and 0 <= value <= 1 for value in point):
                        return None, {"status": "unavailable", "reason": "source_point_unavailable"}
                    world = map_image_plane_point(solution, *point, inverse=True)
                    details = {"status": "estimated" if world is not None else "unavailable",
                               "source_image_uv": list(point), "direction_reference": "source_image",
                               "panorama_revision": job["revision"]}
                    if world is None:
                        return None, {**details, "reason": "no_ground_intersection"}
                    details["extrapolated"] = mapping_extrapolated(solution, *world)
                    if external and details["extrapolated"]:
                        return None, {**details, "status": "unavailable", "reason": "outside_calibrated_ground"}
                    return {"x": float(world[0]), "z": float(world[1])}, details
                ray = image_pixel_to_ray(
                    point[0] * (width - 1), point[1] * (height - 1), lens, *angles,
                    rotation_matrix=localization["rotation_matrix"] if visual else None,
                )
                if visual:
                    coverage = localization.get("_coverage_mask")
                    if getattr(coverage, "ndim", None) != 2 or not coverage.size:
                        return None, {"status": "unavailable", "reason": "source_point_unavailable"}
                    u, v = ray_to_panorama_pixel(ray)
                    row = min(coverage.shape[0] - 1, int(v * coverage.shape[0]))
                    column = min(coverage.shape[1] - 1, int(u * coverage.shape[1]))
                    if not coverage[row, column]:
                        return None, {"status": "unavailable", "reason": "source_point_unavailable"}
                world = map_ray_to_world(solution, ray)
                details = {"status": "estimated" if world is not None else "unavailable",
                           "panorama_ray": [float(value) for value in ray], "direction_reference": "panorama",
                           "panorama_revision": job["revision"]}
                if world is None:
                    return None, {**details, "reason": "no_ground_intersection"}
                details["extrapolated"] = mapping_extrapolated(solution, *world)
                return {"x": float(world[0]), "z": float(world[1])}, details

            result = unmapped("outside_calibrated_ground")
            payload = result.payload
            point = _resolve_image_point(
                packet,
                bbox_field=self._config.bbox_field,
                image_uv_field=self._config.image_uv_field,
            )
            def observation_point(item: Any, fallback: tuple | None) -> tuple | None:
                if external:
                    # Never substitute a subject, snapshot or downstream anchor.
                    return external_point
                recorded = (item.get("source_anchor") or (item.get("metadata") or {}).get("source_anchor")) if isinstance(item, dict) else None
                if recorded is not None:
                    if not isinstance(recorded, dict) or recorded.get("capture_evidence") != packet.payload.get("capture_evidence"):
                        return None
                    value = recorded.get("uv")
                    if not isinstance(value, (tuple, list)) or len(value) != 2 or not all(isinstance(v, (float, int)) and math.isfinite(v) and 0 <= v <= 1 for v in value):
                        return None
                    return tuple(value)
                # Transformed detections must explicitly identify their source
                # anchor; a bounding envelope is not the original foot point.
                return None if visual and transformed else fallback

            subject = packet.payload.get("subject")
            if isinstance(subject, dict) and not subject.get("source_anchor"):
                annotations = packet.payload.get("vision") or {}
                matching = [item for key in ("tracks", "detections") for item in annotations.get(key, [])
                            if isinstance(item, dict) and item.get("bbox01") == subject.get("bbox01")]
                if len(matching) == 1:
                    subject = matching[0]
            point = observation_point(subject, point)
            anchor, projection = world_for_point(point)
            payload["world_projection"] = projection
            mapped_points = int(anchor is not None)
            if anchor is not None:
                payload[self._config.world_field] = dict(anchor)
                payload["world_anchor"] = dict(anchor)
            vision = payload.get("vision")
            if isinstance(vision, dict):
                for key in ("tracks", "detections", "segmentations"):
                    items = vision.get(key)
                    if not isinstance(items, list):
                        continue
                    for item in items:
                        if not isinstance(item, dict):
                            continue
                        source_point = observation_point(item, _image_point_from_bbox01(item.get("bbox01")))
                        anchor, projection = world_for_point(source_point)
                        if anchor is not None and projection.get("extrapolated") is False:
                            def project_support(probe):
                                located, details = world_for_point(probe)
                                if located is not None and details.get("extrapolated") is False:
                                    return (located["x"], located["z"])
                                return None
                            projection["support_radius_m"] = _support_radius_meters(
                                source_point, anchor, item.get("bbox01"), project_support,
                                image_error=quality.get("p95_fit_error_uv") or 0,
                            )
                        item["metadata"] = {**(item.get("metadata") or {}), "world_projection": projection}
                        if anchor is not None:
                            item["world_anchor"] = anchor
                            mapped_points += 1
            if (not external and self._config.qualify_passage_exposure
                    and (not planar or not packet.metadata.get("ptz_view_requires_qualification"))
                    and packet.metadata.get("ptz_geometry_safe") is not False):
                from ..passage_exposure import qualified_ground_tiles

                def ground(point):
                    coordinates, details = world_for_point(point)
                    if coordinates is None or details.get("extrapolated") is not False:
                        return None
                    return (coordinates["x"], coordinates["z"])

                payload["passage_view"] = {
                    "composition_id": composition_id, "view_id": job["id"],
                    "mapping_revision": str(job["revision"]), "panorama_revision": job["revision"],
                    "tiles": qualified_ground_tiles(packet, ground),
                }
            if not mapped_points and not (self._config.attach_region_support and visual and not planar):
                return result
        except Exception:
            return unmapped("panorama_invalid_calibration")

        if planar:
            pose_evidence = "fixed_external_observation" if external else "fixed_source_frame"
        else:
            pose_evidence = "visual_frame_rotation" if visual else "numeric_pose"
        payload["mapping"] = {
            "status": "mapped",
            "composition_id": composition_id,
            "calibrated_view_id": job.get("id"),
            "panorama_revision": job.get("revision"),
            "pose_evidence": pose_evidence,
            "motion_epoch": pose.motion_epoch if pose is not None else None,
            "projection_model": "panorama_image_ground_v1" if planar else "panorama_ray_ground_v1",
            # Geometric acceptance is not a statistically calibrated confidence.
            "quality": {"status": "ready"},
        }
        if visual and not planar:
            if not mapped_points:
                # Region support is available even when no base intersects calibrated ground.
                payload["mapping"].update(status="unmapped", reason="outside_calibrated_ground")
            payload["mapping"]["visual_localization"] = deepcopy({
                key: localization[key] for key in ("source_artifact_id", "geometry_digest", "capture_evidence",
                    "source_id", "revision", "lens", "rotation_matrix",
                    "reference_id", "validation_matches", "validation_p95_pixels", "analysis_width")
                if key in localization
            })
            if self._config.attach_region_support:
                # Downstream region decisions must use the same pose and validation matches.
                payload["mapping"]["visual_localization"].update(
                    support_pixels=deepcopy(localization.get("support_pixels", [])),
                    source_artifact_revision=binding.get("revision"),
                )
        metadata = dict(result.metadata)
        if self._config.attach_mapping_metadata:
            metadata.update(
                calibrated_view_id=job.get("id"),
                panorama_revision=job.get("revision"),
                pose_evidence=pose_evidence,
            )
        return replace(result, payload=payload, metadata=metadata)

    async def _resolve_control_point_sets(
        self, *, camera_id: str
    ) -> tuple[str | None, tuple[ControlPointSet, ...], str | None]:
        if self._inline_control_point_sets:
            # Inline calibration alone does not prove a persisted-map revision.
            return (self._config.composition_id or None), self._inline_control_point_sets, None

        if self._prepared_mapping is not None:
            return (
                self._config.composition_id or None,
                self._prepared_mapping.control_point_sets,
                self._prepared_mapping.revision,
            )

        cache_key = f"{camera_id}|{self._config.composition_id}"
        store = self._dependencies.config_store
        if not isinstance(store, ConfigStore):
            return None, (), None

        cfg = await store.get_runtime_snapshot()
        cached = self._resolved_sets_cache.get(cache_key)
        if cached is not None and cached[0] is cfg:
            return cached[1], cached[2], cached[3]

        target_composition_id = self._config.composition_id or None
        for composition in cfg.compositions:
            if target_composition_id and composition.id != target_composition_id:
                continue
            for element in composition.elements:
                props = element.props if isinstance(element.props, dict) else {}
                camera_id_value = str(props.get("camera_id", "")).strip()
                if not camera_id_value or camera_id_value != camera_id:
                    continue
                control_point_sets = tuple(_parse_mapping_control_point_sets_from_props(props))
                valid_sets = tuple(
                    item for item in control_point_sets if len(item.control_points) >= 4
                )
                if not valid_sets:
                    continue
                revision = None
                from ..processing.composition_revision import composition_revision

                try:
                    # Bind exactly the snapshot that supplied the calibration.
                    revision = composition_revision(composition)
                except (ValueError, TypeError):
                    pass  # Unversioned geometry cannot establish multicamera continuity.
                self._resolved_sets_cache[cache_key] = (cfg, composition.id, valid_sets, revision)
                return composition.id, valid_sets, revision

        self._resolved_sets_cache[cache_key] = (cfg, None, (), None)
        return None, (), None

    def _resolve_mapper(
        self,
        *,
        camera_id: str,
        composition_id: str | None,
        control_point_set: ControlPointSet,
    ) -> ControlPointMapper | GroundPlaneMapper | None:
        points_signature = compute_control_points_signature(control_point_set.control_points)
        refinement_signature = compute_refinement_points_signature(
            control_point_set.refinement_points
        )
        boundary_signature = compute_boundary_refinement_points_signature(
            control_point_set.boundary_refinement_points
        )
        ground_signature = ""
        if control_point_set.ground_projection is not None:
            ground = control_point_set.ground_projection
            ground_signature = hashlib.sha256(
                repr((ground.lens, ground.points)).encode("utf-8")
            ).hexdigest()
        cache_key = "|".join(
            [
                str(camera_id or "<inline>").strip() or "<inline>",
                str(composition_id or "").strip() or "<none>",
                control_point_set.id,
                points_signature,
                refinement_signature,
                boundary_signature,
                ground_signature,
                self._homography_config_signature,
            ]
        )
        if cache_key in self._mapper_cache:
            return self._mapper_cache[cache_key]

        try:
            mapper = build_calibration_mapper(control_point_set, config=self._homography_config)
        except Exception:
            mapper = None
        self._mapper_cache[cache_key] = mapper
        return mapper

    async def shutdown(self) -> None:
        tasks = list(self._ptz_state_tasks.values())
        self._ptz_state_tasks.clear()
        for task in tasks:
            if not task.done():
                task.cancel()
        if tasks:
            await asyncio.gather(*tasks, return_exceptions=True)

    async def _resolve_ptz_state_when_missing(
        self,
        *,
        camera_id: str,
        camera_source_id: str | None,
        control_point_sets: tuple[ControlPointSet, ...],
    ) -> PanTiltZoomState | None:
        if not self._config.ptz_state_fetch.enabled:
            return None
        pose_bound_count = sum(1 for item in control_point_sets if item.pose_reference is not None)
        if pose_bound_count <= 0:
            return None
        services = self._dependencies.services
        if not isinstance(services, ServiceRegistry):
            return None

        now = time.monotonic()
        state_key = f"{camera_id}|{camera_source_id or ''}"
        cached = self._ptz_state_cache.get(state_key)
        if cached is not None and cached.expires_monotonic > now:
            return cached.state

        task = self._ptz_state_tasks.get(state_key)
        if task is None or task.done():
            task = asyncio.create_task(
                self._fetch_ptz_state_from_service(
                    camera_id=camera_id,
                    camera_source_id=camera_source_id,
                    services=services,
                ),
                name=f"camera-mapping-ptz-state[{state_key}]",
            )
            self._ptz_state_tasks[state_key] = task

        try:
            state = await task
        except asyncio.CancelledError:
            raise
        except Exception:
            state = None
        finally:
            current = self._ptz_state_tasks.get(state_key)
            if current is task:
                self._ptz_state_tasks.pop(state_key, None)

        ttl = float(self._config.ptz_state_fetch.unavailable_cache_ttl_seconds)
        if state is not None:
            normalized_status = normalize_move_status(state.move_status)
            if state.geometry_safe is not True or normalized_status == "moving":
                ttl = float(self._config.ptz_state_fetch.moving_cache_ttl_seconds)
            else:
                ttl = float(self._config.ptz_state_fetch.cache_ttl_seconds)
        self._ptz_state_cache[state_key] = _CameraMappingPtzStateCacheEntry(
            state=state,
            expires_monotonic=time.monotonic() + max(0.0, ttl),
        )
        return state

    async def _fetch_ptz_state_from_service(
        self,
        *,
        camera_id: str,
        camera_source_id: str | None,
        services: ServiceRegistry,
    ) -> PanTiltZoomState | None:
        identity_key = f"{camera_id}|{camera_source_id or ''}"
        ptz_device_id = self._ptz_device_by_camera_source.get(identity_key, "")
        try:
            service_kwargs: dict[str, Any] = {"camera_id": camera_id}
            if camera_source_id:
                service_kwargs["camera_source_id"] = camera_source_id
            raw = await services.call("cameras.ptz.get_status", **service_kwargs)
        except Exception:
            return None
        snapshot = raw if isinstance(raw, dict) else None
        if snapshot is None:
            return None
        resolved_device_id = str(snapshot.get("ptz_device_id") or "").strip()
        if resolved_device_id:
            ptz_device_id = resolved_device_id
            self._ptz_device_by_camera_source[identity_key] = resolved_device_id
        if snapshot.get("geometry_safe") is not True:
            try:
                refreshed = await services.call(
                    "cameras.control.snapshot",
                    camera_id=camera_id,
                    source_id=camera_source_id,
                    ptz_device_id=ptz_device_id or None,
                    include_readiness=False,
                    refresh_physical=True,
                )
            except Exception:
                refreshed = None
            if isinstance(refreshed, dict):
                snapshot = refreshed
        state = _pan_tilt_zoom_state_from_control_snapshot(snapshot)
        if state is None:
            return None
        if state.source:
            return state
        return PanTiltZoomState(
            pan=state.pan,
            tilt=state.tilt,
            zoom=state.zoom,
            move_status=state.move_status,
            utc_time=state.utc_time,
            error=state.error,
            source="cameras.ptz.get_status",
            confidence=state.confidence,
            preset_token=state.preset_token,
            preset_name=state.preset_name,
        )


class AreaRestrictionRuntime(TransformOperatorRuntime):
    def __init__(self, config: dict[str, Any], dependencies=None) -> None:
        self._config = AreaRestrictionConfig.model_validate(config)
        self._dependencies = dependencies
        self._area_config_snapshot = None
        self._observation_entries = {}
        self._unavailable_code = None
        self._areas = [
            (area, [(float(point.x), float(point.z)) for point in area.points])
            for area in self._config.areas
        ]
        self._include = set(self._config.include_area_names)
        self._exclude = set(self._config.exclude_area_names)

    async def _reference_available(self, context):
        if not self._config.composition_id:
            return True
        store = getattr(self._dependencies, "config_store", None)
        try:
            configuration = await store.get_config() if isinstance(store, ConfigStore) else None
        except Exception:
            configuration = None
        if configuration is None or configuration is not self._area_config_snapshot:
            self._area_config_snapshot = configuration
            areas = _resolve_area_restriction_references(
                self._config, configuration.compositions if configuration is not None else None,
            )
            self._unavailable_code = "camera_area_unavailable" if areas is None else None
            if areas is not None and areas != [area for area, _points in self._areas]:
                # A changed boundary starts a new observation; old dwell time cannot carry over.
                self._observation_entries.clear()
                self._areas = [(area, [(point.x, point.z) for point in area.points]) for area in areas]
                names = {saved.name: current.name for saved, current in zip(self._config.areas, areas)}
                self._include = {names.get(name, name) for name in self._config.include_area_names}
                self._exclude = {names.get(name, name) for name in self._config.exclude_area_names}
        metrics = getattr(context, "metrics", None)
        if metrics is not None:
            metrics.unavailable_reason = (
                f"core.ui.pipelines.alerts.{self._unavailable_code}.message" if self._unavailable_code else None
            )
        return self._unavailable_code is None

    async def process_packet(self, packet: Packet, context) -> list[Packet]:  # noqa: ANN001
        key = _resolve_tracking_key(packet)
        async def inspected(state, value=packet, areas=()):
            await inspect_packet_visuals(context, value, lambda: [zone_visual(value,
                name=area.name, identifier=area.id, state=state) for area in areas[:32]] or [
                {"layer": "zones", "kind": "points", "points": [], "state": state, "properties": {}}])
        if not await self._reference_available(context):
            self._observation_entries.clear()
            await inspected("zone_unavailable")
            return []
        mapping = packet.payload.get("mapping")
        if self._config.composition_id and (
            not isinstance(mapping, dict) or mapping.get("composition_id") != self._config.composition_id
        ):
            self._observation_entries.pop(key, None)
            await inspected("zone_composition_mismatch")
            return []
        payload = dict(packet.payload)
        payload.pop("area_id", None)
        payload.pop("area_observation_started_at", None)
        payload[self._config.output_area_labels_field] = []
        payload[self._config.output_area_label_field] = None
        packet = replace(packet, payload=payload)
        world = payload.get(self._config.world_field)
        if not isinstance(world, dict):
            self._observation_entries.pop(key, None)
            await inspected("zone_position_unavailable", packet)
            return [] if self._config.drop_when_unmapped else [packet]

        try:
            x = float(world.get("x"))
            z = float(world.get("z"))
            if not math.isfinite(x) or not math.isfinite(z):
                raise ValueError("Nonfinite area position")
        except Exception:
            self._observation_entries.pop(key, None)
            await inspected("zone_position_unavailable", packet)
            return [] if self._config.drop_when_unmapped else [packet]

        matched_areas = [
            area for area, points in self._areas if _point_in_polygon(x=x, z=z, polygon=points)
        ]
        if self._include and not any(area.name in self._include for area in matched_areas):
            self._observation_entries.pop(key, None)
            await inspected("zone_not_included", packet, matched_areas)
            return []
        if self._exclude and any(area.name in self._exclude for area in matched_areas):
            self._observation_entries.pop(key, None)
            await inspected("zone_excluded", packet, matched_areas)
            return []

        if packet.lifecycle == Lifecycle.CLOSE:
            self._observation_entries.pop(key, None)
        elif packet.payload.get("event_id"):
            now = _resolve_packet_time(packet, time_field="frame_ts")
            evidence = packet.payload.get("capture_evidence")
            evidence = evidence if isinstance(evidence, dict) else {}
            scope = (evidence.get("capture_instance"), evidence.get("generation"))
            previous = self._observation_entries.get(key)
            if previous is None or previous[1] != scope:
                if len(self._observation_entries) >= 4096:
                    self._observation_entries = {k: v for k, v in self._observation_entries.items() if now - v[2] <= 5.0}
                if len(self._observation_entries) >= 4096:
                    await inspected("zone_capacity", packet)
                    return []
                previous = (now, scope, now)
            self._observation_entries[key] = (previous[0], scope, now)
            payload["area_observation_started_at"] = previous[0]
        payload[self._config.output_area_labels_field] = [area.name for area in matched_areas]
        payload[self._config.output_area_label_field] = matched_areas[0].name if matched_areas else None
        if matched_areas and matched_areas[0].id is not None:
            payload["area_id"] = matched_areas[0].id
        await inspected("zone_inside" if matched_areas else "zone_outside", packet, matched_areas)
        return [replace(packet, payload=payload)]


@dataclass(slots=True)
class _VelocitySample:
    x: float
    z: float
    ts: float


@dataclass(slots=True)
class _VelocityState:
    samples: deque[_VelocitySample]
    last_speed_mps: float = 0.0
    moving: bool = False
    ever_stopped: bool = False
    capture: tuple[str, int, int] | None = None
    published_at: float = float("-inf")
    last_seen: float = 0.0
    last_moving_at: float | None = None
    reference: dict[str, Any] | None = None
    time_basis: str = ""


_VELOCITY_WINDOW_SECONDS = 0.8
_VELOCITY_HISTORY_SECONDS = 3.0
_VELOCITY_MAX_SAMPLES = 128


def _velocity_reference(packet: Packet) -> dict[str, Any]:
    mapping = packet.payload.get("mapping")
    mapping = mapping if isinstance(mapping, dict) else {}
    visual = mapping.get("visual_localization")
    visual = visual if isinstance(visual, dict) else {}
    return {"camera_id": resolve_source_device_id(packet), "source_id": _resolve_camera_source_scope(packet)[0],
        **{key: mapping.get(key) for key in ("status", "composition_id", "calibrated_view_id",
            "control_point_set_id", "map_revision", "panorama_revision", "projection_model")},
        **{key: visual.get(key) for key in ("source_artifact_id", "geometry_digest")}}


def _velocity_time_basis(packet: Packet) -> str:
    # Mirror the media contract's precedence, while keeping its fallback explicit.
    for label, value in (("media.ts", get_media_descriptor(packet).get("ts")),
                         ("frame_ts", packet.payload.get("frame_ts")), ("ts", packet.payload.get("ts"))):
        try:
            if math.isfinite(float(value)):
                return label
        except (ValueError, TypeError, OverflowError):
            pass
    return "packet.created_at"


class VelocityEstimationRuntime(TransformOperatorRuntime):
    def __init__(self, config: dict[str, Any]) -> None:
        self._config = VelocityEstimationConfig.model_validate(config)
        self._state_by_key: dict[str, _VelocityState] = {}

    def _finalize_close(
        self,
        packet: Packet,
        *,
        key: str,
        valid: bool,
        moving: bool,
        ever_stopped: bool,
    ) -> list[Packet]:
        self._state_by_key.pop(key, None)
        return self._apply_filter_mode(
            packet, valid=valid, moving=moving, ever_stopped=ever_stopped
        )

    async def process_packet(self, packet: Packet, context) -> list[Packet]:  # noqa: ANN001, ARG002
        event_id = str(packet.payload.get("event_id") or "").strip()
        if not event_id:
            out_packet = self._annotate_packet(
                packet,
                speed=0.0,
                distance=0.0,
                elapsed=0.0,
                moving=False,
                valid=False,
                ever_stopped=False,
                raw_speed=0.0,
                raw_distance=0.0,
                raw_elapsed=0.0,
                raw_valid=False,
                window_seconds=_VELOCITY_WINDOW_SECONDS,
                reason="missing_event_id",
            )
            return self._apply_filter_mode(
                out_packet, valid=False, moving=False, ever_stopped=False
            )

        key = _resolve_tracking_key(packet)

        now_ts = _resolve_packet_time(packet, time_field="frame_ts")
        reference = _velocity_reference(packet)
        time_basis = _velocity_time_basis(packet)
        state = self._state_by_key.get(key)
        continuity_reason = ("world_reference_changed" if state is not None and state.reference != reference else
            "time_basis_changed" if state is not None and state.time_basis != time_basis else "")
        capture_evidence = packet.payload.get("capture_evidence")
        capture = None
        invalid_reason = None
        if capture_evidence is not None:
            freshness = resolve_frame_freshness(packet)
            if freshness.age_seconds is None or freshness.age_seconds > self._config.evidence_timeout_seconds:
                invalid_reason = "stale_capture"
            else:
                capture = (capture_evidence["capture_instance"], capture_evidence["generation"], capture_evidence["sequence"])
                if state is not None and state.capture is not None and (
                    capture_evidence["published_at"] < state.published_at or (capture[0] == state.capture[0] and (
                        capture[1] < state.capture[1] or (capture[1] == state.capture[1] and capture[2] <= state.capture[2])
                    ))
                ) and packet.lifecycle != Lifecycle.CLOSE:
                    return []
        elif state is not None and state.capture is not None:
            invalid_reason = "missing_capture"
        if packet.lifecycle == Lifecycle.CLOSE and state is not None and state.capture is not None and capture is not None and capture[:2] != state.capture[:2]:
            return []
        if invalid_reason:
            self._state_by_key.pop(key, None)
            out_packet = self._annotate_packet(packet, speed=0, distance=0, elapsed=0, moving=False,
                valid=False, ever_stopped=False, raw_speed=0, raw_distance=0, raw_elapsed=0,
                raw_valid=False, window_seconds=_VELOCITY_WINDOW_SECONDS, reason=invalid_reason)
            return self._apply_filter_mode(out_packet, valid=False, moving=False, ever_stopped=False)
        if state is not None and (
            state.reference != reference or state.time_basis != time_basis
            or (capture is not None and state.capture is not None and capture[:2] != state.capture[:2])
            or (state.samples and now_ts - state.samples[-1].ts > self._config.evidence_timeout_seconds)
            or time.monotonic() - state.last_seen > self._config.evidence_timeout_seconds
        ):
            self._state_by_key.pop(key, None)
            state = None
        ever_stopped = state.ever_stopped if state is not None else False

        world = packet.payload.get("world")
        if not isinstance(world, dict):
            self._state_by_key.pop(key, None)
            last_moving = state.moving if state is not None else False
            last_speed = float(state.last_speed_mps) if state is not None else 0.0
            out_packet = self._annotate_packet(
                packet,
                speed=last_speed,
                distance=0.0,
                elapsed=0.0,
                moving=last_moving,
                valid=False,
                ever_stopped=ever_stopped,
                raw_speed=0.0,
                raw_distance=0.0,
                raw_elapsed=0.0,
                raw_valid=False,
                window_seconds=_VELOCITY_WINDOW_SECONDS,
                reason="missing_world",
            )
            if packet.lifecycle == Lifecycle.CLOSE:
                return self._finalize_close(
                    out_packet,
                    key=key,
                    valid=False,
                    moving=False,
                    ever_stopped=ever_stopped,
                )
            return self._apply_filter_mode(
                out_packet, valid=False, moving=False, ever_stopped=ever_stopped
            )

        try:
            x = float(world.get("x"))
            z = float(world.get("z"))
            if isinstance(world.get("x"), bool) or isinstance(world.get("z"), bool) or not math.isfinite(x) or not math.isfinite(z):
                raise ValueError("Invalid world position")
        except Exception:
            self._state_by_key.pop(key, None)
            last_moving = state.moving if state is not None else False
            last_speed = float(state.last_speed_mps) if state is not None else 0.0
            out_packet = self._annotate_packet(
                packet,
                speed=last_speed,
                distance=0.0,
                elapsed=0.0,
                moving=last_moving,
                valid=False,
                ever_stopped=ever_stopped,
                raw_speed=0.0,
                raw_distance=0.0,
                raw_elapsed=0.0,
                raw_valid=False,
                window_seconds=_VELOCITY_WINDOW_SECONDS,
                reason="invalid_world",
            )
            if packet.lifecycle == Lifecycle.CLOSE:
                return self._finalize_close(
                    out_packet,
                    key=key,
                    valid=False,
                    moving=False,
                    ever_stopped=ever_stopped,
                )
            return self._apply_filter_mode(
                out_packet, valid=False, moving=False, ever_stopped=ever_stopped
            )

        if state is None:
            if len(self._state_by_key) >= 4096:
                cutoff = time.monotonic() - self._config.evidence_timeout_seconds
                self._state_by_key = {k: v for k, v in self._state_by_key.items() if v.last_seen >= cutoff}
                if len(self._state_by_key) >= 4096:
                    return []
            state = _VelocityState(samples=deque(maxlen=_VELOCITY_MAX_SAMPLES),
                reference=deepcopy(reference), time_basis=time_basis)
            self._state_by_key[key] = state

        samples = state.samples
        if samples and now_ts <= float(samples[-1].ts):
            # Out-of-order timestamp: do not update state to avoid negative/unstable speed.
            out_packet = self._annotate_packet(
                packet,
                speed=float(state.last_speed_mps),
                distance=0.0,
                elapsed=0.0,
                moving=bool(state.moving),
                valid=False,
                ever_stopped=ever_stopped,
                raw_speed=0.0,
                raw_distance=0.0,
                raw_elapsed=0.0,
                raw_valid=False,
                window_seconds=_VELOCITY_WINDOW_SECONDS,
                reason="out_of_order_timestamp",
            )
            if packet.lifecycle == Lifecycle.CLOSE:
                return self._finalize_close(
                    out_packet,
                    key=key,
                    valid=False,
                    moving=False,
                    ever_stopped=ever_stopped,
                )
            return self._apply_filter_mode(
                out_packet, valid=False, moving=False, ever_stopped=ever_stopped
            )

        state.capture = capture
        state.published_at = capture_evidence["published_at"] if capture is not None else float("-inf")
        state.last_seen = time.monotonic()
        samples.append(_VelocitySample(x=float(x), z=float(z), ts=float(now_ts)))
        # Keep memory stable even if a stream stays open for a long time.
        while len(samples) > 1 and (now_ts - float(samples[0].ts)) > _VELOCITY_HISTORY_SECONDS:
            samples.popleft()

        raw_speed = 0.0
        raw_distance = 0.0
        raw_elapsed = 0.0
        raw_valid = False
        if len(samples) >= 2:
            prev = samples[-2]
            raw_elapsed = max(0.0, now_ts - float(prev.ts))
            raw_valid = raw_elapsed >= self._config.min_elapsed_seconds
            if raw_valid:
                raw_dx = x - float(prev.x)
                raw_dz = z - float(prev.z)
                raw_distance = math.sqrt((raw_dx * raw_dx) + (raw_dz * raw_dz))
                raw_speed = raw_distance / raw_elapsed if raw_elapsed > 0.0 else 0.0

        # Window: compute speed using a point ~N seconds ago to reduce jitter.
        ref = samples[0]
        cutoff = now_ts - float(_VELOCITY_WINDOW_SECONDS)
        for sample in samples:
            if float(sample.ts) <= cutoff:
                ref = sample
            else:
                break

        window_elapsed = max(0.0, now_ts - float(ref.ts))
        valid = window_elapsed >= self._config.min_elapsed_seconds and len(samples) >= 2
        window_distance = 0.0
        window_speed = 0.0
        if valid:
            window_dx = x - float(ref.x)
            window_dz = z - float(ref.z)
            window_distance = math.sqrt((window_dx * window_dx) + (window_dz * window_dz))
            window_speed = window_distance / window_elapsed if window_elapsed > 0.0 else 0.0

        moving = bool(state.moving)
        if valid:
            threshold = float(self._config.stopped_speed_threshold)
            stop_threshold = threshold * 0.8
            if moving:
                if window_speed <= stop_threshold:
                    moving = False
            else:
                if window_speed > 0 and window_speed >= threshold:
                    moving = True
            if not moving:
                ever_stopped = True

        if valid and moving and capture is not None:
            state.last_moving_at = now_ts
        state.last_speed_mps = float(window_speed)
        state.moving = bool(moving)
        state.ever_stopped = bool(ever_stopped)

        out_packet = self._annotate_packet(
            packet,
            speed=window_speed,
            distance=window_distance,
            elapsed=window_elapsed,
            moving=moving,
            valid=valid,
            ever_stopped=ever_stopped,
            raw_speed=raw_speed,
            raw_distance=raw_distance,
            raw_elapsed=raw_elapsed,
            raw_valid=raw_valid,
            window_seconds=_VELOCITY_WINDOW_SECONDS,
            reason=continuity_reason,
            vector={"x": window_dx / window_elapsed, "z": window_dz / window_elapsed} if valid else None,
            raw_vector={"x": raw_dx / raw_elapsed, "z": raw_dz / raw_elapsed} if raw_valid else None,
        )

        if packet.lifecycle == Lifecycle.CLOSE:
            return self._finalize_close(
                out_packet,
                key=key,
                valid=valid,
                moving=moving,
                ever_stopped=ever_stopped,
            )

        return self._apply_filter_mode(
            out_packet, valid=valid, moving=moving, ever_stopped=ever_stopped
        )

    def _annotate_packet(
        self,
        packet: Packet,
        *,
        speed: float,
        distance: float,
        elapsed: float,
        moving: bool,
        valid: bool,
        ever_stopped: bool,
        raw_speed: float,
        raw_distance: float,
        raw_elapsed: float,
        raw_valid: bool,
        window_seconds: float,
        reason: str,
        vector: dict[str, float] | None = None,
        raw_vector: dict[str, float] | None = None,
    ) -> Packet:
        payload = dict(packet.payload)
        state = self._state_by_key.get(_resolve_tracking_key(packet))
        arrival = None
        if valid and state is not None and state.capture is not None and state.last_moving_at is not None:
            if 0 <= _resolve_packet_time(packet, time_field="frame_ts") - state.last_moving_at <= self._config.evidence_timeout_seconds:
                arrival = {"observed_at": state.last_moving_at, "capture_instance": state.capture[0], "generation": state.capture[1],
                           "subject_id": str((packet.payload.get("subject") or {}).get("id") or ""),
                           "source_stream_id": str(packet.payload.get("source_stream_id") or packet.stream_id)}
        payload["velocity"] = {
            "vector_mps": vector,
            "vector_raw_mps": raw_vector,
            "world_reference": _velocity_reference(packet),
            "time_basis": _velocity_time_basis(packet),
            "arrival_evidence": arrival,
            "speed": float(speed),
            "speed_mps": float(speed),
            "speed_kmh": float(speed * 3.6),
            "distance": float(distance),
            "distance_m": float(distance),
            "elapsed_seconds": float(elapsed),
            "moving": bool(moving),
            "stopped": bool(valid and not moving),
            "valid": bool(valid),
            "ever_stopped": bool(ever_stopped),
            "speed_raw_mps": float(raw_speed),
            "speed_raw_kmh": float(raw_speed * 3.6),
            "distance_raw_m": float(raw_distance),
            "elapsed_raw_seconds": float(raw_elapsed),
            "valid_raw": bool(raw_valid),
            "window_seconds": float(window_seconds),
            "reason": str(reason or "").strip() or None,
        }
        return replace(packet, payload=payload)

    def _apply_filter_mode(
        self, packet: Packet, *, valid: bool, moving: bool, ever_stopped: bool
    ) -> list[Packet]:
        mode = self._config.filter_mode
        if mode == "stopped_once" and not ever_stopped:
            return []
        if mode == "always_moving" and ever_stopped:
            return []
        if mode == "stopped_now":
            if not valid or moving:
                return []
        if mode == "moving_now":
            if not valid or not moving:
                return []
        return [packet]


class LivePositionsConfig(BaseModel):
    composition_id: str = ""


class LivePositionsRuntime(TransformOperatorRuntime):
    """Expose transient counts and valid floor coordinates, never images or identities."""

    def __init__(self, config, dependencies=None):
        self.composition_id = config.get("composition_id")

    async def process_packet(self, packet, context):
        detections = (packet.payload.get("vision") or {}).get("detections")
        if not isinstance(detections, list):
            return []
        people = [item for item in detections if isinstance(item, dict) and item.get("label") == "person"]
        positions = []
        if self.composition_id and packet.metadata.get("ptz_geometry_safe") is not False:
            for person in people:
                anchor = person.get("world_anchor")
                if isinstance(anchor, dict) and all(
                    type(anchor.get(axis)) in (float, int) and math.isfinite(anchor[axis]) for axis in ("x", "z")
                ):
                    positions.append({"x": anchor["x"], "z": anchor["z"]})
        observation = {"count": len(people), "positions": positions}
        return [replace(packet, payload={"live_observation": observation}, artifacts={})]


def register_camera_postprocess_operators(registry: OperatorRegistry) -> None:
    registry.register_operator(
        operator_id="camera.live_positions",
        description="Report anonymous live detections and their available floor positions.",
        config_model=LivePositionsConfig, defaults=LivePositionsConfig().model_dump(),
        inputs=[{"name": "in", "required": True}], outputs=[{"name": "out"}],
        capabilities=["camera", "tracking"], requires_payload_keys=["vision"],
        produces_payload_keys=["live_observation"], share_strategy="by_signature",
        owner="com.toposync.cameras", runtime_factory=LivePositionsRuntime,
    )
    from .person_ground import register_person_ground_operator
    from .pointing import register_pointing_operator

    register_person_ground_operator(registry)
    register_pointing_operator(registry)
    registry.register_operator(
        operator_id="camera.frame_attach",
        description="Attaches frame artifacts from a secondary frame stream (e.g. HQ) to the current packet.",
        config_model=FrameAttachConfig,
        inputs=[{"name": "in", "required": True}, {"name": "frames", "required": True}],
        outputs=[{"name": "out"}],
        capabilities=["camera", "artifact"],
        defaults=FrameAttachConfig().model_dump(),
        share_strategy="by_signature",
        owner="com.toposync.cameras",
        runtime_factory=lambda config, _deps: FrameAttachRuntime(config),
    )
    registry.register_operator(
        operator_id="camera.image_crop",
        description="Crops stream frame artifact by a configured rectangle and writes a cropped artifact.",
        config_model=ImageCropConfig,
        inputs=[{"name": "in", "required": True}],
        outputs=[{"name": "out"}],
        capabilities=["camera", "artifact", "crop"],
        defaults=ImageCropConfig().model_dump(),
        requires_artifacts=[MAIN_ARTIFACT_NAME],
        produces_payload_keys=["frame_crop", "image_region"],
        produces_artifacts=[MAIN_ARTIFACT_NAME],
        expression_hints=[
            *_frame_crop_expression_hints(),
        ],
        pressure_behavior="block",
        state_kind="stateful_per_camera",
        share_strategy="by_signature",
        owner="com.toposync.cameras",
        runtime_factory=lambda config, deps: ImageCropRuntime(config, deps),
    )
    registry.register_operator(
        operator_id="camera.image_privacy",
        description="Applies a privacy effect inside a configured rectangular region and writes artifact.",
        config_model=ImagePrivacyConfig,
        inputs=[{"name": "in", "required": True}],
        outputs=[{"name": "out"}],
        capabilities=["camera", "artifact", "privacy"],
        defaults=ImagePrivacyConfig().model_dump(),
        execution_mode="thread_pool",
        requires_artifacts=[MAIN_ARTIFACT_NAME],
        produces_payload_keys=["frame_privacy"],
        produces_artifacts=[MAIN_ARTIFACT_NAME],
        expression_hints=[
            *_frame_privacy_expression_hints(),
        ],
        pressure_behavior="block",
        share_strategy="by_signature",
        owner="com.toposync.cameras",
        runtime_factory=lambda config, _deps: ImagePrivacyRuntime(config),
    )
    registry.register_operator(
        operator_id="camera.artifact_privacy",
        description="Removes selected image artifacts from the packet when a privacy expression matches, keeping metadata but reducing downstream image exposure.",
        config_model=ArtifactPrivacyConfig,
        inputs=[{"name": "in", "required": True}],
        outputs=[{"name": "out"}],
        capabilities=["camera", "artifact", "privacy", "expression"],
        defaults=ArtifactPrivacyConfig().model_dump(),
        produces_payload_keys=["artifact_privacy"],
        expression_hints=[
            *_artifact_privacy_expression_hints(),
        ],
        pressure_behavior="ignore",
        share_strategy="by_signature",
        owner="com.toposync.cameras",
        runtime_factory=lambda config, _deps: ArtifactPrivacyRuntime(config),
    )
    registry.register_operator(
        operator_id="camera.image_perspective_crop",
        description="Crops a quadrilateral region by perspective (homography) into a frontal rectangle and writes artifact.",
        config_model=ImagePerspectiveCropConfig,
        inputs=[{"name": "in", "required": True}],
        outputs=[{"name": "out"}],
        capabilities=["camera", "artifact", "crop", "perspective"],
        defaults=ImagePerspectiveCropConfig().model_dump(),
        execution_mode="thread_pool",
        requires_artifacts=[MAIN_ARTIFACT_NAME],
        produces_payload_keys=["frame_warp"],
        produces_artifacts=[MAIN_ARTIFACT_NAME],
        expression_hints=[
            *_frame_warp_expression_hints(),
        ],
        pressure_behavior="block",
        share_strategy="by_signature",
        owner="com.toposync.cameras",
        runtime_factory=lambda config, deps: ImagePerspectiveCropRuntime(config, deps),
    )
    registry.register_operator(
        operator_id="camera.image_adjust",
        description="Adjusts image color/levels (saturation/brightness/contrast/gamma) and writes artifact.",
        config_model=ImageAdjustConfig,
        inputs=[{"name": "in", "required": True}],
        outputs=[{"name": "out"}],
        capabilities=["camera", "artifact", "image_adjust"],
        defaults=ImageAdjustConfig().model_dump(),
        execution_mode="thread_pool",
        requires_artifacts=[MAIN_ARTIFACT_NAME],
        produces_payload_keys=[],
        produces_artifacts=[MAIN_ARTIFACT_NAME],
        expression_hints=[],
        pressure_behavior="block",
        share_strategy="by_signature",
        owner="com.toposync.cameras",
        runtime_factory=lambda config, _deps: ImageAdjustRuntime(config),
    )
    registry.register_operator(
        operator_id="camera.local_contrast_clahe",
        description="Applies CLAHE (local contrast) on luminance and writes artifact.",
        config_model=LocalContrastCLAHEConfig,
        inputs=[{"name": "in", "required": True}],
        outputs=[{"name": "out"}],
        capabilities=["camera", "artifact", "preprocess", "clahe"],
        defaults=LocalContrastCLAHEConfig().model_dump(),
        execution_mode="thread_pool",
        requires_artifacts=[MAIN_ARTIFACT_NAME],
        produces_payload_keys=[],
        produces_artifacts=[MAIN_ARTIFACT_NAME],
        expression_hints=[],
        pressure_behavior="block",
        share_strategy="by_signature",
        owner="com.toposync.cameras",
        runtime_factory=lambda config, _deps: LocalContrastCLAHERuntime(config),
    )
    registry.register_operator(
        operator_id="camera.unsharp_mask",
        description="Applies a light unsharp mask (sharpening) and writes artifact.",
        config_model=UnsharpMaskConfig,
        inputs=[{"name": "in", "required": True}],
        outputs=[{"name": "out"}],
        capabilities=["camera", "artifact", "preprocess", "sharpen"],
        defaults=UnsharpMaskConfig().model_dump(),
        execution_mode="thread_pool",
        requires_artifacts=[MAIN_ARTIFACT_NAME],
        produces_payload_keys=[],
        produces_artifacts=[MAIN_ARTIFACT_NAME],
        expression_hints=[],
        pressure_behavior="block",
        share_strategy="by_signature",
        owner="com.toposync.cameras",
        runtime_factory=lambda config, _deps: UnsharpMaskRuntime(config),
    )
    registry.register_operator(
        operator_id="camera.denoise_luma",
        description="Denoises luminance (Y) using a conservative filter and writes artifact.",
        config_model=DenoiseLumaConfig,
        inputs=[{"name": "in", "required": True}],
        outputs=[{"name": "out"}],
        capabilities=["camera", "artifact", "preprocess", "denoise"],
        defaults=DenoiseLumaConfig().model_dump(),
        execution_mode="thread_pool",
        requires_artifacts=[MAIN_ARTIFACT_NAME],
        produces_payload_keys=[],
        produces_artifacts=[MAIN_ARTIFACT_NAME],
        expression_hints=[],
        pressure_behavior="block",
        share_strategy="by_signature",
        owner="com.toposync.cameras",
        runtime_factory=lambda config, _deps: DenoiseLumaRuntime(config),
    )
    registry.register_operator(
        operator_id="camera.auto_gamma",
        description="Auto-adjusts gamma from luminance statistics with temporal smoothing and writes artifact.",
        config_model=AutoGammaConfig,
        inputs=[{"name": "in", "required": True}],
        outputs=[{"name": "out"}],
        capabilities=["camera", "artifact", "preprocess", "auto_levels"],
        defaults=AutoGammaConfig().model_dump(),
        execution_mode="thread_pool",
        requires_artifacts=[MAIN_ARTIFACT_NAME],
        produces_payload_keys=[],
        produces_artifacts=[MAIN_ARTIFACT_NAME],
        expression_hints=[],
        pressure_behavior="block",
        share_strategy="by_signature",
        owner="com.toposync.cameras",
        runtime_factory=lambda config, _deps: AutoGammaRuntime(config),
    )
    registry.register_operator(
        operator_id="camera.global_stabilize",
        description="Stabilizes frame translation (phase correlation) and writes artifact.",
        config_model=GlobalStabilizeConfig,
        inputs=[{"name": "in", "required": True}],
        outputs=[{"name": "out"}],
        capabilities=["camera", "artifact", "preprocess", "stabilize"],
        defaults=GlobalStabilizeConfig().model_dump(),
        execution_mode="thread_pool",
        requires_artifacts=[MAIN_ARTIFACT_NAME],
        produces_payload_keys=[],
        produces_artifacts=[MAIN_ARTIFACT_NAME],
        expression_hints=[],
        pressure_behavior="block",
        share_strategy="by_signature",
        owner="com.toposync.cameras",
        runtime_factory=lambda config, _deps: GlobalStabilizeRuntime(config),
    )
    registry.register_operator(
        operator_id="camera.lens_undistort",
        description="Undistorts lens distortion using camera calibration and writes artifact.",
        config_model=LensUndistortConfig,
        inputs=[{"name": "in", "required": True}],
        outputs=[{"name": "out"}],
        capabilities=["camera", "artifact", "preprocess", "undistort"],
        defaults=LensUndistortConfig().model_dump(),
        execution_mode="thread_pool",
        requires_artifacts=[MAIN_ARTIFACT_NAME],
        produces_payload_keys=[],
        produces_artifacts=[MAIN_ARTIFACT_NAME],
        expression_hints=[],
        pressure_behavior="block",
        share_strategy="by_signature",
        owner="com.toposync.cameras",
        runtime_factory=lambda config, _deps: LensUndistortRuntime(config),
    )
    registry.register_operator(
        operator_id="camera.image_resize",
        description="Resizes image artifacts in-memory (in-place) to reduce file sizes before storage.",
        config_model=ImageResizeConfig,
        inputs=[{"name": "in", "required": True}],
        outputs=[{"name": "out"}],
        capabilities=["camera", "artifact"],
        defaults=ImageResizeConfig().model_dump(),
        execution_mode="thread_pool",
        requires_artifacts=[MAIN_ARTIFACT_NAME],
        share_strategy="by_signature",
        pressure_behavior="block",
        owner="com.toposync.cameras",
        runtime_factory=lambda config, _deps: ImageResizeRuntime(config),
    )
    registry.register_operator(
        operator_id="camera.camera_mapping",
        description="Maps image position to world coordinates using calibrated camera views.",
        config_model=CameraMappingConfig,
        inputs=[{"name": "in", "required": True}],
        outputs=[{"name": "out"}],
        capabilities=["camera", "mapping", "metadata"],
        defaults=CameraMappingConfig().model_dump(),
        requires_payload_keys=["camera_id"],
        produces_payload_keys=["world", "mapping"],
        expression_hints=_world_mapping_expression_hints(),
        state_kind="stateful_per_camera",
        ordering="strict",
        share_strategy="by_signature",
        owner="com.toposync.cameras",
        diagnostics_factory=_camera_mapping_diagnostics,
        runtime_factory=lambda config, deps: CameraMappingRuntime(config, deps),
    )
    registry.register_operator(
        operator_id="camera.area_restriction",
        description="Filters packets by named world areas.",
        config_model=AreaRestrictionConfig,
        inputs=[{"name": "in", "required": True}],
        outputs=[{"name": "out"}],
        capabilities=["camera", "filter", "area"],
        defaults=AreaRestrictionConfig().model_dump(),
        requires_payload_keys=["world"],
        produces_payload_keys=["area_id", "area_label", "area_labels", "area_observation_started_at"],
        state_kind="stateful_per_subject",
        ordering="per_key",
        default_key_path="payload.subject.id",
        expression_hints=_area_restriction_expression_hints(),
        pressure_behavior="ignore",
        share_strategy="by_signature",
        owner="com.toposync.cameras",
        diagnostics_factory=_area_restriction_diagnostics,
        runtime_factory=lambda config, deps: AreaRestrictionRuntime(config, deps),
    )
    registry.register_operator(
        operator_id="camera.velocity_estimation",
        description="Estimates velocity from mapped world coordinates.",
        config_model=VelocityEstimationConfig,
        inputs=[{"name": "in", "required": True}],
        outputs=[{"name": "out"}],
        capabilities=["camera", "velocity", "metadata"],
        defaults=VelocityEstimationConfig().model_dump(),
        requires_payload_keys=["world", "frame_ts"],
        produces_payload_keys=["velocity"],
        expression_hints=_velocity_expression_hints(),
        state_kind="stateful_per_subject",
        ordering="per_key",
        default_key_path="payload.subject.id",
        share_strategy="by_signature",
        owner="com.toposync.cameras",
        runtime_factory=lambda config, _deps: VelocityEstimationRuntime(config),
    )


def _normalize_artifact_names(values: list[str]) -> list[str]:
    out: list[str] = []
    seen: set[str] = set()
    for raw in values:
        name = str(raw or "").strip()
        if name == "payload.frame":
            name = MAIN_ARTIFACT_NAME
        if not name or name in seen:
            continue
        out.append(name)
        seen.add(name)
    return out


def _ensure_original_artifact(packet: Packet) -> Packet:
    return packet


def _resolve_input_image(
    packet: Packet,
    *,
    input_artifact_name: str | None,
) -> tuple[str | None, Any | None]:
    artifact_name, data = resolve_image_artifact_for_data(
        packet, input_artifact_name=input_artifact_name
    )
    return artifact_name, data


def _deep_get(container: Any, dotted_key: str) -> Any:
    current = container
    for part in str(dotted_key or "").split("."):
        key = part.strip()
        if not key:
            return None
        if not isinstance(current, dict):
            return None
        current = current.get(key)
    return current


def _read_bbox01(packet: Packet, *, bbox_field: str) -> tuple[float, float, float, float] | None:
    def normalize(raw: Any) -> tuple[float, float, float, float] | None:
        if isinstance(raw, (list, tuple)) and len(raw) >= 4:
            try:
                values = [float(raw[0]), float(raw[1]), float(raw[2]), float(raw[3])]
            except Exception:
                values = []
            if values:
                return _normalize_bbox01((values[0], values[1], values[2], values[3]))
        return None

    field = str(bbox_field or "").strip()
    if field:
        path = field[len("payload.") :] if field.startswith("payload.") else field
        bbox = normalize(_deep_get(packet.payload, path))
        if bbox is not None:
            return bbox

    subject = packet.payload.get("subject")
    if isinstance(subject, dict):
        bbox = normalize(subject.get("bbox01"))
        if bbox is not None:
            return bbox

    vision = packet.payload.get("vision")
    if isinstance(vision, dict):
        for key in ("tracks", "detections", "segmentations"):
            raw_items = vision.get(key)
            if not isinstance(raw_items, list):
                continue
            for raw_item in raw_items:
                if not isinstance(raw_item, dict):
                    continue
                bbox = normalize(raw_item.get("bbox01"))
                if bbox is not None:
                    return bbox
    return None


def _image_point_from_bbox01(raw: Any) -> tuple[float, float] | None:
    if not isinstance(raw, (list, tuple)) or len(raw) < 4:
        return None
    try:
        values = [float(raw[0]), float(raw[1]), float(raw[2]), float(raw[3])]
    except Exception:
        return None
    if not all(math.isfinite(value) for value in values):
        return None
    x1, y1, x2, y2 = _normalize_bbox01((values[0], values[1], values[2], values[3]))
    return ((x1 + x2) / 2.0, float(y2))


def _read_bbox01_from_artifact(artifact: Artifact) -> tuple[float, float, float, float] | None:
    meta = artifact.metadata if isinstance(artifact.metadata, dict) else {}
    raw = meta.get("bbox01")
    if isinstance(raw, (list, tuple)) and len(raw) >= 4:
        try:
            values = [float(raw[0]), float(raw[1]), float(raw[2]), float(raw[3])]
        except Exception:
            values = []
        if values:
            return _normalize_bbox01((values[0], values[1], values[2], values[3]))
    return None


def _payload_transform_targets_artifact(raw: Any, *, selected_artifact_name: str | None) -> bool:
    if not isinstance(raw, dict):
        return False
    target_name = normalize_artifact_name(raw.get("output_artifact_name"), default="")
    selected_name = normalize_artifact_name(selected_artifact_name, default=MAIN_ARTIFACT_NAME)
    return bool(target_name and selected_name and target_name == selected_name)


def _read_frame_crop_bbox01(
    packet: Packet,
    *,
    selected_artifact_name: str | None,
) -> tuple[float, float, float, float] | None:
    crop = packet.payload.get("frame_crop")
    if not _payload_transform_targets_artifact(crop, selected_artifact_name=selected_artifact_name):
        return None
    raw = crop.get("bbox01")
    if isinstance(raw, (list, tuple)) and len(raw) >= 4:
        try:
            values = [float(raw[0]), float(raw[1]), float(raw[2]), float(raw[3])]
        except Exception:
            values = []
        if values:
            return _normalize_bbox01((values[0], values[1], values[2], values[3]))
    return None


def _read_frame_warp(
    packet: Packet, *, selected_artifact_name: str | None
) -> dict[str, Any] | None:
    warp = packet.payload.get("frame_warp")
    if not _payload_transform_targets_artifact(warp, selected_artifact_name=selected_artifact_name):
        return None
    if str(warp.get("kind", "")).strip().lower() != "perspective":
        return None

    raw = warp.get("homography")
    if not isinstance(raw, list) or len(raw) != 3:
        return None
    H: list[list[float]] = []
    try:
        for row in raw:
            if not isinstance(row, list) or len(row) != 3:
                return None
            H.append([float(row[0]), float(row[1]), float(row[2])])
    except Exception:
        return None

    try:
        src_w = int(warp.get("source_frame_width"))
        src_h = int(warp.get("source_frame_height"))
        dst_w = int(warp.get("dest_frame_width"))
        dst_h = int(warp.get("dest_frame_height"))
    except Exception:
        return None
    if src_w <= 1 or src_h <= 1 or dst_w <= 1 or dst_h <= 1:
        return None

    return {
        "homography": H,
        "source_frame_width": src_w,
        "source_frame_height": src_h,
        "dest_frame_width": dst_w,
        "dest_frame_height": dst_h,
    }


def _expand_bbox01(
    bbox01: tuple[float, float, float, float], *, padding_ratio: float
) -> tuple[float, float, float, float]:
    ratio = float(padding_ratio)
    if ratio <= 0.0:
        return bbox01
    x1, y1, x2, y2 = bbox01
    width = max(0.0, float(x2) - float(x1))
    height = max(0.0, float(y2) - float(y1))
    pad_x = width * ratio
    pad_y = height * ratio
    return _normalize_bbox01((x1 - pad_x, y1 - pad_y, x2 + pad_x, y2 + pad_y))


def _bbox01_to_px(
    bbox01: tuple[float, float, float, float],
    *,
    width: int,
    height: int,
) -> tuple[int, int, int, int]:
    w = int(width)
    h = int(height)
    if w <= 1 or h <= 1:
        return (0, 0, 0, 0)
    x1, y1, x2, y2 = bbox01
    px1 = max(0, min(w - 1, int(x1 * w)))
    py1 = max(0, min(h - 1, int(y1 * h)))
    px2 = max(px1 + 1, min(w, int(math.ceil(x2 * w))))
    py2 = max(py1 + 1, min(h, int(math.ceil(y2 * h))))
    return (px1, py1, px2, py2)


def _crop_bbox01(
    *,
    image: Any,
    bbox01: tuple[float, float, float, float],
    min_crop_size_px: int,
) -> Any | None:
    shape = getattr(image, "shape", None)
    if not shape or len(shape) < 2:
        return None
    height = int(shape[0])
    width = int(shape[1])
    if width <= 1 or height <= 1:
        return None

    x1, y1, x2, y2 = bbox01
    px1 = max(0, min(width - 1, int(x1 * width)))
    py1 = max(0, min(height - 1, int(y1 * height)))
    px2 = max(px1 + 1, min(width, int(math.ceil(x2 * width))))
    py2 = max(py1 + 1, min(height, int(math.ceil(y2 * height))))
    if (px2 - px1) < int(min_crop_size_px) or (py2 - py1) < int(min_crop_size_px):
        return None

    try:
        crop = image[py1:py2, px1:px2]
    except Exception:
        return None
    try:
        return crop.copy()
    except Exception:
        return crop


def _points_to_pixels(
    points: list[tuple[float, float]],
    *,
    units: str,
    width: int,
    height: int,
) -> list[tuple[float, float]] | None:
    w = int(width)
    h = int(height)
    if w <= 1 or h <= 1:
        return None
    mode = str(units or "").strip().lower() or "percent"
    out: list[tuple[float, float]] = []
    for x_raw, y_raw in points:
        try:
            x = float(x_raw)
            y = float(y_raw)
        except Exception:
            return None
        if not math.isfinite(x) or not math.isfinite(y):
            return None
        if mode == "percent":
            x = (x / 100.0) * float(w)
            y = (y / 100.0) * float(h)
        x = max(0.0, min(float(w - 1), x))
        y = max(0.0, min(float(h - 1), y))
        out.append((x, y))
    if len(out) != 4:
        return None
    return out


def _order_quad_points(points_px: list[tuple[float, float]]) -> list[tuple[float, float]] | None:
    if len(points_px) != 4:
        return None
    pts: list[tuple[float, float]] = []
    seen: set[tuple[float, float]] = set()
    for x_raw, y_raw in points_px:
        try:
            x = float(x_raw)
            y = float(y_raw)
        except Exception:
            return None
        if not math.isfinite(x) or not math.isfinite(y):
            return None
        key = (round(x, 6), round(y, 6))
        if key in seen:
            return None
        seen.add(key)
        pts.append((x, y))

    x_sorted = sorted(pts, key=lambda item: (item[0], item[1]))
    if len(x_sorted) != 4:
        return None
    left_most = sorted(x_sorted[:2], key=lambda item: (item[1], item[0]))
    right_most = x_sorted[2:]
    if len(left_most) != 2 or len(right_most) != 2:
        return None

    tl, bl = left_most
    distances = sorted(
        (
            ((point[0] - tl[0]) ** 2) + ((point[1] - tl[1]) ** 2),
            point,
        )
        for point in right_most
    )
    if len(distances) != 2:
        return None
    tr = distances[0][1]
    br = distances[1][1]
    ordered = [tl, tr, br, bl]

    polygon_area = 0.0
    for index, (x1, y1) in enumerate(ordered):
        x2, y2 = ordered[(index + 1) % len(ordered)]
        polygon_area += (x1 * y2) - (y1 * x2)
    if not math.isfinite(polygon_area) or abs(polygon_area) <= 1e-6:
        return None
    return ordered


def _parse_ratio_preset(value: str) -> tuple[float, float] | None:
    preset = str(value or "").strip().lower()
    if preset == "1:1":
        return (1.0, 1.0)
    if preset == "4:3":
        return (4.0, 3.0)
    if preset == "16:9":
        return (16.0, 9.0)
    if preset == "3:4":
        return (3.0, 4.0)
    if preset == "9:16":
        return (9.0, 16.0)
    return None


def _resolve_perspective_output_size(
    ordered_points_px: list[tuple[float, float]],
    *,
    output_ratio_preset: str,
    min_output_edge_px: int,
    max_output_edge_px: int,
) -> tuple[int, int] | None:
    if len(ordered_points_px) != 4:
        return None
    tl, tr, br, bl = ordered_points_px

    def dist(a: tuple[float, float], b: tuple[float, float]) -> float:
        return math.hypot(float(a[0]) - float(b[0]), float(a[1]) - float(b[1]))

    width_est = max(dist(tl, tr), dist(bl, br))
    height_est = max(dist(tl, bl), dist(tr, br))
    if not math.isfinite(width_est) or not math.isfinite(height_est):
        return None
    if width_est <= 1.0 or height_est <= 1.0:
        return None

    ratio = _parse_ratio_preset(output_ratio_preset)
    if ratio is None:
        out_w = int(round(width_est))
        out_h = int(round(height_est))
    else:
        rw, rh = ratio
        if rw <= 0.0 or rh <= 0.0:
            return None
        scale = math.sqrt((width_est * height_est) / (rw * rh))
        out_w = int(round(scale * rw))
        out_h = int(round(scale * rh))

    out_w = max(1, out_w)
    out_h = max(1, out_h)

    max_edge = max(out_w, out_h)
    limit = int(max_output_edge_px)
    if limit > 0 and max_edge > limit:
        factor = float(limit) / float(max_edge)
        out_w = int(round(out_w * factor))
        out_h = int(round(out_h * factor))

    min_edge = min(out_w, out_h)
    if out_w < int(min_output_edge_px) or out_h < int(min_output_edge_px) or min_edge <= 1:
        return None
    return (out_w, out_h)


def _warp_perspective_opencv(
    image: Any,
    ordered_points_px: list[tuple[float, float]],
    dst_w: int,
    dst_h: int,
    *,
    interpolation: str,
    border_mode: str,
    border_value: int,
) -> dict[str, Any]:
    try:
        import cv2  # type: ignore
        import numpy as np  # type: ignore
    except Exception as exc:  # noqa: BLE001
        raise RuntimeError(
            "camera.image_perspective_crop requires opencv-python-headless and numpy"
        ) from exc

    arr = np.asarray(image)
    if arr.size == 0:
        return {"image": None}
    if arr.dtype != np.uint8:
        arr = arr.astype(np.uint8, copy=False)
    src = np.asarray(ordered_points_px, dtype=np.float32).reshape(4, 2)
    if not np.isfinite(src).all():
        return {"image": None}

    w = int(dst_w)
    h = int(dst_h)
    if w <= 1 or h <= 1:
        return {"image": None}

    dst = np.asarray(
        [
            [0.0, 0.0],
            [float(w - 1), 0.0],
            [float(w - 1), float(h - 1)],
            [0.0, float(h - 1)],
        ],
        dtype=np.float32,
    )
    try:
        H = cv2.getPerspectiveTransform(src, dst)
    except Exception:
        return {"image": None}
    try:
        H_inv = np.linalg.inv(H)
    except Exception:
        return {"image": None}

    interp = str(interpolation or "").strip().lower()
    if interp == "nearest":
        flags = cv2.INTER_NEAREST
    elif interp == "cubic":
        flags = cv2.INTER_CUBIC
    elif interp == "area":
        flags = cv2.INTER_AREA
    else:
        flags = cv2.INTER_LINEAR

    border = str(border_mode or "").strip().lower()
    if border == "replicate":
        bmode = cv2.BORDER_REPLICATE
    else:
        bmode = cv2.BORDER_CONSTANT

    warped = cv2.warpPerspective(
        np.ascontiguousarray(arr),
        H,
        (w, h),
        flags=flags,
        borderMode=bmode,
        borderValue=int(border_value),
    )
    return {
        "image": warped,
        "homography": [[float(v) for v in row] for row in H.tolist()],
        "homography_inv": [[float(v) for v in row] for row in H_inv.tolist()],
    }


def _resolve_image_point(
    packet: Packet, *, bbox_field: str, image_uv_field: str
) -> tuple[float, float] | None:
    image_uv = packet.payload.get(image_uv_field)
    if isinstance(image_uv, dict):
        try:
            u = float(image_uv.get("u"))
            v = float(image_uv.get("v"))
            if 0.0 <= u <= 1.0 and 0.0 <= v <= 1.0:
                return (u, v)
        except Exception:
            pass
    bbox = _read_bbox01(packet, bbox_field=bbox_field)
    if bbox is None:
        return None
    # To map to the "ground" (world x/z plane), the most stable point tends to be the bbox base (bottom-center).
    return _image_point_from_bbox01(bbox)


def _resolve_camera_id(packet: Packet, *, camera_id_override: str) -> str:
    camera_id = str(camera_id_override or "").strip()
    if camera_id:
        return camera_id
    return resolve_source_device_id(packet)


def _resolve_camera_source_scope(packet: Packet) -> tuple[str | None, str | None, str | None]:
    source = get_source_descriptor(packet)
    source_id = (
        resolve_source_id(packet) or str(packet.payload.get("camera_source_id") or "").strip()
    )
    source_role = str(source.get("role") or "").strip()
    source_view_id = str(source.get("view_id") or "").strip()
    return source_id or None, source_role or None, source_view_id or None


def _control_point_set_matches_source_scope(
    control_point_set: ControlPointSet,
    *,
    source_id: str | None,
    source_role: str | None,
    source_view_id: str | None = None,
) -> bool:
    if control_point_set.physical_view_id:
        if source_view_id != control_point_set.physical_view_id:
            return False
    if control_point_set.compatible_view_ids:
        if source_view_id is None or source_view_id not in control_point_set.compatible_view_ids:
            return False
    if control_point_set.compatible_source_ids:
        if source_id is None or source_id not in control_point_set.compatible_source_ids:
            return False
        if source_role is not None and control_point_set.compatible_roles:
            if source_role not in control_point_set.compatible_roles:
                return False
    elif control_point_set.compatible_roles:
        if source_role is None or source_role not in control_point_set.compatible_roles:
            return False
    else:
        return source_role in {"main", "sub"}
    return True


def _parse_control_point_pairs(value: Any) -> list[ControlPointPair]:
    raw = value if isinstance(value, list) else []
    out: list[ControlPointPair] = []
    for item in raw:
        rec = item if isinstance(item, dict) else {}
        image = rec.get("image") if isinstance(rec.get("image"), dict) else {}
        world = rec.get("world") if isinstance(rec.get("world"), dict) else {}
        try:
            u = float(image.get("x"))
            v = float(image.get("y"))
            x = float(world.get("x"))
            z = float(world.get("z"))
        except Exception:
            continue
        if not (0.0 <= u <= 1.0 and 0.0 <= v <= 1.0):
            continue
        out.append(ControlPointPair(image_u=u, image_v=v, world_x=x, world_z=z))
    return out


def _parse_pose_reference(value: Any) -> PoseReference | None:
    rec = value if isinstance(value, dict) else {}
    pan = _optional_float(rec.get("pan"))
    tilt = _optional_float(rec.get("tilt"))
    zoom = _optional_float(rec.get("zoom"))
    preset_token = str(rec.get("preset_token") or "").strip() or None
    preset_name = str(rec.get("preset_name") or "").strip() or None
    if pan is None and tilt is None and zoom is None and not preset_token and not preset_name:
        return None
    return PoseReference(
        pan=pan, tilt=tilt, zoom=zoom, preset_token=preset_token, preset_name=preset_name
    )


def _normalize_stream_scope_values(value: Any) -> tuple[str, ...]:
    raw = value if isinstance(value, list) else []
    normalized: list[str] = []
    for item in raw:
        text = str(item or "").strip()
        if text and text not in normalized:
            normalized.append(text)
    return tuple(normalized)


def _parse_calibrated_view_stream_scope(
    value: Any,
) -> tuple[tuple[str, ...], tuple[str, ...], tuple[str, ...], str | None]:
    if not isinstance(value, dict):
        return (), (), (), None
    compatible_source_ids = _normalize_stream_scope_values(value.get("compatible_source_ids"))
    compatible_roles = _normalize_stream_scope_values(value.get("compatible_roles")) or (
        "main",
        "sub",
    )
    compatible_view_ids = _normalize_stream_scope_values(value.get("compatible_view_ids"))
    physical_view_id = str(value.get("physical_view_id") or "").strip() or None
    return compatible_source_ids, compatible_roles, compatible_view_ids, physical_view_id


def _parse_visual_pose_signature(value: Any) -> VisualPoseSignature | None:
    if not isinstance(value, dict):
        return None
    try:
        parsed = CameraMappingVisualPoseSignature.model_validate(value)
    except Exception:
        return None
    return VisualPoseSignature(
        algorithm=parsed.algorithm,
        keypoint_count=int(parsed.keypoint_count),
        keypoints_base64=parsed.keypoints_base64,
        descriptors_base64=parsed.descriptors_base64,
        original_width=int(parsed.original_width),
        original_height=int(parsed.original_height),
        digest_sha256=parsed.digest_sha256,
    )


def _parse_control_point_sets(value: Any) -> list[ControlPointSet]:
    raw = value if isinstance(value, list) else []
    out: list[ControlPointSet] = []
    for index, item in enumerate(raw):
        rec = item if isinstance(item, dict) else {}
        set_id = str(rec.get("id") or "").strip()
        if not set_id:
            continue
        label = str(rec.get("label") or "").strip() or set_id or f"view-{index + 1}"
        control_points = tuple(_parse_control_point_pairs(rec.get("control_points")))
        out.append(
            ControlPointSet(
                id=set_id,
                label=label,
                pose_reference=_parse_pose_reference(rec.get("pose_reference")),
                control_points=control_points,
            )
        )
    return out


def _parse_refinement_points(value: Any) -> tuple[ControlPointRefinementPoint, ...]:
    rec = value if isinstance(value, dict) else {}
    if str(rec.get("model") or "local_rbf_v1").strip() != "local_rbf_v1":
        return ()
    raw_points = rec.get("points")
    if not isinstance(raw_points, list):
        return ()

    out: list[ControlPointRefinementPoint] = []
    for index, item in enumerate(raw_points[:24]):
        point = item if isinstance(item, dict) else {}
        image = point.get("image") if isinstance(point.get("image"), dict) else {}
        world = point.get("world") if isinstance(point.get("world"), dict) else {}
        try:
            image_u = float(image.get("x"))
            image_v = float(image.get("y"))
            world_x = float(world.get("x"))
            world_z = float(world.get("z"))
        except Exception:
            continue
        if not all(math.isfinite(value) for value in (image_u, image_v, world_x, world_z)):
            continue
        if not (0.0 <= image_u <= 1.0 and 0.0 <= image_v <= 1.0):
            continue
        point_id = str(point.get("id") or "").strip() or f"refinement-{index + 1}"
        out.append(
            ControlPointRefinementPoint(
                id=point_id,
                image_u=image_u,
                image_v=image_v,
                world_x=world_x,
                world_z=world_z,
            )
        )
    return tuple(out)


def _boundary_image_for_edge(edge: str, t: float) -> tuple[float, float]:
    normalized_t = max(0.0, min(1.0, float(t)))
    if edge == "top":
        return normalized_t, 0.0
    if edge == "right":
        return 1.0, normalized_t
    if edge == "bottom":
        return 1.0 - normalized_t, 1.0
    return 0.0, 1.0 - normalized_t


def _parse_boundary_refinement_points(
    value: Any,
) -> tuple[ControlPointBoundaryRefinementPoint, ...]:
    rec = value if isinstance(value, dict) else {}
    if str(rec.get("model") or "edge_handles_v1").strip() != "edge_handles_v1":
        return ()
    raw_points = rec.get("points")
    if not isinstance(raw_points, list):
        return ()

    out: list[ControlPointBoundaryRefinementPoint] = []
    per_edge: dict[str, int] = {}
    valid_edges = {"top", "right", "bottom", "left"}
    for index, item in enumerate(raw_points):
        if len(out) >= 32:
            break
        point = item if isinstance(item, dict) else {}
        edge = str(point.get("edge") or "").strip()
        world = point.get("world") if isinstance(point.get("world"), dict) else {}
        try:
            t = float(point.get("t"))
            world_x = float(world.get("x"))
            world_z = float(world.get("z"))
        except Exception:
            continue
        if edge not in valid_edges:
            continue
        if not all(math.isfinite(value) for value in (t, world_x, world_z)):
            continue
        if not 0.0 <= t <= 1.0:
            continue
        edge_count = per_edge.get(edge, 0)
        if edge_count >= 8:
            continue
        per_edge[edge] = edge_count + 1
        image_u, image_v = _boundary_image_for_edge(edge, t)
        point_id = str(point.get("id") or "").strip() or f"boundary-{index + 1}"
        out.append(
            ControlPointBoundaryRefinementPoint(
                id=point_id,
                edge=edge,  # type: ignore[arg-type]
                t=t,
                image_u=image_u,
                image_v=image_v,
                world_x=world_x,
                world_z=world_z,
            )
        )
    return tuple(out)


def _control_point_set_from_calibrated_view_record(
    value: Any, *, index: int = 0, require_ready: bool = True
) -> ControlPointSet | None:
    rec = value if isinstance(value, dict) else {}
    view_id = str(rec.get("id") or "").strip()
    if not view_id:
        return None
    label = str(rec.get("label") or "").strip() or view_id or f"view-{index + 1}"
    projection_model = (
        rec.get("projection_model") if isinstance(rec.get("projection_model"), dict) else {}
    )
    compatible_source_ids, compatible_roles, compatible_view_ids, physical_view_id = (
        _parse_calibrated_view_stream_scope(rec.get("stream_scope"))
    )
    if str(projection_model.get("type") or "").strip() == "camera_ray_ground_v2":
        try:
            parsed = CameraMappingRayGroundProjectionModel.model_validate(projection_model)
        except Exception:
            return None
        quality_record = (
            rec.get("projection_quality") if isinstance(rec.get("projection_quality"), dict) else {}
        )
        if require_ready and str(quality_record.get("status") or "").strip() != "ready":
            return None
        if not physical_view_id:
            return None
        lens_raw = parsed.lens
        lens = GroundLens(
            type=lens_raw.type,
            fx=float(getattr(lens_raw, "fx", 1.0)),
            fy=float(getattr(lens_raw, "fy", 1.0)),
            cx=float(getattr(lens_raw, "cx", 0.5)),
            cy=float(getattr(lens_raw, "cy", 0.5)),
            coefficients=tuple(float(value) for value in getattr(lens_raw, "coefficients", [])),
        )
        points = tuple(
            GroundCalibrationPoint(
                id=point.id,
                role=point.role,
                image_u=float(point.image.x),
                image_v=float(point.image.y),
                world_x=float(point.world.x),
                world_z=float(point.world.z),
            )
            for point in parsed.correspondences
        )
        fit_points = tuple(
            ControlPointPair(
                image_u=point.image_u,
                image_v=point.image_v,
                world_x=point.world_x,
                world_z=point.world_z,
            )
            for point in points
            if point.role == "fit"
        )
        if len(fit_points) < 4:
            return None
        return ControlPointSet(
            id=view_id,
            label=label,
            pose_reference=_parse_pose_reference(rec.get("pose_reference")),
            control_points=fit_points,
            compatible_source_ids=compatible_source_ids,
            compatible_roles=compatible_roles,
            compatible_view_ids=compatible_view_ids,
            physical_view_id=physical_view_id,
            visual_pose_signature=_parse_visual_pose_signature(
                projection_model.get("visual_pose_signature")
            ),
            ground_projection=GroundProjectionSpec(lens=lens, points=points, source_geometry=parsed.source_geometry.model_dump()),
            requires_pose_evidence=bool(rec.get("requires_pose_evidence")),
        )
    if str(projection_model.get("type") or "image_quad_on_world") != "image_quad_on_world":
        return None
    image_region = (
        projection_model.get("image_region")
        if isinstance(projection_model.get("image_region"), dict)
        else {}
    )
    world_quad = (
        projection_model.get("world_quad")
        if isinstance(projection_model.get("world_quad"), dict)
        else {}
    )
    top_left_image = (
        image_region.get("top_left")
        if isinstance(image_region.get("top_left"), dict)
        else {"x": 0.0, "y": 0.0}
    )
    bottom_right_image = (
        image_region.get("bottom_right")
        if isinstance(image_region.get("bottom_right"), dict)
        else {"x": 1.0, "y": 1.0}
    )
    try:
        image_left = float(top_left_image.get("x"))
        image_top = float(top_left_image.get("y"))
        image_right = float(bottom_right_image.get("x"))
        image_bottom = float(bottom_right_image.get("y"))
    except Exception:
        return None
    if not (
        0.0 <= image_left <= 1.0
        and 0.0 <= image_top <= 1.0
        and 0.0 <= image_right <= 1.0
        and 0.0 <= image_bottom <= 1.0
    ):
        return None
    if image_right <= image_left or image_bottom <= image_top:
        return None

    def _world(corner: str) -> tuple[float, float] | None:
        raw = world_quad.get(corner) if isinstance(world_quad.get(corner), dict) else {}
        try:
            x = float(raw.get("x"))
            z = float(raw.get("z"))
        except Exception:
            return None
        if not math.isfinite(x) or not math.isfinite(z):
            return None
        return x, z

    top_left_world = _world("top_left")
    top_right_world = _world("top_right")
    bottom_right_world = _world("bottom_right")
    bottom_left_world = _world("bottom_left")
    if not top_left_world or not top_right_world or not bottom_right_world or not bottom_left_world:
        return None

    control_points = (
        ControlPointPair(
            image_u=image_left,
            image_v=image_top,
            world_x=top_left_world[0],
            world_z=top_left_world[1],
        ),
        ControlPointPair(
            image_u=image_right,
            image_v=image_top,
            world_x=top_right_world[0],
            world_z=top_right_world[1],
        ),
        ControlPointPair(
            image_u=image_right,
            image_v=image_bottom,
            world_x=bottom_right_world[0],
            world_z=bottom_right_world[1],
        ),
        ControlPointPair(
            image_u=image_left,
            image_v=image_bottom,
            world_x=bottom_left_world[0],
            world_z=bottom_left_world[1],
        ),
    )
    return ControlPointSet(
        id=view_id,
        label=label,
        pose_reference=_parse_pose_reference(rec.get("pose_reference")),
        control_points=control_points,
        refinement_points=_parse_refinement_points(projection_model.get("refinement")),
        boundary_refinement_points=_parse_boundary_refinement_points(projection_model.get("boundary_refinement")),
        compatible_source_ids=compatible_source_ids,
        compatible_roles=compatible_roles,
        compatible_view_ids=compatible_view_ids,
        physical_view_id=physical_view_id,
        visual_pose_signature=_parse_visual_pose_signature(
            projection_model.get("visual_pose_signature")
        ),
    )


def _parse_calibrated_views_as_control_point_sets(value: Any) -> list[ControlPointSet]:
    raw = value if isinstance(value, list) else []
    out: list[ControlPointSet] = []
    for index, item in enumerate(raw):
        control_point_set = _control_point_set_from_calibrated_view_record(item, index=index)
        if control_point_set is not None and len(control_point_set.control_points) >= 4:
            out.append(control_point_set)
    return out


def _parse_mapping_control_point_sets_from_props(props: dict[str, Any]) -> list[ControlPointSet]:
    if "metric_calibrations" in props:
        return _parse_metric_calibrations_from_props(props)
    calibrated = _parse_calibrated_views_as_control_point_sets(props.get("calibrated_views"))
    if calibrated:
        return calibrated
    return _parse_control_point_sets(props.get("control_point_sets"))


def _parse_metric_calibrations_from_props(props: dict[str, Any]) -> list[ControlPointSet]:
    # Preserve old metric data until explicitly moved; a panorama has no metric extrinsics.
    records = props.get("metric_calibrations") if "metric_calibrations" in props else props.get("calibrated_views")
    return [item for item in _parse_calibrated_views_as_control_point_sets(records)
            if item.ground_projection is not None]


def _control_point_sets_from_models(
    value: list[CameraMappingControlPointSet],
) -> tuple[ControlPointSet, ...]:
    out: list[ControlPointSet] = []
    for index, item in enumerate(value):
        control_points = tuple(
            ControlPointPair(
                image_u=float(point.image.x),
                image_v=float(point.image.y),
                world_x=float(point.world.x),
                world_z=float(point.world.z),
            )
            for point in item.control_points
        )
        pose = item.pose_reference
        out.append(
            ControlPointSet(
                id=str(item.id or "").strip(),
                label=str(item.label or "").strip()
                or str(item.id or "").strip()
                or f"view-{index + 1}",
                pose_reference=(
                    PoseReference(
                        pan=pose.pan,
                        tilt=pose.tilt,
                        zoom=pose.zoom,
                        preset_token=pose.preset_token,
                        preset_name=pose.preset_name,
                    )
                    if pose is not None
                    else None
                ),
                control_points=control_points,
            )
        )
    return tuple(item for item in out if item.id and len(item.control_points) >= 4)


def _control_point_sets_from_calibrated_view_models(value: list[CameraMappingCalibratedView]) -> tuple[ControlPointSet, ...]:
    raw: list[dict[str, Any]] = []
    for item in value:
        record = item.model_dump(mode="json")
        if "stream_scope" not in item.model_fields_set:
            record.pop("stream_scope", None)
        raw.append(record)
    return tuple(_parse_calibrated_views_as_control_point_sets(raw))


def _read_pan_tilt_zoom_state(value: Any) -> PanTiltZoomState | None:
    rec = value if isinstance(value, dict) else {}
    pan = _optional_float(rec.get("pan"))
    tilt = _optional_float(rec.get("tilt"))
    zoom = _optional_float(rec.get("zoom"))
    move_status = str(rec.get("move_status") or "").strip() or None
    utc_time = str(rec.get("utc_time") or "").strip() or None
    error = str(rec.get("error") or "").strip() or None
    source = str(rec.get("source") or "").strip() or None
    confidence = _optional_float(rec.get("confidence"))
    preset_token = str(rec.get("preset_token") or "").strip() or None
    preset_name = str(rec.get("preset_name") or "").strip() or None
    geometry_safe = rec.get("geometry_safe") if isinstance(rec.get("geometry_safe"), bool) else None
    motion_epoch = _optional_non_negative_int(rec.get("motion_epoch"))
    motion_state = str(rec.get("motion_state") or "").strip() or None
    physical_updated_at = _optional_float(rec.get("physical_updated_at"))
    if (
        pan is None
        and tilt is None
        and zoom is None
        and move_status is None
        and utc_time is None
        and error is None
        and source is None
        and confidence is None
        and preset_token is None
        and preset_name is None
        and geometry_safe is None
        and motion_epoch is None
        and motion_state is None
        and physical_updated_at is None
    ):
        return None
    return PanTiltZoomState(
        pan=pan,
        tilt=tilt,
        zoom=zoom,
        move_status=move_status,
        utc_time=utc_time,
        error=error,
        source=source,
        confidence=confidence,
        preset_token=preset_token,
        preset_name=preset_name,
        geometry_safe=geometry_safe,
        motion_epoch=motion_epoch,
        motion_state=motion_state,
        physical_updated_at=physical_updated_at,
    )


def _pan_tilt_zoom_state_from_control_snapshot(value: Any) -> PanTiltZoomState | None:
    """Normalize a controller or direct ONVIF status payload for mapping selection."""
    rec = value if isinstance(value, dict) else {}
    for nested_key in ("physical", "status", "ptz_status"):
        nested = rec.get(nested_key)
        if isinstance(nested, dict):
            return _read_pan_tilt_zoom_state({**rec, **nested})
    return _read_pan_tilt_zoom_state(rec)


def _pan_tilt_zoom_state_to_payload(value: PanTiltZoomState | None) -> dict[str, Any] | None:
    if value is None:
        return None
    return {
        "pan": value.pan,
        "tilt": value.tilt,
        "zoom": value.zoom,
        "move_status": value.move_status,
        "utc_time": value.utc_time,
        "error": value.error,
        "source": value.source,
        "confidence": value.confidence,
        "preset_token": value.preset_token,
        "preset_name": value.preset_name,
        "geometry_safe": value.geometry_safe,
        "motion_epoch": value.motion_epoch,
        "motion_state": value.motion_state,
        "physical_updated_at": value.physical_updated_at,
    }


def _optional_float(value: Any) -> float | None:
    if value is None or value == "":
        return None
    try:
        parsed = float(value)
    except Exception:
        return None
    if not math.isfinite(parsed):
        return None
    return parsed


def _optional_non_negative_int(value: Any) -> int | None:
    if value is None or value == "":
        return None
    try:
        parsed = int(value)
    except Exception:
        return None
    return parsed if parsed >= 0 else None


def _point_in_polygon(*, x: float, z: float, polygon: list[tuple[float, float]]) -> bool:
    if len(polygon) < 3:
        return False
    inside = False
    previous_index = len(polygon) - 1
    for current_index, (current_x, current_z) in enumerate(polygon):
        prev_x, prev_z = polygon[previous_index]
        intersects = ((current_z > z) != (prev_z > z)) and (
            x
            < ((prev_x - current_x) * (z - current_z) / ((prev_z - current_z) or 1e-12)) + current_x
        )
        if intersects:
            inside = not inside
        previous_index = current_index
    return inside


def _resolve_packet_time(packet: Packet, *, time_field: str) -> float:
    if str(time_field or "").strip() in {"frame_ts", "ts"}:
        return float(resolve_media_ts(packet))
    raw = packet.payload.get(time_field)
    try:
        value = float(raw)
    except Exception:
        value = float(packet.created_at)
    if not math.isfinite(value):
        return float(packet.created_at)
    return value


def _normalize_bbox01(bbox: tuple[float, float, float, float]) -> tuple[float, float, float, float]:
    x1, y1, x2, y2 = [float(value) for value in bbox]
    x1 = max(0.0, min(1.0, x1))
    y1 = max(0.0, min(1.0, y1))
    x2 = max(0.0, min(1.0, x2))
    y2 = max(0.0, min(1.0, y2))
    if x2 < x1:
        x1, x2 = x2, x1
    if y2 < y1:
        y1, y2 = y2, y1
    return (x1, y1, x2, y2)


def _resolve_tracking_key(packet: Packet) -> str:
    # Avoid collisions when operators are shared across multiple cameras/streams:
    # - `tracking_id` (e.g., ByteTrack) can repeat across sources.
    # - `correlation_id` (UUID per event/track) is the safest identifier for per-object state.
    event_id = str(packet.payload.get("event_id") or "").strip()
    if event_id:
        source_stream_id = str(
            packet.payload.get("source_stream_id") or packet.metadata.get("source_stream_id") or ""
        ).strip()
        prefix = source_stream_id or packet.stream_id
        return f"{prefix}|{event_id}"

    correlation_id = str(packet.payload.get("correlation_id") or "").strip()
    if correlation_id:
        return correlation_id

    tracking_id = str(packet.payload.get("tracking_id") or "").strip()
    if tracking_id:
        source_stream_id = str(
            packet.payload.get("source_stream_id") or packet.metadata.get("source_stream_id") or ""
        ).strip()
        prefix = source_stream_id or packet.stream_id
        return f"{prefix}|{tracking_id}"

    return packet.stream_id


def _annotate_artifact_contract(
    payload: dict[str, Any],
    *,
    packet: Packet,
    input_artifact_name: str | None = None,
    selected_input_artifact_name: str | None,
    latest_artifact_name: str | None = None,
) -> dict[str, Any]:
    return dict(payload)
