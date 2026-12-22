"""Wire models shared by both servers. Keep independent of the Vision runtime."""

from typing import Any, Literal

from pydantic import BaseModel, Field


class ProcessingServerVisionManifestImportRequest(BaseModel):
    manifest_text: str = ""
    artifact_path: str = ""
    replace_existing: bool = False
    imported_by: dict[str, Any] = Field(default_factory=dict)


class ProcessingServerVisionManifestImportResponse(BaseModel):
    model_id: str
    display_name: str = ""
    task: str = ""
    runtime: str = ""
    artifact_path: str = ""
    artifact_exists: bool = False
    manifest_path: str = ""
    custom: bool = True
    replaced: bool = False
    provenance: dict[str, Any] = Field(default_factory=dict)
    provenance_diff: dict[str, Any] = Field(default_factory=dict)


class ProcessingServerVisionCustomOnnxRequest(BaseModel):
    artifact_path: str = ""
    uploaded_filename: str = ""
    display_name: str = ""
    task: Literal["classification", "detection", "segmentation"] = "detection"
    adapter_family: str = ""
    tensor_name: str = ""
    width: int = 640
    height: int = 640
    layout: str = "nchw"
    color_order: str = "rgb"
    resize_mode: str = "stretch"
    rescale_factor: float = 1.0
    normalization_mean: list[float] = Field(default_factory=list)
    normalization_std: list[float] = Field(default_factory=list)
    output_name: str = ""
    label_output_name: str = ""
    mask_output_name: str = ""
    box_format: str = "xyxy01"
    mask_format: str = "full_frame_binary"
    class_labels: list[str] = Field(default_factory=list)
    source_url: str = ""
    replace_existing: bool = False
    imported_by: dict[str, Any] = Field(default_factory=dict)


class ProcessingServerVisionHuggingFaceProbeRequest(BaseModel):
    repo: str = ""
    revision: str = ""


class ProcessingServerVisionHuggingFaceProbeResponse(BaseModel):
    repo_id: str = ""
    source_url: str = ""
    requested_revision: str = ""
    resolved_revision: str = ""
    pipeline_tag: str = ""
    detected_task: str = ""
    declared_license: str = ""
    onnx_candidates: list[dict[str, Any]] = Field(default_factory=list)
    download_supported: bool = False
    download_reason: str = ""
    export_supported: bool = False
    export_reason: str = ""
    recipe_id: str = ""
    recipe_label: str = ""
    export_runtime: str = ""
    export_guide_url: str = ""
    labels: list[str] = Field(default_factory=list)
    preprocess_defaults: dict[str, Any] = Field(default_factory=dict)
    suggested_display_name: str = ""


class ProcessingServerVisionHuggingFaceInspectRequest(BaseModel):
    repo_id: str = ""
    revision: str = ""
    onnx_filename: str = ""
    task: Literal["classification", "detection", "segmentation"] = "detection"


class ProcessingServerVisionHuggingFaceExportRequest(BaseModel):
    repo_id: str = ""
    revision: str = ""
    task: Literal["classification", "detection", "segmentation"] = "detection"
    recipe_id: str = ""
    acknowledge_upstream_terms: bool = False


class ProcessingServerVisionHuggingFaceInspectResponse(BaseModel):
    artifact_path: str = ""
    uploaded_filename: str = ""
    file_size_bytes: int = 0
    suggested_display_name: str = ""
    input_tensors: list[dict[str, Any]] = Field(default_factory=list)
    output_tensors: list[dict[str, Any]] = Field(default_factory=list)
    task_suggestions: list[dict[str, Any]] = Field(default_factory=list)
    supported_task_adapters: list[dict[str, Any]] = Field(default_factory=list)
    repo_id: str = ""
    source_url: str = ""
    resolved_revision: str = ""
    declared_license: str = ""
    pipeline_tag: str = ""
    detected_task: str = ""
    labels: list[str] = Field(default_factory=list)
    preprocess_defaults: dict[str, Any] = Field(default_factory=dict)
    source_origin: str = ""
    artifact_source_kind: str = ""
    recipe_id: str = ""
    recipe_label: str = ""
    builder_runtime: str = ""
    build_log_path: str = ""


class ProcessingServerVisionHuggingFaceImportRequest(BaseModel):
    artifact_path: str = ""
    repo_id: str = ""
    resolved_revision: str = ""
    onnx_filename: str = ""
    uploaded_filename: str = ""
    display_name: str = ""
    task: Literal["classification", "detection", "segmentation"] = "detection"
    adapter_family: str = ""
    artifact_source_kind: str = "hub_onnx"
    tensor_name: str = ""
    width: int = 640
    height: int = 640
    layout: str = "nchw"
    color_order: str = "rgb"
    resize_mode: str = "stretch"
    rescale_factor: float = 1.0
    normalization_mean: list[float] = Field(default_factory=list)
    normalization_std: list[float] = Field(default_factory=list)
    output_name: str = ""
    label_output_name: str = ""
    mask_output_name: str = ""
    box_format: str = "xyxy01"
    mask_format: str = "full_frame_binary"
    class_labels: list[str] = Field(default_factory=list)
    recipe_id: str = ""
    replace_existing: bool = False
    imported_by: dict[str, Any] = Field(default_factory=dict)


class ProcessingServerVisionModelInstallRequest(BaseModel):
    force: bool = False
    mode: str = ""
    acknowledge_upstream_terms: bool = False
    requested_by: dict[str, Any] = Field(default_factory=dict)


class ProcessingServerVisionBuilderCleanupRequest(BaseModel):
    model_id: str
    acknowledge_cleanup: bool = False


class ProcessingServerVisionRuntimeProbeRequest(BaseModel):
    provider: Literal["CPUExecutionProvider", "CUDAExecutionProvider", "DmlExecutionProvider"] = (
        "CPUExecutionProvider"
    )


class ProcessingServerVisionModelInstallResponse(BaseModel):
    job_id: str
    model_id: str
    display_name: str = ""
    artifact_path: str = ""
    status: str = ""
    phase: str = ""
    progress_pct: float = 0.0
    progress_mode: str = "indeterminate"
    last_activity_at: float | None = None
    activity_kind: str | None = None
    output_bytes: int | None = None
    upstream_terms_acknowledged: bool = False
    bytes_completed: int = 0
    bytes_total: int = 0
    source_kind: str = ""
    source_label: str = ""
    requested_by: dict[str, Any] = Field(default_factory=dict)
    accepted_source_labels: list[str] = Field(default_factory=list)
    provenance_path: str = ""
    build_log_path: str = ""
    export_log_path: str = ""
    output_sha256: str = ""
    error: str | None = None
    started_at: float = 0.0
    updated_at: float = 0.0
    finished_at: float | None = None


class ProcessingServerVisionModelArtifactUploadResponse(BaseModel):
    model_id: str
    display_name: str = ""
    task: str = ""
    runtime: str = ""
    artifact_path: str = ""
    artifact_exists: bool = False
    expected_filename: str = ""
    uploaded_filename: str = ""
    sha256: str = ""
    size_bytes: int = 0
    replaced: bool = False
    custom: bool = False
