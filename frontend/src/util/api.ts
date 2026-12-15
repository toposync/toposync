export type EmitEventResponse = {
  payload: unknown;
  result: any;
  prevented_default: boolean;
  stopped: boolean;
};

import { requestJson as requestHostJson, resolveToposyncUrl } from "@toposync/plugin-api";
import type { CompositionElement } from "@toposync/plugin-api";
import type { Notification } from "@toposync/plugin-api";
import type { PipelineReferenceEvidence, PipelineReferenceFrame } from "@toposync/plugin-api";

export type Composition = {
  id: string;
  name: string;
  elements: CompositionElement[];
  meta?: Record<string, unknown>;
};

export type CompositionSummary = {
  id: string;
  name: string;
  default_name_key?: string | null;
};

export type CompositionsIndex = {
  first_space_pending?: boolean;
  can_manage?: boolean;
  active_composition_id: string;
  compositions: CompositionSummary[];
};

export type DeleteCompositionResponse = {
  active_composition_id: string;
  compositions: CompositionSummary[];
  active_composition: Composition;
};

export type AppSettings = {
  core: Record<string, unknown>;
  extensions: Record<string, Record<string, unknown>>;
};

export type RecommendedExtension = {
  extension_id: string;
  name: string;
  description: string;
  package: string;
  pip_spec: string;
  category: string;
};

export type ManagedExtensionSpec = {
  pip_spec: string;
  package: string;
  extension_id: string | null;
  source: "recommended" | "manual";
  source_kind: "pypi" | "github" | "git" | "local";
  editable: boolean;
};

export type PipOperationResult = {
  ok: boolean;
  command: string[];
  return_code: number;
  stdout: string;
  stderr: string;
};

export type ExtensionManagementItem = {
  extension_id: string;
  name: string;
  description: string;
  package: string;
  pip_spec: string;
  category: string;
  status: "active" | "disabled" | "not_installed" | "installing" | "pending_restart" | "error";
  status_detail: string;
  installed: boolean;
  loaded: boolean;
  enabled: boolean;
  recommended: boolean;
  managed: boolean;
  removable: boolean;
  installed_version: string | null;
  loaded_version: string | null;
  package_version: string | null;
  source: "recommended" | "manual" | "installed" | "bundle";
  source_kind: "pypi" | "github" | "git" | "local";
  editable: boolean;
  diagnostics: Array<{
    extension_id: string;
    level: string;
    code: string;
    message: string;
    entry_point_name: string;
    entry_point_value: string;
  }>;
  dependents: Array<{ id: string; name: string }>;
};

export type ExtensionManagementCatalog = {
  items: ExtensionManagementItem[];
  recommendations: RecommendedExtension[];
  disabled_extension_ids: string[];
  desired: ManagedExtensionSpec[];
  restart_required: boolean;
};

export type ExtensionOperationResponse = {
  ok: boolean;
  pip: PipOperationResult | null;
  catalog: ExtensionManagementCatalog;
  error: string | null;
};

export type AuthRole = "owner" | "admin" | "member" | "guest" | "service";

export type AuthUser = {
  id: string;
  username: string;
  display_name: string;
  role: AuthRole;
  is_disabled: boolean;
  sessions: number;
  grants: Array<{
    id: string;
    action: string;
    resource_type: string;
    include: string[];
    exclude: string[];
    created_at: number;
    updated_at: number;
  }>;
  created_at: number;
  updated_at: number;
};

export type AuthStatus = {
  suspended_activities?: boolean;
  editor_access?: { composition: boolean; settings_panels: string[] } | null;
  desktop_channel?: "preview" | null;
  mode: "enforced" | "bypass" | string;
  requires_setup: boolean;
  authenticated: boolean;
  user: AuthUser | null;
};

export type AccessUsersPayload = {
  users: AuthUser[];
  grants_catalog: Record<string, string[]>;
};

export type AccessOptionItem = {
  id: string;
  name: string;
};

export type AccessOptionsPayload = {
  extensions: AccessOptionItem[];
  compositions: Array<{
    id: string;
    name: string;
    areas: AccessOptionItem[];
  }>;
  event_patterns: string[];
};

export type Pipeline = {
  name: string;
  revision?: string;
  display_name?: string;
  enabled?: boolean;
  processing_server_id?: string;
  editor_mode?: "interactive" | "json" | "python";
  python_source?: string;
  graph: unknown;
};

export async function openPipelineInspection(name: string, options: AbortableRequestOptions = {}): Promise<import("@toposync/plugin-api").InspectionSnapshot> {
  return requestJson(resolveToposyncUrl(`/api/pipelines/${encodeURIComponent(name)}/inspection`), { method: "POST", signal: options.signal }, "Inspection unavailable");
}

export async function getPipelineInspection(session: string, options: AbortableRequestOptions & { after?: number } = {}): Promise<import("@toposync/plugin-api").InspectionSnapshot> {
  const cursor = options.after === undefined ? "" : `?after=${options.after}`;
  return requestJson(resolveToposyncUrl(`/api/pipeline-inspection/${encodeURIComponent(session)}${cursor}`), { signal: options.signal }, "Inspection unavailable");
}

export async function closePipelineInspection(session: string): Promise<void> {
  await fetch(resolveToposyncUrl(`/api/pipeline-inspection/${encodeURIComponent(session)}`), { method: "DELETE", credentials: "same-origin", signal: AbortSignal.timeout(2500) });
}

export type PipelineAlert = {
  severity: "info" | "warning" | "error";
  code: string;
  message: string;
  suggestion?: string;
  node_id?: string | null;
  operator_id?: string | null;
  edge?: unknown;
  details?: Record<string, unknown>;
};

export type PipelineCompileOutput = {
  pipeline: Record<string, unknown>;
  shared_signatures: Record<string, Array<Record<string, unknown>>>;
  alerts: PipelineAlert[];
};

export type PipelineCompilePythonOutput = PipelineCompileOutput & {
  graph: Record<string, unknown>;
};

export type PipelinePreviewFallbackSnapshotRequest = {
  pipeline_name: string;
  node_id: string;
  source_id: string;
};

export type PipelinePreviewFrameRequest = {
  pipeline: Pipeline;
  purpose?: "preview" | "reference";
  fallback_snapshot?: PipelinePreviewFallbackSnapshotRequest | null;
  timeout_seconds?: number;
  format?: "png" | "jpg" | "webp";
  jpeg_quality?: number;
};

export type PipelineStats = {
  pipeline_name: string;
  window_seconds: number;
  bucket_seconds: number;
  node_outputs: Record<string, number>;
  updated_at: number;
};

export type GraphRuntimeNodeInfo = {
  uid: string;
  node_id: string;
  operator_id: string;
  task_state?: string;
  runtime_state?: string;
  state_kind?: string;
  ordering?: string;
  resource_kind?: string;
  pressure_behavior?: string;
  progress?: Record<string, unknown>;
  metrics?: Record<string, unknown>;
  last_error?: string | null;
  last_error_at?: number | null;
  unavailable_reason?: string | null;
};

export type GraphRuntimeEdgeInfo = {
  uid: string;
  source?: { node?: string; port?: string };
  target?: { node?: string; port?: string };
  channel_name?: string;
  maxsize?: number;
  drop_policy?: string;
  depth?: number;
  utilization?: number;
  pressure_cause?: string;
  progress?: Record<string, unknown>;
  metrics?: Record<string, unknown>;
};

export type GraphRuntimeNodeOccurrence = {
  pipeline_name: string;
  node_id: string;
};

export type GraphRuntimeInfo = {
  graph_id: string;
  pipeline_name: string;
  schema_version: number;
  generated_at: number;
  running: boolean;
  nodes: Record<string, GraphRuntimeNodeInfo>;
  edges: Record<string, GraphRuntimeEdgeInfo>;
  resources: Record<string, Record<string, unknown>>;
  pressure: Record<string, unknown>;
  progress: Record<string, unknown>;
  pipelines?: string[];
  node_occurrences?: Record<string, GraphRuntimeNodeOccurrence[]>;
};

export type PipelineRuntimeGraphInfoResponse = {
  graphs: GraphRuntimeInfo[];
  status: Record<string, unknown> & { activation_errors?: Record<string, string> };
  execution_observations?: Record<string, {
    state: "not_running" | "waiting" | "observed" | "interrupted" | "unavailable";
    last_received_at: number | null;
    last_completed_at: number | null;
  } | null>;
};

export type PipelineStorageLayer = {
  layer_key: string;
  layer_label: string;
  node_id: string;
  artifact_name: string;
  used_bytes: number;
  limit_bytes?: number | null;
  file_count: number;
  avg_file_bytes: number;
  oldest_at: number;
  newest_at: number;
  over_limit: boolean;
};

export type PipelineStorageSummary = {
  pipeline_name: string;
  used_bytes: number;
  limit_bytes?: number | null;
  file_count: number;
  avg_file_bytes: number;
  oldest_at: number;
  newest_at: number;
  last_cleanup: number;
  over_limit: boolean;
  free_bytes: number;
  min_free_bytes: number;
  layers: PipelineStorageLayer[];
};

export type PipelineTelemetryNumericPoint = {
  bucket_start_s: number;
  count: number;
  min: number;
  max: number;
  avg: number;
};

export type PipelineTelemetryNumeric = {
  pipeline_name: string;
  node_id: string;
  metric_id: string;
  window_seconds: number;
  bucket_seconds: number;
  histogram_min: number;
  histogram_max: number;
  histogram_bins: number[];
  points: PipelineTelemetryNumericPoint[];
  total_count: number;
  total_min: number;
  total_max: number;
  total_avg: number;
  updated_at: number;
};

export type PipelineTelemetryAggregateNumeric = {
  metric_id: string;
  aggregation: string;
  pipeline_count: number;
  series_count: number;
  window_seconds: number;
  bucket_seconds: number;
  histogram_min: number;
  histogram_max: number;
  histogram_bins: number[];
  points: PipelineTelemetryNumericPoint[];
  total_count: number;
  total_min: number;
  total_max: number;
  total_avg: number;
  updated_at: number;
};

export type PipelinesTelemetryNumericOverview = {
  aggregation: string;
  series: PipelineTelemetryAggregateNumeric[];
};

export type PipelineTelemetryImageMarker = {
  pipeline_name?: string | null;
  ts: number;
  node_id: string;
  metric_id: string;
  rel_path: string;
  image_key?: string | null;
  confidence?: number | null;
  layer_label?: string | null;
  size_bytes?: number | null;
  event_id?: string | null;
  event_code?: string | null;
  tracking_id?: string | null;
};

export type PipelineTelemetryImageMarkers = {
  pipeline_name: string;
  markers: PipelineTelemetryImageMarker[];
};

export type PipelinesTelemetryImageMarkers = {
  aggregation: string;
  pipeline_count: number;
  markers: PipelineTelemetryImageMarker[];
};

export type PipelineTemplateApplyCamerasRequest = {
  template_pipeline_name: string;
  camera_ids: string[];
  enabled?: boolean;
  processing_server_id?: string;
  conflict?: "skip" | "replace" | "error";
  dry_run?: boolean;
};

export type PipelineTemplateApplyCamerasResponse = {
  dry_run: boolean;
  created: string[];
  updated: string[];
  skipped: Array<Record<string, unknown>>;
};

export type ProcessingServer = {
  id: string;
  name: string;
  kind: "inprocess" | "http";
  url: string;
  username?: string;
  password?: string;
};

export type ProcessingServerStatus = {
  ok: boolean;
  status?: Record<string, unknown>;
  error?: string | null;
};

export type ProcessingServerVisionManifestImportRequest = {
  manifest_text: string;
  artifact_path?: string;
  replace_existing?: boolean;
  imported_by?: Record<string, unknown>;
};

export type ProcessingServerVisionManifestImportResponse = {
  model_id: string;
  display_name: string;
  task: string;
  runtime: string;
  artifact_path: string;
  artifact_exists: boolean;
  manifest_path: string;
  custom: boolean;
  replaced: boolean;
  provenance?: Record<string, unknown>;
  provenance_diff?: Record<string, unknown>;
};

export type ProcessingServerVisionModelInstallRequest = {
  force?: boolean;
  mode?: string;
  acknowledge_upstream_terms?: boolean;
  requested_by?: Record<string, unknown>;
};

export type ProcessingServerVisionModelInstallResponse = {
  job_id: string;
  model_id: string;
  display_name: string;
  artifact_path: string;
  status: string;
  phase: string;
  progress_pct: number;
  bytes_completed: number;
  bytes_total: number;
  source_kind: string;
  source_label: string;
  requested_by?: Record<string, unknown>;
  accepted_source_labels?: string[];
  provenance_path?: string;
  build_log_path?: string;
  export_log_path?: string;
  output_sha256?: string;
  error?: string | null;
  started_at: number;
  updated_at: number;
  finished_at?: number | null;
};

export type ProcessingServerVisionModelArtifactUploadResponse = {
  model_id: string;
  display_name: string;
  task: string;
  runtime: string;
  artifact_path: string;
  artifact_exists: boolean;
  expected_filename: string;
  uploaded_filename: string;
  sha256: string;
  size_bytes: number;
  replaced: boolean;
  custom: boolean;
};

export type ProcessingServerVisionCustomOnnxTensor = {
  name: string;
  dtype: string;
  shape: Array<number | string | null>;
  rank: number;
};

export type ProcessingServerVisionCustomOnnxSuggestionDefaults = {
  tensor_name: string;
  output_name: string;
  label_output_name?: string;
  mask_output_name?: string;
  width: number;
  height: number;
  layout: string;
  channels: number;
  color_order: string;
  resize_mode: string;
  rescale_factor: number;
  normalization_mean: number[];
  normalization_std: number[];
  box_format: string;
  mask_format?: string;
  labels_count_hint: number;
};

export type ProcessingServerVisionCustomOnnxTaskSuggestion = {
  task: "classification" | "detection" | "segmentation";
  adapter_family: string;
  label: string;
  reason: string;
  confidence: string;
  defaults: ProcessingServerVisionCustomOnnxSuggestionDefaults;
};

export type ProcessingServerVisionCustomOnnxInspectResponse = {
  artifact_path: string;
  uploaded_filename: string;
  file_size_bytes: number;
  suggested_display_name: string;
  input_tensors: ProcessingServerVisionCustomOnnxTensor[];
  output_tensors: ProcessingServerVisionCustomOnnxTensor[];
  task_suggestions: ProcessingServerVisionCustomOnnxTaskSuggestion[];
  supported_task_adapters: Array<{
    task: "classification" | "detection" | "segmentation";
    adapter_family: string;
    label: string;
  }>;
};

export type ProcessingServerVisionCustomOnnxRequest = {
  artifact_path: string;
  uploaded_filename?: string;
  display_name: string;
  task: "classification" | "detection" | "segmentation";
  adapter_family: string;
  tensor_name?: string;
  width?: number;
  height?: number;
  layout?: string;
  color_order?: string;
  resize_mode?: string;
  rescale_factor?: number;
  normalization_mean?: number[];
  normalization_std?: number[];
  output_name?: string;
  label_output_name?: string;
  mask_output_name?: string;
  box_format?: string;
  mask_format?: string;
  class_labels?: string[];
  source_url?: string;
  replace_existing?: boolean;
};

export type ProcessingServerVisionCustomOnnxPreviewResponse = {
  task: "classification" | "detection" | "segmentation";
  summary: Record<string, unknown>;
};

export type ProcessingServerVisionHuggingFaceProbeRequest = {
  repo: string;
  revision?: string;
};

export type ProcessingServerVisionHuggingFaceProbeResponse = {
  repo_id: string;
  source_url: string;
  requested_revision: string;
  resolved_revision: string;
  pipeline_tag: string;
  detected_task: string;
  declared_license: string;
  onnx_candidates: Array<{
    path: string;
    label: string;
    size_bytes: number;
  }>;
  download_supported: boolean;
  download_reason: string;
  export_supported: boolean;
  export_reason: string;
  recipe_id: string;
  recipe_label: string;
  export_runtime: string;
  export_guide_url: string;
  labels: string[];
  preprocess_defaults: Record<string, unknown>;
  suggested_display_name: string;
};

export type ProcessingServerVisionHuggingFaceInspectRequest = {
  repo_id: string;
  revision?: string;
  onnx_filename: string;
  task: "classification" | "detection" | "segmentation";
};

export type ProcessingServerVisionHuggingFaceExportRequest = {
  repo_id: string;
  revision?: string;
  task: "classification" | "detection" | "segmentation";
  recipe_id?: string;
  acknowledge_upstream_terms: boolean;
};

export type ProcessingServerVisionHuggingFaceInspectResponse = ProcessingServerVisionCustomOnnxInspectResponse & {
  repo_id: string;
  source_url: string;
  resolved_revision: string;
  declared_license: string;
  pipeline_tag: string;
  detected_task: string;
  labels: string[];
  preprocess_defaults: Record<string, unknown>;
  source_origin: string;
  artifact_source_kind: string;
  recipe_id: string;
  recipe_label: string;
  builder_runtime: string;
  build_log_path: string;
};

export type ProcessingServerVisionHuggingFaceImportRequest = {
  artifact_path: string;
  repo_id: string;
  resolved_revision: string;
  onnx_filename: string;
  uploaded_filename?: string;
  display_name: string;
  task: "classification" | "detection" | "segmentation";
  adapter_family: string;
  artifact_source_kind?: string;
  tensor_name?: string;
  width?: number;
  height?: number;
  layout?: string;
  color_order?: string;
  resize_mode?: string;
  rescale_factor?: number;
  normalization_mean?: number[];
  normalization_std?: number[];
  output_name?: string;
  label_output_name?: string;
  mask_output_name?: string;
  box_format?: string;
  mask_format?: string;
  class_labels?: string[];
  recipe_id?: string;
  replace_existing?: boolean;
};

export type CameraSummary = {
  id: string;
  name: string;
  enabled?: boolean;
  control?: { type?: string };
  sources?: CameraSourceSummary[];
};

export type CameraSourceSummary = {
  id: string;
  name?: string;
  enabled?: boolean;
  is_default?: boolean;
  kind?: string;
  role?: string;
  view_id?: string;
  origin?: {
    type?: string;
    rtsp_url?: string;
    profile_token?: string | null;
    profile_name?: string | null;
  };
  video?: {
    width?: number | null;
    height?: number | null;
    fps?: number | null;
    codec?: string | null;
  };
  ingest?: {
    mode?: "centralized" | "runtime_local" | "direct";
    host_server_id?: string;
  };
};

export type CamerasIndexResponse = {
  cameras: CameraSummary[];
};

export type CameraOnvifEventItem = {
  name: string;
  type?: string;
};

export type CameraOnvifEventDescriptor = {
  topic: string;
  qualified_topic?: string;
  source?: Record<string, string>;
  key?: Record<string, string>;
  known?: boolean;
  available?: boolean;
  item_name?: string;
  item_type?: string;
  is_property?: boolean;
  is_boolean?: boolean;
  label?: string;
  source_items?: CameraOnvifEventItem[];
  key_items?: CameraOnvifEventItem[];
  data_items?: CameraOnvifEventItem[];
};

export type CameraOnvifEventsResponse = {
  camera_id: string;
  camera_name?: string;
  available?: boolean;
  error?: string;
  event_xaddr?: string;
  observed_states?: CameraOnvifEventDescriptor[];
  boolean_states: CameraOnvifEventDescriptor[];
  events: CameraOnvifEventDescriptor[];
};

export type CameraContextArea = {
  id: string;
  name: string;
  vertices_count: number;
  vertices: Array<{
    x: number;
    z: number;
  }>;
};

export type CameraContextCameraElement = {
  id: string;
  name: string;
  control_points_pairs: number;
  has_mapping: boolean;
};

export type CameraContextComposition = {
  id: string;
  name: string;
  camera_elements: CameraContextCameraElement[];
  areas: CameraContextArea[];
};

export type CameraContextsResponse = {
  camera_id: string;
  compositions: CameraContextComposition[];
};

export type PipelineOperatorPort = {
  name: string;
  required: boolean;
  description: string;
  preserves_input_contract: boolean;
  payload_keys_allowlist_field?: string;
  artifact_names_allowlist_field?: string;
};

export type PipelineOperatorExpressionHint = {
  kind: "payload_path" | "metadata_path" | "artifact_name";
  path?: string | null;
  value?: string | null;
  type?: string;
  description?: string;
  examples?: string[];
  enum_values?: string[];
};

export type PipelineOperatorUiMetadata = {
  pipeline_group?: string;
  pipeline_level?: "basic" | "advanced" | string;
  pipeline_order?: number;
  aliases?: string[];
};

export type PipelineOperatorTelemetryMetric = {
  id: string;
  label: string;
  labels?: Record<string, string>;
  unit: string;
  minimum: number;
  maximum: number;
};

export type PipelineOperatorDefinition = {
  id: string;
  description: string;
  inputs: PipelineOperatorPort[];
  outputs: PipelineOperatorPort[];
  capabilities: string[];
  defaults: Record<string, unknown>;
  config_schema: Record<string, unknown>;
  share_strategy: "by_signature" | "never";
  requires_payload_keys?: string[];
  requires_artifacts?: string[];
  requires_source_fields?: string[];
  requires_media_fields?: string[];
  produces_payload_keys?: string[];
  produces_artifacts?: string[];
  produces_source_fields?: string[];
  produces_media_fields?: string[];
  input_modalities?: string[];
  output_modalities?: string[];
  state_kind?: string;
  ordering?: string;
  resource_kind?: string;
  pressure_behavior?: string;
  default_input_policy?: Record<string, unknown>;
  default_output_policy?: Record<string, unknown>;
  expression_hints?: PipelineOperatorExpressionHint[];
  telemetry_metrics?: PipelineOperatorTelemetryMetric[];
  ui?: PipelineOperatorUiMetadata | null;
};

export type FilterExpressionValidationMarker = {
  start_line_number: number;
  start_column: number;
  end_line_number: number;
  end_column: number;
};

export type FilterExpressionValidateResponse = {
  ok: boolean;
  normalized_expression: string;
  error?: string | null;
  marker?: FilterExpressionValidationMarker | null;
};

export type HomeAssistantServerInfo = {
  id: string;
  name: string;
  host: string;
};

export type HomeAssistantServiceInfo = {
  domain: string;
  service: string;
  name?: string;
  description?: string;
};

export type HomeAssistantRegistryEntityInfo = {
  entity_id: string;
  name?: string;
  icon?: string;
  domain?: string;
  device_id?: string;
};

export type HomeAssistantRegistryDeviceInfo = {
  id: string;
  name?: string;
};

export type HomeAssistantRegistryResponse = {
  entities: HomeAssistantRegistryEntityInfo[];
  devices: HomeAssistantRegistryDeviceInfo[];
  device_entities: Record<string, string[]>;
};

export type NotificationSearchStatus = {
  mode: "literal" | "semantic_text" | "semantic_visual"; status: "ready" | "partial" | "degraded"; scope_limit?: number; pending?: number;
  unavailable_images?: number;
  without_images?: number;
  reason?: string;
  time_range?: { timezone: string; created_after: number; created_before: number; basis: "notification_created_at"; expression: string };
};

export type NotificationsPage = {
  search?: NotificationSearchStatus;
  notifications: Notification[];
  next_cursor: number | null;
};

export type NotificationPriority = "low" | "medium" | "high";

export type NotificationsListParams = {
  createdAfter?: number;
  createdBefore?: number;
  historyEndpoint?: string;
  dataFilter?: Record<string, string>;
  semantic?: boolean | "visual";
  before?: number | null;
  limit?: number;
  priorities?: NotificationPriority[];
  types?: string[];
  query?: string;
  signal?: AbortSignal;
};

export type AbortableRequestOptions = {
  signal?: AbortSignal;
};

export type NotificationsCount = {
  total: number;
  by_priority: { low: number; medium: number; high: number };
  unread_total: number;
  unread_by_priority: { low: number; medium: number; high: number };
};

export type StreamingTransmissionOutput = {
  id: string;
  protocol: "hls" | "rtsp" | "webrtc";
  enabled?: boolean;
  quality_profile_id?: StreamingQualityProfileId | null;
  resolution?: StreamingResolution | null;
  fps_limit?: number | null;
  bitrate_kbps?: number | null;
  latency_profile?: StreamingLatencyProfile | null;
  encoder_mode?: "inherit" | "auto" | "cpu";
  authentication?: {
    enabled?: boolean;
    username?: string | null;
    password?: string | null;
  };
};

export type StreamingQualityProfileId =
  | "quad_grid"
  | "stable_apple_tv"
  | "fullscreen_quality"
  | "diagnostic_low";

export type StreamingLatencyProfile = "normal" | "low" | "ultra_low";

export type StreamingResolution = {
  width?: number;
  height?: number;
};

export type StreamingQualityProfile = {
  id: StreamingQualityProfileId;
  label: string;
  resolution: StreamingResolution;
  fps_limit: number;
  bitrate_kbps: number;
  latency_profile: StreamingLatencyProfile;
  usage?: string;
  default?: boolean;
};

export type StreamingQualityProfilesResponse = {
  default_profile_id: StreamingQualityProfileId;
  profiles: StreamingQualityProfile[];
};

export type StreamingTransmission = {
  id: string;
  name: string;
  path: string;
  enabled?: boolean;
  host_server_id?: string;
  camera_controls?: { enabled?: boolean; camera_id?: string | null; camera_source_id?: string | null } | null;
  outputs?: StreamingTransmissionOutput[];
  generated_by?: string;
  publication_id?: string;
  owner_kind?: StreamingPublicationOwnerKind;
  camera_id?: string | null;
  camera_source_id?: string | null;
  role?: StreamingPublicationRole;
  camera_live_view_id?: string;
  camera_live_variant_role?: string;
};

export type StreamingCameraLiveContext = "thumbnail" | "pip" | "large" | "fullscreen" | "ptz" | "spatial_map";
export type StreamingPublicationOwnerKind = "camera_source" | "pipeline_output";
export type StreamingLiveViewOwnerKind = "camera_source" | "pipeline_output" | "manual";
export type StreamingPublicationRole = "main" | "sub" | "zoom" | "custom";
export type StreamingCameraLiveVariantRole = StreamingCameraLiveContext | StreamingPublicationRole;
export type StreamingCameraLiveTransportPreference = "auto" | "hls" | "webrtc";

export type StreamingStreamPublication = {
  id: string;
  owner_kind: StreamingPublicationOwnerKind;
  camera_id?: string | null;
  camera_source_id?: string | null;
  pipeline_name?: string | null;
  publish_node_id?: string | null;
  enabled?: boolean;
  role: StreamingPublicationRole;
  label: string;
  live_view_id?: string | null;
  live_view_label?: string | null;
  variant_id?: string | null;
  variant_label?: string | null;
  host_server_id?: string;
  quality_policy?: Record<string, unknown>;
  transport_policy?: Record<string, unknown>;
};

export type StreamingCameraLiveViewDefaults = {
  thumbnail_variant_id: string;
  pip_variant_id: string;
  large_variant_id: string;
  fullscreen_variant_id: string;
  ptz_variant_id?: string | null;
};

export type StreamingCameraLiveVariant = {
  id: string;
  label: string;
  role: StreamingCameraLiveVariantRole;
  camera_source_id?: string | null;
  transmission_id: string;
  output_id?: string | null;
  quality_profile_id?: StreamingQualityProfileId | null;
  preferred_transport?: StreamingCameraLiveTransportPreference;
  enabled?: boolean;
};

export type StreamingCameraLiveView = {
  id: string;
  owner_kind?: StreamingLiveViewOwnerKind;
  camera_id?: string | null;
  name: string;
  enabled?: boolean;
  host_server_id?: string;
  defaults: StreamingCameraLiveViewDefaults;
  variants: StreamingCameraLiveVariant[];
};

export type StreamingTransmissionCameraPreset = {
  token: string;
  name?: string;
  pan?: number | null;
  tilt?: number | null;
  zoom?: number | null;
};

export type StreamingTransmissionCameraPresetsResponse = {
  transmission_id: string;
  camera_id: string;
  presets: StreamingTransmissionCameraPreset[];
};

export type StreamingTransmissionCameraStatus = {
  pan?: number | null;
  tilt?: number | null;
  zoom?: number | null;
  move_status?: string;
  error?: string;
  utc_time?: string;
};

export type StreamingTransmissionCameraStatusResponse = {
  transmission_id: string;
  camera_id: string;
  status: StreamingTransmissionCameraStatus;
};

export type StreamingTransmissionUrlOutput = {
  content_rect?: { x: number; y: number; width: number; height: number } | null;
  output_id: string;
  protocol: "hls" | "rtsp" | "webrtc" | "mse" | "jsmpeg";
  resolved_engine_path: string;
  url: string;
  requires_auth?: boolean;
  auth_username?: string | null;
  media_auth_type?: "none" | "signed_url" | "basic";
  url_expires_at_unix?: number | null;
  renew_after_unix?: number | null;
  quality_profile_id?: StreamingQualityProfileId | null;
  resolution?: StreamingResolution | null;
  fps_limit?: number | null;
  bitrate_kbps?: number | null;
  latency_profile?: StreamingLatencyProfile | null;
};

export type StreamingNetworkContractPorts = {
  direct_api?: number | null;
  rtsp?: number | null;
  hls?: number | null;
  webrtc?: number | null;
  webrtc_udp?: number | null;
  api?: number | null;
};

export type StreamingNetworkContract = {
  environment: string;
  mode?: "direct" | "proxy";
  public_hls_mode?: "direct" | "proxy";
  public_base_path?: string;
  media_url_origin?: string | null;
  expected_ports?: StreamingNetworkContractPorts;
  actual_ports?: StreamingNetworkContractPorts;
  status?: "ok" | "not_applicable" | "port_mismatch" | "proxy_required" | "proxy_unavailable" | string;
  webrtc_additional_hosts?: string[];
  warnings?: string[];
  blocking_errors?: string[];
};

export type StreamingTransmissionUrlsResponse = {
  transmission_id: string;
  engine_running: boolean;
  outputs: StreamingTransmissionUrlOutput[];
  network_contract?: StreamingNetworkContract | null;
  warnings?: string[];
  hls_warnings?: string[];
  webrtc_warnings?: string[];
  blocking_errors?: string[];
  public_base_path?: string;
  media_url_origin?: string | null;
};

export type StreamingPlaybackTransport = "mse" | "webrtc" | "hls" | "jsmpeg";

export type StreamingPlaybackPlanTransport = {
  transport: StreamingPlaybackTransport;
  rank: number;
  available: boolean;
  output_id?: string | null;
  protocol?: "hls" | "rtsp" | "webrtc" | "mse" | "jsmpeg" | null;
  url?: string | null;
  media_auth_type?: "none" | "signed_url" | "basic";
  requires_auth?: boolean;
  quality_profile_id?: StreamingQualityProfileId | null;
  resolution?: StreamingResolution | null;
  fps_limit?: number | null;
  bitrate_kbps?: number | null;
  latency_profile?: StreamingLatencyProfile | null;
  blocking_errors?: string[];
  warnings?: string[];
  health?: Record<string, unknown>;
};

export type StreamingPlaybackPlanResponse = {
  transmission_id: string;
  client: "app" | "web" | "ha_ingress" | "ha_entity";
  lease_seconds: number;
  heartbeat_interval_seconds: number;
  transports: StreamingPlaybackPlanTransport[];
  selected_transport?: StreamingPlaybackTransport | null;
  warnings?: string[];
  hls_warnings?: string[];
  webrtc_warnings?: string[];
  blocking_errors?: string[];
};

export type StreamingCameraLiveViewPlaybackResponse = {
  optical_source_resolution?: {width:number;height:number} | null;
  live_view: StreamingCameraLiveView;
  context: StreamingCameraLiveContext;
  variant: StreamingCameraLiveVariant;
  camera_id: string;
  camera_name: string;
  camera_source_id: string;
  camera_source_name: string;
  source_role?: string | null;
  transmission: StreamingTransmission;
  urls: StreamingTransmissionUrlsResponse;
  playback_plan?: StreamingPlaybackPlanResponse | null;
  selected_output?: StreamingTransmissionUrlOutput | null;
  runtime_health?: StreamingRuntimeTransmissionHealth | Record<string, unknown> | null;
  source_health?: Record<string, unknown> | null;
  warnings?: string[];
  blocking_errors?: string[];
};

export type StreamingTransmissionDemandPrimeResponse = {
  transmission_id: string;
  primed: boolean;
  primed_outputs: number;
};

export type StreamingTransmissionDemandHeartbeatRequest = {
  playbackSessionId: string;
  outputId?: string | null;
  qualityProfileId?: StreamingQualityProfileId | null;
  transport: "hls" | "webrtc" | "rtsp" | "mse" | "jsmpeg";
  source?: "player" | "home_assistant_entity";
  ttlSeconds?: number | null;
};

export type StreamingTransmissionDemandHeartbeatResponse = {
  transmission_id: string;
  playback_session_id: string;
  renewed: boolean;
  renewed_outputs: number;
  lease_seconds: number;
};

export type StreamingRuntimeStatus = "live" | "degraded" | "stale" | "offline";
export type StreamingSummaryStatus = "working" | "warming" | "action_required";
export type StreamingStreamBehavior = "continuous" | "event_gated";
export type StreamingEncoderMode = "auto" | "cpu";
export type StreamingEncoderTrustState = "candidate" | "trusted" | "quarantined";
export type StreamingObservabilityClassification =
  | "healthy"
  | "demand_idle"
  | "source_stale"
  | "source_pipeline_stale"
  | "publisher_down"
  | "hls_playlist_stale"
  | "hls_tail_unavailable"
  | "webrtc_transport_error"
  | "network_contract_error"
  | "auth_url_error"
  | "app_player_lifecycle"
  | "event_gated_idle"
  | "unknown";
export type StreamingFallbackReason =
  | "no_active_writer"
  | "selected_writer_missing_frame"
  | "no_frame";

export type StreamingRuntimeSourceHealth = {
  source_id: string;
  camera_id?: string | null;
  camera_source_id?: string | null;
  camera_source_name?: string | null;
  camera_name?: string | null;
  pipeline_name?: string | null;
  node_id?: string | null;
  backend?: string | null;
  configured_backend?: string;
  source_frame_age_seconds?: number | null;
  capture_fps?: number | null;
  target_fps?: number | null;
  opened?: boolean;
  restarts_total?: number;
  decode_failures?: number;
  frames_captured?: number;
  last_frame_at_unix?: number | null;
  last_seen_at_unix?: number | null;
  last_error?: string | null;
  rtsp_transport?: string;
  used_ingest?: boolean;
  ingest_mode?: "centralized" | "runtime_local" | "direct";
  centralizer_server_id?: string | null;
  ingest_path?: string | null;
  ingest_warnings?: string[];
  ingest_blocking_errors?: string[];
  status?: "healthy" | "starting" | "stale" | "unreachable" | "unauthorized" | "error" | "idle" | "unknown";
  recommended_action?: string;
};

export type StreamingOutputRuntimeStatus = {
  output_key: string;
  output_id: string;
  transmission_id: string;
  protocol: "hls" | "rtsp" | "webrtc";
  resolved_engine_path: string;
  viewer_count: number;
  demand_signal: boolean;
  publisher_running: boolean;
  publisher_pid?: number | null;
  publisher_frames_sent: number;
  publisher_last_error?: string | null;
  publisher_active_codec?: string | null;
  publisher_hardware_accelerated?: boolean;
  publisher_restart_count?: number;
  publisher_last_frame_at_unix?: number | null;
  publisher_encoder_mode?: StreamingEncoderMode;
  publisher_encoder_state?: StreamingEncoderTrustState;
  publisher_encoder_reason?: string | null;
  publisher_encoder_quarantined_until_unix?: number | null;
  publisher_encoder_fallback_active?: boolean;
  quality_profile_id?: StreamingQualityProfileId | null;
  resolution?: StreamingResolution | null;
  fps_limit?: number | null;
  bitrate_kbps?: number | null;
  latency_profile?: StreamingLatencyProfile | null;
  status?: StreamingRuntimeStatus;
  active_writer_id?: string | null;
  selected_writer_id?: string | null;
  selected_frame_age_seconds?: number | null;
  last_incoming_frame_age_seconds?: number | null;
  last_live_frame_at_unix?: number | null;
  fallback_active?: boolean;
  fallback_reason?: StreamingFallbackReason | null;
  stale?: boolean;
  placeholder_active?: boolean;
  stream_behavior?: StreamingStreamBehavior;
  event_gated?: boolean;
  event_gated_idle?: boolean;
  event_gate_reasons?: string[];
  demand_driven?: boolean;
  demand_idle?: boolean;
  classification?: StreamingObservabilityClassification;
  evidence?: string[];
  summary_status?: StreamingSummaryStatus;
  summary_message?: string;
  summary_action?: string | null;
  technical_status?: string;
  active_playback_session_count?: number;
  last_playback_event_at_unix?: number | null;
  publisher_frames_sent_rate?: number | null;
  source_health?: StreamingRuntimeSourceHealth | null;
};

export type StreamingOutputsRuntimeResponse = {
  updated_at_unix: number;
  outputs: StreamingOutputRuntimeStatus[];
};

export type StreamingRuntimeOutputHealth = {
  output_key: string;
  output_id: string;
  transmission_id: string;
  protocol: "hls" | "rtsp" | "webrtc";
  resolved_engine_path: string;
  viewer_count: number;
  demand_signal: boolean;
  publisher_running: boolean;
  publisher_pid?: number | null;
  publisher_frames_sent: number;
  publisher_last_error?: string | null;
  publisher_active_codec?: string | null;
  publisher_hardware_accelerated?: boolean;
  publisher_restart_count?: number;
  publisher_last_frame_at_unix?: number | null;
  publisher_encoder_mode?: StreamingEncoderMode;
  publisher_encoder_state?: StreamingEncoderTrustState;
  publisher_encoder_reason?: string | null;
  publisher_encoder_quarantined_until_unix?: number | null;
  publisher_encoder_fallback_active?: boolean;
  quality_profile_id?: StreamingQualityProfileId | null;
  resolution?: StreamingResolution | null;
  fps_limit?: number | null;
  bitrate_kbps?: number | null;
  latency_profile?: StreamingLatencyProfile | null;
  status: StreamingRuntimeStatus;
  stream_behavior?: StreamingStreamBehavior;
  event_gated?: boolean;
  event_gated_idle?: boolean;
  event_gate_reasons?: string[];
  demand_driven?: boolean;
  demand_idle?: boolean;
  classification?: StreamingObservabilityClassification;
  evidence?: string[];
  summary_status?: StreamingSummaryStatus;
  summary_message?: string;
  summary_action?: string | null;
  technical_status?: string;
  active_playback_session_count?: number;
  last_playback_event_at_unix?: number | null;
  publisher_frames_sent_rate?: number | null;
  source_health?: StreamingRuntimeSourceHealth | null;
};

export type StreamingRuntimeTransmissionHealth = {
  transmission_id: string;
  enabled?: boolean;
  status: StreamingRuntimeStatus;
  active_writer_id?: string | null;
  selected_writer_id?: string | null;
  selected_frame_age_seconds?: number | null;
  last_incoming_frame_age_seconds?: number | null;
  last_live_frame_at_unix?: number | null;
  fallback_active?: boolean;
  fallback_reason?: StreamingFallbackReason | null;
  stale?: boolean;
  placeholder_active?: boolean;
  stream_behavior?: StreamingStreamBehavior;
  event_gated?: boolean;
  event_gated_idle?: boolean;
  event_gate_reasons?: string[];
  demand_driven?: boolean;
  demand_idle?: boolean;
  classification?: StreamingObservabilityClassification;
  evidence?: string[];
  summary_status?: StreamingSummaryStatus;
  summary_message?: string;
  summary_action?: string | null;
  technical_status?: string;
  active_playback_session_count?: number;
  last_playback_event_at_unix?: number | null;
  source_health?: StreamingRuntimeSourceHealth | null;
  outputs: StreamingRuntimeOutputHealth[];
};

export type StreamingRuntimeHealthResponse = {
  updated_at_unix: number;
  stale_after_seconds: number;
  placeholder_after_seconds: number;
  public_base_path?: string;
  media_url_origin?: string | null;
  hls_proxy_reachable?: boolean | null;
  hls_playlist_rewrite_ok?: boolean | null;
  transmissions: StreamingRuntimeTransmissionHealth[];
};

export type StreamingRuntimePipelineNode = {
  node_id: string;
  operator_id: string;
  upstream_to_publish?: boolean;
  stream_publish?: boolean;
};

export type StreamingRuntimePipelineEdge = {
  source_node_id: string;
  source_port?: string;
  target_node_id: string;
  target_port?: string;
};

export type StreamingRuntimePipelineLink = {
  transmission_id: string;
  pipeline_name: string;
  enabled?: boolean;
  processing_server_id?: string;
  publish_node_id: string;
  source_node_id?: string | null;
  source_id?: string | null;
  camera_id?: string | null;
  camera_source_id?: string | null;
  writer_id: string;
  stream_behavior?: StreamingStreamBehavior;
  event_gated?: boolean;
  event_gate_reasons?: string[];
  demand_driven?: boolean;
  warnings?: string[];
  nodes?: StreamingRuntimePipelineNode[];
  edges?: StreamingRuntimePipelineEdge[];
};

export type StreamingRuntimePipelinesResponse = {
  updated_at_unix: number;
  pipelines: StreamingRuntimePipelineLink[];
};

export type StreamingPlaybackEventsRequest = {
  playback_session_id: string;
  transmission_id: string;
  output_id?: string | null;
  client_kind: "app" | "web";
  platform: string;
  app_state?: string | null;
  pip_active?: boolean | null;
  events: Array<{
    type: string;
    severity?: "debug" | "info" | "warn" | "error";
    at_unix: number;
    message?: string;
    data?: Record<string, unknown>;
  }>;
};

async function _parseHttpError(res: Response, fallback: string): Promise<string> {
  try {
    const json = (await res.json()) as any;
    const detail = json?.detail;
    if (typeof detail === "string" && detail.trim()) return detail.trim();
  } catch {
    // ignore
  }
  try {
    const text = String(await res.text()).trim();
    if (text) return text;
  } catch {
    // ignore
  }
  return fallback;
}

export async function requestJson<T>(input: string, init: RequestInit | undefined, fallback: string): Promise<T> {
  const res = await fetch(input, init);
  if (!res.ok) throw Object.assign(new Error(await _parseHttpError(res, fallback)), { status: res.status });
  return res.json();
}

async function requestVoid(input: string, init: RequestInit | undefined, fallback: string): Promise<void> {
  const res = await fetch(input, init);
  if (!res.ok) throw new Error(await _parseHttpError(res, fallback));
}

function jsonRequest(method: string, body: unknown, init: RequestInit = {}): RequestInit {
  return {
    ...init,
    method,
    headers: { "content-type": "application/json", ...(init.headers ?? {}) },
    body: JSON.stringify(body),
  };
}

export function isAbortError(err: unknown): boolean {
  if (typeof DOMException !== "undefined" && err instanceof DOMException && err.name === "AbortError") return true;
  if (err && typeof err === "object" && "name" in err) {
    return String((err as { name?: unknown }).name) === "AbortError";
  }
  return false;
}

export async function getAuthStatus(): Promise<AuthStatus> {
  return requestJson<AuthStatus>("/api/auth/status", undefined, "Failed to load auth status");
}

export async function setupOwner(params: {
  username: string;
  password: string;
  display_name?: string;
  device_label?: string;
}): Promise<AuthUser> {
  const body = await requestJson<{ user: AuthUser }>(
    "/api/auth/setup",
    jsonRequest("POST", {
      username: params.username,
      password: params.password,
      display_name: params.display_name ?? "",
      device_label: params.device_label ?? "browser",
    }),
    "Failed to setup owner",
  );
  return body.user;
}

export async function login(params: {
  username: string;
  password: string;
  device_label?: string;
}): Promise<AuthUser> {
  const body = await requestJson<{ user: AuthUser }>(
    "/api/auth/login",
    jsonRequest("POST", {
      username: params.username,
      password: params.password,
      device_label: params.device_label ?? "browser",
    }),
    "Failed to login",
  );
  return body.user;
}

export async function logout(): Promise<void> {
  await requestVoid("/api/auth/logout", { method: "POST" }, "Failed to logout");
}

export async function startPairing(params?: { device_label?: string }): Promise<{ code: string; expires_at: number }> {
  return requestJson<{ code: string; expires_at: number }>(
    "/api/auth/pair/start",
    jsonRequest("POST", {
      device_label: params?.device_label ?? "mobile",
    }),
    "Failed to start pairing",
  );
}

export async function completePairing(params: { code: string; device_label?: string }): Promise<AuthUser> {
  const body = await requestJson<{ user: AuthUser }>(
    "/api/auth/pair/complete",
    jsonRequest("POST", {
      code: params.code,
      device_label: params.device_label ?? "mobile",
    }),
    "Failed to complete pairing",
  );
  return body.user;
}

export async function listAccessUsers(): Promise<AccessUsersPayload> {
  return requestJson<AccessUsersPayload>("/api/access/users", undefined, "Failed to list access users");
}

export async function getAccessOptions(): Promise<AccessOptionsPayload> {
  return requestJson<AccessOptionsPayload>("/api/access/options", undefined, "Failed to fetch access options");
}

export async function createAccessUser(payload: {
  username: string;
  password: string;
  role: AuthRole;
  display_name?: string;
}): Promise<AuthUser> {
  return requestJson<AuthUser>("/api/access/users", jsonRequest("POST", payload), "Failed to create access user");
}

export async function startAccessUserPairing(
  userId: string,
  params?: { device_label?: string },
): Promise<{ code: string; expires_at: number }> {
  return requestJson<{ code: string; expires_at: number }>(
    `/api/access/users/${encodeURIComponent(userId)}/pair/start`,
    jsonRequest("POST", {
      device_label: params?.device_label ?? "mobile",
    }),
    `Failed to start pairing for access user ${userId}`,
  );
}

export async function patchAccessUser(
  userId: string,
  payload: {
    display_name?: string;
    role?: AuthRole;
    password?: string;
    is_disabled?: boolean;
  },
): Promise<AuthUser> {
  return requestJson<AuthUser>(
    `/api/access/users/${encodeURIComponent(userId)}`,
    jsonRequest("PATCH", payload),
    `Failed to patch access user ${userId}`,
  );
}

export async function deleteAccessUser(userId: string): Promise<void> {
  await requestVoid(
    `/api/access/users/${encodeURIComponent(userId)}`,
    { method: "DELETE" },
    `Failed to delete access user ${userId}`,
  );
}

export async function upsertAccessGrant(
  userId: string,
  payload: {
    action: string;
    resource_type: string;
    include: string[];
    exclude: string[];
  },
): Promise<AuthUser> {
  return requestJson<AuthUser>(
    `/api/access/users/${encodeURIComponent(userId)}/grants`,
    jsonRequest("POST", payload),
    `Failed to upsert grant for ${userId}`,
  );
}

export async function deleteAccessGrant(userId: string, action: string, resourceType: string): Promise<AuthUser> {
  const query = new URLSearchParams({ action, resource_type: resourceType });
  return requestJson<AuthUser>(
    `/api/access/users/${encodeURIComponent(userId)}/grants?${query.toString()}`,
    { method: "DELETE" },
    `Failed to delete grant for ${userId}`,
  );
}

export async function fetchExtensions(signal?: AbortSignal): Promise<unknown[]> {
  return requestHostJson<unknown[]>("/api/extensions", { signal });
}

export async function fetchExtensionManagementCatalog(): Promise<ExtensionManagementCatalog> {
  return requestJson<ExtensionManagementCatalog>(
    "/api/extensions/manage",
    undefined,
    "Failed to list managed extensions",
  );
}

export async function installManualManagedExtension(pipSpec: string): Promise<ExtensionOperationResponse> {
  return requestJson<ExtensionOperationResponse>(
    "/api/extensions/manage/install",
    jsonRequest("POST", { pip_spec: pipSpec }),
    "Failed to install extension",
  );
}

export async function installRecommendedManagedExtension(extensionId: string): Promise<ExtensionOperationResponse> {
  return requestJson<ExtensionOperationResponse>(
    `/api/extensions/manage/recommended/${encodeURIComponent(extensionId)}/install`,
    { method: "POST" },
    `Failed to install extension ${extensionId}`,
  );
}

export async function enableManagedExtension(extensionId: string): Promise<ExtensionOperationResponse> {
  return requestJson<ExtensionOperationResponse>(
    `/api/extensions/manage/${encodeURIComponent(extensionId)}/enable`,
    { method: "POST" },
    `Failed to enable extension ${extensionId}`,
  );
}

export async function disableManagedExtension(extensionId: string): Promise<ExtensionOperationResponse> {
  return requestJson<ExtensionOperationResponse>(
    `/api/extensions/manage/${encodeURIComponent(extensionId)}/disable`,
    { method: "POST" },
    `Failed to disable extension ${extensionId}`,
  );
}

export async function removeManagedExtension(extensionId: string): Promise<ExtensionOperationResponse> {
  return requestJson<ExtensionOperationResponse>(
    `/api/extensions/manage/${encodeURIComponent(extensionId)}`,
    { method: "DELETE" },
    `Failed to remove extension ${extensionId}`,
  );
}

export async function getSettings(): Promise<AppSettings> {
  return requestJson<AppSettings>("/api/settings", undefined, "Failed to fetch settings");
}

export async function setInstallationTimezone(timezone: string | null): Promise<{ timezone: string | null }> {
  return requestJson("/api/settings/timezone", jsonRequest("PATCH", { timezone }), "Failed to save installation time zone");
}

export async function patchExtensionSettings(
  extensionId: string,
  patch: Record<string, unknown>,
): Promise<Record<string, unknown>> {
  const body = await requestJson<{ settings?: Record<string, unknown> }>(
    `/api/settings/extensions/${encodeURIComponent(extensionId)}`,
    jsonRequest("PATCH", patch ?? {}),
    `Failed to update settings for ${extensionId}`,
  );
  return body?.settings ?? {};
}

export async function emitEvent(eventName: string, payload: unknown, context: Record<string, unknown> = {}): Promise<EmitEventResponse> {
  return requestJson<EmitEventResponse>(
    `/api/events/${encodeURIComponent(eventName)}`,
    jsonRequest("POST", { payload, context }),
    `Failed to emit ${eventName}`,
  );
}

export async function getDevice(deviceId: string): Promise<{ device_id: string; state: boolean }> {
  return requestJson<{ device_id: string; state: boolean }>(
    `/api/devices/${encodeURIComponent(deviceId)}`,
    undefined,
    `Failed to fetch device ${deviceId}`,
  );
}

// A request without a deadline would block every later edit in this session.
function compositionRequest<T>(path: string, init?: RequestInit): Promise<T> {
  return requestHostJson<T>(path, { ...init, signal: AbortSignal.timeout(30_000), cache: "no-store" });
}

function checkComposition(value: Composition, expectedId?: string): Composition {
  if (typeof value?.id !== "string" || !value.id || (expectedId && expectedId !== value.id)
      || typeof value.name !== "string" || !Array.isArray(value.elements)) {
    throw new Error("Invalid composition response");
  }
  return value;
}

function checkIndex<T extends CompositionsIndex>(index: T): T {
  if (typeof index?.active_composition_id !== "string" || !Array.isArray(index.compositions)
      || !index.compositions.every(item => typeof item?.id === "string" && typeof item.name === "string")) {
    throw new Error("Invalid composition index");
  }
  return index;
}

export async function getComposition(): Promise<Composition> {
  return checkComposition(await compositionRequest("/api/composition"));
}

export async function putComposition(composition: Composition): Promise<Composition> {
  return checkComposition(await compositionRequest("/api/composition", jsonRequest("PUT", composition)), composition.id);
}

export async function patchCompositionMeta(id: string, changes: Record<string, unknown>, expected: Record<string, unknown>): Promise<Composition> {
  return checkComposition(await compositionRequest(
    `/api/compositions/${encodeURIComponent(id)}/meta`, jsonRequest("PATCH", { changes, expected }),
  ), id);
}

export async function listCompositions(): Promise<CompositionsIndex> {
  return checkIndex(await compositionRequest<CompositionsIndex>("/api/compositions"));
}

export async function createComposition(name: string, id?: string): Promise<Composition> {
  return checkComposition(await compositionRequest("/api/compositions", jsonRequest("POST", { name, id })), id);
}

export async function activateComposition(id: string): Promise<Composition> {
  return checkComposition(await compositionRequest(
    `/api/compositions/${encodeURIComponent(id)}/activate`, { method: "POST" },
  ), id);
}

export async function renameComposition(id: string, name: string, firstSpace = false): Promise<Composition> {
  return checkComposition(await compositionRequest(
    `/api/compositions/${encodeURIComponent(id)}`, jsonRequest("PATCH", firstSpace ? { name, first_space: true } : { name }),
  ), id);
}

export async function deleteComposition(id: string): Promise<DeleteCompositionResponse> {
  const result = checkIndex(await compositionRequest<DeleteCompositionResponse>(
    `/api/compositions/${encodeURIComponent(id)}`, { method: "DELETE" },
  ));
  checkComposition(result.active_composition, result.active_composition_id);
  return result;
}

export type GeographicMapConfiguration = {
  background: { id: string; name: string; url: string; attribution: string; nativeZoom: number };
  geocoding: { name: string; host: string; attribution: string };
};
export type GeographicPlace = { id: string; label: string; latitude: number; longitude: number };
export function getGeographicCompositions(signal?: AbortSignal): Promise<Composition[]> {
  return requestJson("/api/maps/compositions", { signal }, "Failed to load map compositions");
}
export function getGeographicMapConfiguration(signal?: AbortSignal): Promise<GeographicMapConfiguration> {
  return requestJson("/api/maps/config", { signal }, "Failed to load map configuration");
}
export function searchGeographicPlaces(query: string, language: string, signal: AbortSignal): Promise<GeographicPlace[]> {
  return requestJson("/api/maps/search", { ...jsonRequest("POST", { query, language }), signal }, "Failed to search address");
}

export async function listNotifications(
  paramsOrBefore: NotificationsListParams | number | null = null,
  limit = 40,
): Promise<NotificationsPage> {
  const listParams: NotificationsListParams =
    typeof paramsOrBefore === "object" && paramsOrBefore !== null
      ? paramsOrBefore
      : { before: paramsOrBefore, limit };
  const endpoint = listParams.historyEndpoint;
  if (endpoint && (!endpoint.startsWith("/api/") || endpoint.includes("\\") || endpoint.includes("#") || endpoint.includes(".."))) throw new Error("Invalid notification history endpoint");
  const [scopedPath, scopedQuery] = (endpoint ?? "").split("?", 2);
  const params = new URLSearchParams(scopedQuery);
  if (endpoint) params.set("mode", listParams.semantic === "visual" ? "visual" : listParams.semantic ? "text" : "literal");
  if (listParams.before != null) params.set("before", String(listParams.before));
  if (listParams.createdAfter != null) params.set("created_after", String(listParams.createdAfter));
  if (listParams.createdBefore != null) params.set("created_before", String(listParams.createdBefore));
  params.set("limit", String(listParams.limit ?? limit));
  for (const priority of listParams.priorities ?? []) {
    params.append("priority", priority);
  }
  for (const type of listParams.types ?? []) {
    if (type.trim()) params.append("type", type.trim());
  }
  if (Object.keys(listParams.dataFilter ?? {}).length) params.set("data_filter", JSON.stringify(listParams.dataFilter));
  const query = String(listParams.query ?? "").trim();
  if (query) params.set("query", query);
  if (listParams.semantic === "visual" && query) params.set("mode", "visual");
  const path = scopedPath || (listParams.semantic && query ? "/api/ai/history/search" : "/api/notifications");
  const res = await fetch(resolveToposyncUrl(`${path}?${params.toString()}`), { signal: listParams.signal });
  if (!endpoint && listParams.semantic && query && res.status === 404) {
    const fallback = await listNotifications({ ...listParams, semantic: false });
    return { ...fallback, next_cursor: null, search: { mode: "literal", status: "degraded" } };
  }
  if (!res.ok) throw new Error(`Failed to list notifications: ${res.status}`);
  const body = (await res.json()) as NotificationsPage;
  return { notifications: body.notifications ?? [], next_cursor: body.next_cursor ?? null, search: body.search };
}

export async function getNotificationsCount(options: AbortableRequestOptions = {}): Promise<NotificationsCount> {
  const res = await fetch("/api/notifications/count", { signal: options.signal });
  if (!res.ok) throw new Error(`Failed to count notifications: ${res.status}`);
  const body = (await res.json()) as Partial<NotificationsCount>;
  const by = body.by_priority ?? { low: 0, medium: 0, high: 0 };
  const unreadBy = body.unread_by_priority ?? by;
  const total = typeof body.total === "number" ? body.total : 0;
  const unreadTotal = typeof body.unread_total === "number" ? body.unread_total : total;
  return {
    total,
    by_priority: {
      low: typeof by.low === "number" ? by.low : 0,
      medium: typeof by.medium === "number" ? by.medium : 0,
      high: typeof by.high === "number" ? by.high : 0,
    },
    unread_total: unreadTotal,
    unread_by_priority: {
      low: typeof unreadBy.low === "number" ? unreadBy.low : 0,
      medium: typeof unreadBy.medium === "number" ? unreadBy.medium : 0,
      high: typeof unreadBy.high === "number" ? unreadBy.high : 0,
    },
  };
}

export async function markNotificationsViewed(): Promise<NotificationsCount> {
  const res = await fetch("/api/notifications/viewed", { method: "POST" });
  if (!res.ok) throw new Error(`Failed to mark notifications viewed: ${res.status}`);
  const body = (await res.json()) as Partial<NotificationsCount>;
  const by = body.by_priority ?? { low: 0, medium: 0, high: 0 };
  const unreadBy = body.unread_by_priority ?? { low: 0, medium: 0, high: 0 };
  return {
    total: typeof body.total === "number" ? body.total : 0,
    by_priority: {
      low: typeof by.low === "number" ? by.low : 0,
      medium: typeof by.medium === "number" ? by.medium : 0,
      high: typeof by.high === "number" ? by.high : 0,
    },
    unread_total: typeof body.unread_total === "number" ? body.unread_total : 0,
    unread_by_priority: {
      low: typeof unreadBy.low === "number" ? unreadBy.low : 0,
      medium: typeof unreadBy.medium === "number" ? unreadBy.medium : 0,
      high: typeof unreadBy.high === "number" ? unreadBy.high : 0,
    },
  };
}

export async function getNotification(
  notificationId: string,
  options: AbortableRequestOptions = {},
): Promise<Notification> {
  return requestJson(resolveToposyncUrl(`/api/notifications/${encodeURIComponent(notificationId)}`),
    { signal: options.signal, cache: "no-store" }, "Notification unavailable");
}

export async function listProcessingServers(
  options: AbortableRequestOptions = {},
): Promise<ProcessingServer[]> {
  const res = await fetch("/api/processing-servers", { signal: options.signal });
  if (!res.ok) throw new Error(`Failed to list processing servers: ${res.status}`);
  const body = (await res.json()) as { servers?: ProcessingServer[] };
  return body.servers ?? [];
}

export async function putProcessingServer(server: ProcessingServer): Promise<ProcessingServer> {
  const res = await fetch(`/api/processing-servers/${encodeURIComponent(server.id)}`, {
    method: "PUT",
    headers: { "content-type": "application/json" },
    body: JSON.stringify(server),
  });
  if (!res.ok) throw new Error(`Failed to save processing server ${server.id}: ${res.status}`);
  return res.json();
}

export async function deleteProcessingServer(serverId: string): Promise<ProcessingServer> {
  const res = await fetch(`/api/processing-servers/${encodeURIComponent(serverId)}`, { method: "DELETE" });
  if (!res.ok) throw new Error(`Failed to delete processing server ${serverId}: ${res.status}`);
  return res.json();
}

export async function getProcessingServerStatus(
  serverId: string,
  options: AbortableRequestOptions = {},
): Promise<ProcessingServerStatus> {
  const res = await fetch(`/api/processing-servers/${encodeURIComponent(serverId)}/status`, {
    signal: options.signal,
  });
  if (!res.ok) throw new Error(`Failed to fetch processing server status ${serverId}: ${res.status}`);
  return res.json();
}

export async function importProcessingServerVisionManifest(
  serverId: string,
  payload: ProcessingServerVisionManifestImportRequest,
): Promise<ProcessingServerVisionManifestImportResponse> {
  const res = await fetch(`/api/processing-servers/${encodeURIComponent(serverId)}/vision/manifests/import`, {
    method: "POST",
    headers: { "content-type": "application/json" },
    body: JSON.stringify(payload),
  });
  if (!res.ok) {
    throw new Error(
      await _parseHttpError(res, `Failed to import vision manifest on processing server ${serverId}: ${res.status}`),
    );
  }
  return res.json();
}

export async function inspectProcessingServerCustomOnnx(
  serverId: string,
  file: File,
): Promise<ProcessingServerVisionCustomOnnxInspectResponse> {
  const form = new FormData();
  form.set("file", file, file.name);
  const res = await fetch(`/api/processing-servers/${encodeURIComponent(serverId)}/vision/custom-onnx/inspect`, {
    method: "POST",
    body: form,
  });
  if (!res.ok) {
    throw new Error(
      await _parseHttpError(res, `Failed to inspect custom ONNX on processing server ${serverId}: ${res.status}`),
    );
  }
  return res.json();
}

export async function previewProcessingServerCustomOnnx(
  serverId: string,
  payload: ProcessingServerVisionCustomOnnxRequest,
  image: File,
): Promise<ProcessingServerVisionCustomOnnxPreviewResponse> {
  const form = new FormData();
  form.set("config_json", JSON.stringify(payload));
  form.set("image", image, image.name);
  const res = await fetch(`/api/processing-servers/${encodeURIComponent(serverId)}/vision/custom-onnx/preview`, {
    method: "POST",
    body: form,
  });
  if (!res.ok) {
    throw new Error(
      await _parseHttpError(res, `Failed to preview custom ONNX on processing server ${serverId}: ${res.status}`),
    );
  }
  return res.json();
}

export async function importProcessingServerCustomOnnx(
  serverId: string,
  payload: ProcessingServerVisionCustomOnnxRequest,
): Promise<ProcessingServerVisionManifestImportResponse> {
  const res = await fetch(`/api/processing-servers/${encodeURIComponent(serverId)}/vision/custom-onnx/import`, {
    method: "POST",
    headers: { "content-type": "application/json" },
    body: JSON.stringify(payload),
  });
  if (!res.ok) {
    throw new Error(
      await _parseHttpError(res, `Failed to import custom ONNX on processing server ${serverId}: ${res.status}`),
    );
  }
  return res.json();
}

export async function probeProcessingServerVisionHuggingFace(
  serverId: string,
  payload: ProcessingServerVisionHuggingFaceProbeRequest,
): Promise<ProcessingServerVisionHuggingFaceProbeResponse> {
  const res = await fetch(`/api/processing-servers/${encodeURIComponent(serverId)}/vision/huggingface/probe`, {
    method: "POST",
    headers: { "content-type": "application/json" },
    body: JSON.stringify(payload),
  });
  if (!res.ok) {
    throw new Error(
      await _parseHttpError(res, `Failed to probe Hugging Face repo on processing server ${serverId}: ${res.status}`),
    );
  }
  return res.json();
}

export async function inspectProcessingServerVisionHuggingFace(
  serverId: string,
  payload: ProcessingServerVisionHuggingFaceInspectRequest,
): Promise<ProcessingServerVisionHuggingFaceInspectResponse> {
  const res = await fetch(`/api/processing-servers/${encodeURIComponent(serverId)}/vision/huggingface/inspect`, {
    method: "POST",
    headers: { "content-type": "application/json" },
    body: JSON.stringify(payload),
  });
  if (!res.ok) {
    throw new Error(
      await _parseHttpError(res, `Failed to inspect Hugging Face ONNX on processing server ${serverId}: ${res.status}`),
    );
  }
  return res.json();
}

export async function exportProcessingServerVisionHuggingFace(
  serverId: string,
  payload: ProcessingServerVisionHuggingFaceExportRequest,
): Promise<ProcessingServerVisionHuggingFaceInspectResponse> {
  const res = await fetch(`/api/processing-servers/${encodeURIComponent(serverId)}/vision/huggingface/export`, {
    method: "POST",
    headers: { "content-type": "application/json" },
    body: JSON.stringify(payload),
  });
  if (!res.ok) {
    throw new Error(
      await _parseHttpError(res, `Failed to export Hugging Face model on processing server ${serverId}: ${res.status}`),
    );
  }
  return res.json();
}

export async function importProcessingServerVisionHuggingFace(
  serverId: string,
  payload: ProcessingServerVisionHuggingFaceImportRequest,
): Promise<ProcessingServerVisionManifestImportResponse> {
  const res = await fetch(`/api/processing-servers/${encodeURIComponent(serverId)}/vision/huggingface/import`, {
    method: "POST",
    headers: { "content-type": "application/json" },
    body: JSON.stringify(payload),
  });
  if (!res.ok) {
    throw new Error(
      await _parseHttpError(res, `Failed to import Hugging Face ONNX on processing server ${serverId}: ${res.status}`),
    );
  }
  return res.json();
}

export async function probeProcessingServerVisionRuntime(serverId: string, provider: string): Promise<Record<string, unknown>> {
  const res = await fetch(`/api/processing-servers/${encodeURIComponent(serverId)}/vision/runtime/probe`, {
    method: "POST", headers: { "content-type": "application/json" }, body: JSON.stringify({ provider }),
  });
  if (!res.ok) throw new Error(await _parseHttpError(res, `Runtime probe failed: ${res.status}`));
  return res.json();
}

export async function cleanupProcessingServerVisionBuilder(serverId: string, modelId: string): Promise<{ removed_bytes: number }> {
  const res = await fetch(`/api/processing-servers/${encodeURIComponent(serverId)}/vision/models/builder/cleanup`, {
    method: "POST", headers: { "content-type": "application/json" },
    body: JSON.stringify({ model_id: modelId, acknowledge_cleanup: true }),
  });
  if (!res.ok) throw new Error(await _parseHttpError(res, `Builder cleanup failed: ${res.status}`));
  return res.json();
}

export async function installProcessingServerVisionModel(
  serverId: string,
  modelId: string,
  payload: ProcessingServerVisionModelInstallRequest = {},
): Promise<ProcessingServerVisionModelInstallResponse> {
  const res = await fetch(`/api/processing-servers/${encodeURIComponent(serverId)}/vision/models/${encodeURIComponent(modelId)}/install`, {
    method: "POST",
    headers: { "content-type": "application/json" },
    body: JSON.stringify(payload),
  });
  if (!res.ok) {
    throw new Error(
      await _parseHttpError(res, `Failed to install vision model ${modelId} on processing server ${serverId}: ${res.status}`),
    );
  }
  return res.json();
}

export async function cancelProcessingServerVisionModel(
  serverId: string,
  modelId: string,
  payload: ProcessingServerVisionModelInstallRequest = {},
): Promise<ProcessingServerVisionModelInstallResponse> {
  const res = await fetch(`/api/processing-servers/${encodeURIComponent(serverId)}/vision/models/${encodeURIComponent(modelId)}/cancel`, {
    method: "POST",
    headers: { "content-type": "application/json" },
    body: JSON.stringify(payload),
  });
  if (!res.ok) {
    throw new Error(
      await _parseHttpError(res, `Failed to cancel vision model ${modelId} on processing server ${serverId}: ${res.status}`),
    );
  }
  return res.json();
}

export async function retryProcessingServerVisionModel(
  serverId: string,
  modelId: string,
  payload: ProcessingServerVisionModelInstallRequest = {},
): Promise<ProcessingServerVisionModelInstallResponse> {
  const res = await fetch(`/api/processing-servers/${encodeURIComponent(serverId)}/vision/models/${encodeURIComponent(modelId)}/retry`, {
    method: "POST",
    headers: { "content-type": "application/json" },
    body: JSON.stringify(payload),
  });
  if (!res.ok) {
    throw new Error(
      await _parseHttpError(res, `Failed to retry vision model ${modelId} on processing server ${serverId}: ${res.status}`),
    );
  }
  return res.json();
}

export const visionModelArtifactUpdatedEvent = "toposync:vision-model-artifact-updated";

export async function uploadProcessingServerVisionModelArtifact(
  serverId: string,
  modelId: string,
  file: File,
  options: {
    onProgress?: (progressPct: number, bytesUploaded: number, bytesTotal: number) => void;
  } = {},
): Promise<ProcessingServerVisionModelArtifactUploadResponse> {
  return await new Promise((resolve, reject) => {
    const xhr = new XMLHttpRequest();
    xhr.open(
      "POST",
      `/api/processing-servers/${encodeURIComponent(serverId)}/vision/models/${encodeURIComponent(modelId)}/artifact`,
    );
    xhr.responseType = "json";
    xhr.upload.onprogress = (event) => {
      if (!options.onProgress) return;
      const total = Number(event.total || file.size || 0);
      const loaded = Number(event.loaded || 0);
      const progress = total > 0 ? Math.max(0, Math.min(100, (loaded / total) * 100)) : 0;
      options.onProgress(progress, loaded, total);
    };
    xhr.onerror = () => reject(new Error(`Failed to upload vision model artifact for ${modelId}`));
    xhr.onload = () => {
      if (xhr.status >= 200 && xhr.status < 300) {
        window.dispatchEvent(new CustomEvent(visionModelArtifactUpdatedEvent, { detail: serverId }));
        resolve(xhr.response as ProcessingServerVisionModelArtifactUploadResponse);
        return;
      }
      const response = xhr.response;
      if (response && typeof response === "object" && "detail" in response && typeof response.detail === "string") {
        reject(new Error(response.detail));
        return;
      }
      reject(new Error(`Failed to upload vision model artifact ${modelId} on processing server ${serverId}: ${xhr.status}`));
    };
    const form = new FormData();
    form.set("file", file, file.name);
    xhr.send(form);
  });
}

export async function listPipelines(options: AbortableRequestOptions = {}): Promise<Pipeline[]> {
  const body = await requestJson<{ pipelines?: Pipeline[] }>(
    "/api/pipelines",
    { signal: options.signal },
    "Failed to list pipelines",
  );
  return body.pipelines ?? [];
}

export async function createPipeline(pipeline: Pipeline): Promise<Pipeline> {
  return requestJson<Pipeline>("/api/pipelines", jsonRequest("POST", pipeline), "Failed to create pipeline");
}

export async function putPipeline(name: string, pipeline: Pipeline): Promise<Pipeline> {
  return requestJson<Pipeline>(
    resolveToposyncUrl(`/api/pipelines/${encodeURIComponent(name)}`),
    jsonRequest("PUT", pipeline, { signal: AbortSignal.timeout(30_000) }),
    `Failed to save pipeline ${name}`,
  );
}

export async function getPipeline(name: string): Promise<Pipeline> {
  return requestJson<Pipeline>(resolveToposyncUrl(`/api/pipelines/${encodeURIComponent(name)}`), { signal: AbortSignal.timeout(30_000) }, "Failed to load pipeline");
}

export async function duplicatePipeline(name: string, newName: string, displayName = ""): Promise<Pipeline> {
  const res = await fetch(`/api/pipelines/${encodeURIComponent(name)}/duplicate`, {
    method: "POST",
    headers: { "content-type": "application/json" },
    body: JSON.stringify({ new_name: String(newName || ""), display_name: displayName }),
  });
  if (!res.ok) {
    const body = await res.json().catch(() => ({}));
    const detail = (body as any)?.detail ? String((body as any).detail) : String(res.status);
    throw new Error(detail);
  }
  return res.json();
}

export async function deletePipeline(name: string): Promise<Pipeline> {
  return requestJson<Pipeline>(
    `/api/pipelines/${encodeURIComponent(name)}`,
    { method: "DELETE" },
    `Failed to delete pipeline ${name}`,
  );
}

export async function getPipelineStats(name: string): Promise<PipelineStats> {
  return requestJson<PipelineStats>(
    `/api/pipelines/${encodeURIComponent(name)}/stats`,
    undefined,
    `Failed to fetch pipeline stats ${name}`,
  );
}

export async function resetPipelineStats(name: string): Promise<PipelineStats> {
  return requestJson<PipelineStats>(
    `/api/pipelines/${encodeURIComponent(name)}/stats/reset`,
    { method: "POST" },
    `Failed to reset pipeline stats ${name}`,
  );
}

export async function getPipelineRuntimeGraphInfo(
  options: AbortableRequestOptions = {},
): Promise<PipelineRuntimeGraphInfoResponse> {
  return requestJson<PipelineRuntimeGraphInfoResponse>(
    "/api/pipelines/runtime/graph-info",
    { signal: options.signal },
    "Failed to fetch pipeline runtime graph info",
  );
}

export async function getPipelineStorage(
  name: string,
  signal?: AbortSignal,
): Promise<PipelineStorageSummary> {
  return requestJson<PipelineStorageSummary>(
    `/api/pipelines/${encodeURIComponent(name)}/storage`,
    { signal },
    `Failed to fetch pipeline storage ${name}`,
  );
}

export async function cleanupPipelineStorage(
  name: string,
  options?: { purge?: boolean },
): Promise<PipelineStorageSummary> {
  const query = options?.purge ? "?purge=true" : "";
  return requestJson<PipelineStorageSummary>(
    `/api/pipelines/${encodeURIComponent(name)}/storage/cleanup${query}`,
    { method: "POST" },
    `Failed to clean pipeline storage ${name}`,
  );
}

export async function getPipelineTelemetryNumeric(
  name: string,
  nodeId: string,
  metricId: string,
  pointLimit: number = 720,
  windowSeconds?: number,
  signal?: AbortSignal,
): Promise<PipelineTelemetryNumeric> {
  const params = new URLSearchParams({
    node_id: String(nodeId || ""),
    metric_id: String(metricId || ""),
    point_limit: String(Math.max(50, Math.min(5000, Math.floor(pointLimit || 720)))),
  });
  if (Number.isFinite(windowSeconds) && (windowSeconds ?? 0) > 0) {
    params.set("window_seconds", String(Math.max(1, Math.floor(windowSeconds ?? 0))));
  }
  const res = await fetch(
    `/api/pipelines/${encodeURIComponent(name)}/telemetry/numeric?${params.toString()}`,
    { signal },
  );
  if (!res.ok) {
    throw new Error(
      `Failed to fetch pipeline telemetry numeric ${name}/${nodeId}/${metricId}: ${res.status}`,
    );
  }
  return res.json();
}

export async function getPipelineTelemetryImageMarkers(
  name: string,
  options?: {
    limit?: number;
    nodeId?: string;
    metricId?: string;
    windowSeconds?: number;
    signal?: AbortSignal;
  },
): Promise<PipelineTelemetryImageMarkers> {
  const params = new URLSearchParams();
  const limit = Math.max(1, Math.min(40000, Math.floor(options?.limit ?? 500)));
  params.set("limit", String(limit));
  if (options?.nodeId) params.set("node_id", String(options.nodeId));
  if (options?.metricId) params.set("metric_id", String(options.metricId));
  if (Number.isFinite(options?.windowSeconds) && (options?.windowSeconds ?? 0) > 0) {
    params.set("window_seconds", String(Math.max(1, Math.floor(options?.windowSeconds ?? 0))));
  }
  const res = await fetch(
    `/api/pipelines/${encodeURIComponent(name)}/telemetry/image-markers?${params.toString()}`,
    { signal: options?.signal },
  );
  if (!res.ok) throw new Error(`Failed to fetch pipeline telemetry markers ${name}: ${res.status}`);
  return res.json();
}

export async function getPipelinesTelemetryNumericOverview(
  options?: {
    metricIds?: string[];
    pipelineNames?: string[];
    pointLimit?: number;
    windowSeconds?: number;
    aggregation?: string;
    signal?: AbortSignal;
  },
): Promise<PipelinesTelemetryNumericOverview> {
  const params = new URLSearchParams();
  const aggregation = String(options?.aggregation || "max").trim() || "max";
  params.set("aggregation", aggregation);
  const metricIds = Array.isArray(options?.metricIds) ? options?.metricIds : [];
  for (const metricId of metricIds) {
    const value = String(metricId || "").trim();
    if (value) params.append("metric_id", value);
  }
  const pipelineNames = Array.isArray(options?.pipelineNames) ? options?.pipelineNames : [];
  for (const pipelineName of pipelineNames) {
    const value = String(pipelineName || "").trim();
    if (value) params.append("pipeline_name", value);
  }
  const pointLimit = Math.max(50, Math.min(5000, Math.floor(options?.pointLimit ?? 720)));
  params.set("point_limit", String(pointLimit));
  if (Number.isFinite(options?.windowSeconds) && (options?.windowSeconds ?? 0) > 0) {
    params.set("window_seconds", String(Math.max(1, Math.floor(options?.windowSeconds ?? 0))));
  }
  const res = await fetch(`/api/pipelines/telemetry/all/numeric?${params.toString()}`, {
    signal: options?.signal,
  });
  if (!res.ok) throw new Error(`Failed to fetch pipelines telemetry overview: ${res.status}`);
  return res.json();
}

export async function getPipelinesTelemetryImageMarkers(
  options?: {
    limit?: number;
    nodeId?: string;
    metricId?: string;
    pipelineNames?: string[];
    windowSeconds?: number;
    aggregation?: string;
    signal?: AbortSignal;
  },
): Promise<PipelinesTelemetryImageMarkers> {
  const params = new URLSearchParams();
  const aggregation = String(options?.aggregation || "max").trim() || "max";
  params.set("aggregation", aggregation);
  const limit = Math.max(1, Math.min(40000, Math.floor(options?.limit ?? 500)));
  params.set("limit", String(limit));
  if (options?.nodeId) params.set("node_id", String(options.nodeId));
  if (options?.metricId) params.set("metric_id", String(options.metricId));
  const pipelineNames = Array.isArray(options?.pipelineNames) ? options?.pipelineNames : [];
  for (const pipelineName of pipelineNames) {
    const value = String(pipelineName || "").trim();
    if (value) params.append("pipeline_name", value);
  }
  if (Number.isFinite(options?.windowSeconds) && (options?.windowSeconds ?? 0) > 0) {
    params.set("window_seconds", String(Math.max(1, Math.floor(options?.windowSeconds ?? 0))));
  }
  const res = await fetch(`/api/pipelines/telemetry/all/image-markers?${params.toString()}`, {
    signal: options?.signal,
  });
  if (!res.ok) throw new Error(`Failed to fetch pipelines telemetry markers: ${res.status}`);
  return res.json();
}

export async function compilePipeline(
  pipeline: Pipeline,
  options?: { signal?: AbortSignal },
): Promise<PipelineCompileOutput> {
  const res = await fetch("/api/pipelines/compile", {
    method: "POST",
    headers: { "content-type": "application/json" },
    body: JSON.stringify({ pipeline }),
    signal: options?.signal,
  });
  if (!res.ok) {
    const body = await res.json().catch(() => ({}));
    const detail = (body as any)?.detail ? String((body as any).detail) : String(res.status);
    throw new Error(detail);
  }
  return res.json();
}

export async function compilePipelinePython(
  pipeline: Pipeline,
  options?: { signal?: AbortSignal },
): Promise<PipelineCompilePythonOutput> {
  const res = await fetch("/api/pipelines/compile-python", {
    method: "POST",
    headers: { "content-type": "application/json" },
    body: JSON.stringify({ pipeline }),
    signal: options?.signal,
  });
  if (!res.ok) {
    const body = await res.json().catch(() => ({}));
    const detail = (body as any)?.detail ? String((body as any).detail) : String(res.status);
    throw new Error(detail);
  }
  return res.json();
}

export async function applyPipelineTemplateToCameras(
  payload: PipelineTemplateApplyCamerasRequest,
): Promise<PipelineTemplateApplyCamerasResponse> {
  const res = await fetch("/api/pipelines/templates/apply-cameras", {
    method: "POST",
    headers: { "content-type": "application/json" },
    body: JSON.stringify(payload),
  });
  if (!res.ok) {
    const body = await res.json().catch(() => ({}));
    const detail = (body as any)?.detail ? String((body as any).detail) : String(res.status);
    throw new Error(detail);
  }
  return res.json();
}

export async function listCamerasIndex(
  options: AbortableRequestOptions = {},
): Promise<CamerasIndexResponse> {
  const res = await fetch("/api/cameras/index", { signal: options.signal });
  if (!res.ok) throw new Error(`Failed to list cameras index: ${res.status}`);
  const body = (await res.json()) as { cameras?: CameraSummary[] };
  return { cameras: Array.isArray(body.cameras) ? body.cameras : [] };
}

export async function getCameraOnvifEvents(
  cameraId: string,
  signal?: AbortSignal,
): Promise<CameraOnvifEventsResponse> {
  const res = await fetch(`/api/cameras/cameras/${encodeURIComponent(cameraId)}/onvif/events`, { signal });
  if (!res.ok) {
    const body = await res.json().catch(() => ({}));
    const detail = (body as any)?.detail ? String((body as any).detail) : String(res.status);
    throw new Error(detail);
  }
  const body = (await res.json()) as Partial<CameraOnvifEventsResponse>;
  return {
    camera_id: String(body.camera_id || cameraId),
    camera_name: String(body.camera_name || ""),
    available: Boolean(body.available),
    error: String(body.error || ""),
    event_xaddr: String(body.event_xaddr || ""),
    boolean_states: Array.isArray(body.boolean_states) ? body.boolean_states : [],
    events: Array.isArray(body.events) ? body.events : [],
  };
}

export async function getCameraContexts(
  cameraId: string,
  options: AbortableRequestOptions = {},
): Promise<CameraContextsResponse> {
  const res = await fetch(`/api/cameras/cameras/${encodeURIComponent(cameraId)}/contexts`, {
    signal: options.signal,
  });
  if (!res.ok) throw new Error(`Failed to fetch camera contexts: ${res.status}`);
  return res.json();
}

export async function fetchCameraSnapshot(cameraId: string, signal?: AbortSignal, sourceId?: string): Promise<Blob> {
  return (await fetchCameraSnapshotWithEvidence(cameraId, signal, sourceId)).blob;
}

export async function fetchCameraSnapshotWithEvidence(cameraId: string, signal?: AbortSignal, sourceId?: string): Promise<{
  blob: Blob;
  capture: { capture_instance: string; generation: number } | null;
}> {
  const query = sourceId ? `?${new URLSearchParams({ source_id: sourceId })}` : "";
  const response = await fetch(resolveToposyncUrl(`/api/cameras/cameras/${encodeURIComponent(cameraId)}/snapshot${query}`), { signal });
  if (!response.ok) {
    const detail = await response.text().catch(() => "");
    throw new Error(detail || `Snapshot failed: ${response.status}`);
  }
  const captureInstance = response.headers.get("X-Toposync-Snapshot-Capture-Instance")?.trim();
  const rawGeneration = response.headers.get("X-Toposync-Snapshot-Frame-Generation");
  const generation = rawGeneration && /^\d+$/.test(rawGeneration) ? Number(rawGeneration) : NaN;
  const capture = captureInstance && Number.isSafeInteger(generation)
    ? { capture_instance: captureInstance, generation } : null;
  return { blob: await response.blob(), capture };
}

export async function fetchRtspSnapshot(
  options: { url: string; username?: string; password?: string },
  signal?: AbortSignal,
): Promise<Blob> {
  const response = await fetch("/api/cameras/rtsp/snapshot", {
    method: "POST",
    headers: { "content-type": "application/json" },
    body: JSON.stringify({
      url: options.url,
      username: options.username ?? "",
      password: options.password ?? "",
    }),
    signal,
  });
  if (!response.ok) {
    const detail = await response.text().catch(() => "");
    throw new Error(detail || `Snapshot failed: ${response.status}`);
  }
  return response.blob();
}

export async function fetchPipelinePreviewFrame(
  payload: PipelinePreviewFrameRequest,
  signal?: AbortSignal,
): Promise<Blob> {
  const response = await fetchPipelinePreviewResponse(payload, signal);
  return response.blob();
}

async function fetchPipelinePreviewResponse(payload: PipelinePreviewFrameRequest, signal?: AbortSignal): Promise<Response> {
  const response = await fetch(resolveToposyncUrl("/api/pipelines/preview/frame"), {
    method: "POST",
    headers: { "content-type": "application/json" },
    body: JSON.stringify(payload),
    signal,
  });
  if (!response.ok) {
    const detail = await response.text().catch(() => "");
    throw new Error(detail || `Preview failed: ${response.status}`);
  }
  return response;
}

export async function fetchPipelineReferenceFrame(
  payload: PipelinePreviewFrameRequest,
  signal?: AbortSignal,
): Promise<PipelineReferenceFrame> {
  const response = await fetchPipelinePreviewResponse({ ...payload, purpose: "reference", fallback_snapshot: null, format: "png" }, signal);
  let evidence: PipelineReferenceEvidence;
  try {
    evidence = JSON.parse(response.headers.get("X-Toposync-Capture-Evidence") ?? "null");
    const sample = evidence?.sample;
    if (!evidence || typeof evidence.source_identity !== "string" || !evidence.source_identity.trim()
        || evidence.source_identity.length > 200 || !/^[a-f0-9]{64}$/.test(evidence.preparation_revision)
        || typeof sample?.capture_instance !== "string" || !/^[A-Za-z0-9_-]{1,128}$/.test(sample.capture_instance)
        || !Number.isSafeInteger(sample.generation) || sample.generation < 0
        || !Number.isSafeInteger(sample.sequence) || sample.sequence <= 0
        || !Number.isFinite(evidence.observed_at) || evidence.observed_at < 0
        || !["capture", "receipt"].includes(evidence.freshness_basis) || evidence.historical_fallback !== false
        || typeof evidence.prepared_region !== "boolean") {
      throw new Error("Invalid capture evidence");
    }
  } catch {
    throw new Error("reference_capture_evidence_invalid");
  }
  const blob = await response.blob();
  signal?.throwIfAborted();
  const receipt = response.headers.get("X-Toposync-Capture-Receipt") ?? "";
  if (!receipt || receipt.length > 4096) throw new Error("reference_capture_receipt_invalid");
  if (blob.type !== "image/png" || blob.size === 0 || blob.size > 8 * 1024 * 1024) {
    throw new Error("reference_capture_image_invalid");
  }
  return { blob, evidence, receipt };
}

export async function listPipelineOperators(
  options: AbortableRequestOptions = {},
): Promise<PipelineOperatorDefinition[]> {
  const body = await requestJson<{ operators?: PipelineOperatorDefinition[] }>(
    "/api/pipelines/operators",
    { signal: options.signal },
    "Failed to list pipeline operators",
  );
  return body.operators ?? [];
}

export async function validateFilterExpression(
  expression: string,
  options?: { signal?: AbortSignal },
): Promise<FilterExpressionValidateResponse> {
  const res = await fetch("/api/pipelines/filter-expression/validate", {
    method: "POST",
    headers: { "Content-Type": "application/json" },
    body: JSON.stringify({ expression }),
    signal: options?.signal,
  });
  if (!res.ok) {
    const detail = await res.text().catch(() => "");
    throw new Error(detail || `Failed to validate filter expression: ${res.status}`);
  }
  return (await res.json()) as FilterExpressionValidateResponse;
}

export async function listHomeAssistantServers(
  options: AbortableRequestOptions = {},
): Promise<HomeAssistantServerInfo[]> {
  const body = await requestJson<unknown>(
    "/api/home_assistant/servers",
    { signal: options.signal },
    "Failed to list Home Assistant servers",
  );
  return Array.isArray(body) ? (body as HomeAssistantServerInfo[]) : [];
}

export async function getHomeAssistantRegistry(
  serverId: string,
  options: AbortableRequestOptions = {},
): Promise<HomeAssistantRegistryResponse> {
  const body = await requestJson<any>(
    `/api/home_assistant/${encodeURIComponent(serverId)}/registry`,
    { signal: options.signal },
    "Failed to load Home Assistant registry",
  );
  return {
    entities: Array.isArray(body?.entities) ? (body.entities as HomeAssistantRegistryEntityInfo[]) : [],
    devices: Array.isArray(body?.devices) ? (body.devices as HomeAssistantRegistryDeviceInfo[]) : [],
    device_entities:
      body?.device_entities && typeof body.device_entities === "object" && !Array.isArray(body.device_entities)
        ? (body.device_entities as Record<string, string[]>)
        : {},
  };
}

export async function listHomeAssistantServices(
  serverId: string,
  options: { domain?: string; signal?: AbortSignal } = {},
): Promise<HomeAssistantServiceInfo[]> {
  const query = new URLSearchParams();
  if (options?.domain) query.set("domain", options.domain);
  const suffix = query.size > 0 ? `?${query.toString()}` : "";
  const body = await requestJson<unknown>(
    `/api/home_assistant/${encodeURIComponent(serverId)}/services${suffix}`,
    { signal: options.signal },
    "Failed to list Home Assistant services",
  );
  return Array.isArray(body) ? (body as HomeAssistantServiceInfo[]) : [];
}

export async function listStreamingTransmissions(options: AbortableRequestOptions = {}): Promise<StreamingTransmission[]> {
  return requestJson<StreamingTransmission[]>(
    "/api/streams/transmissions",
    { signal: options.signal },
    "Failed to list streaming transmissions",
  );
}

export async function listStreamingCameraLiveViews(options: AbortableRequestOptions = {}): Promise<StreamingCameraLiveView[]> {
  return requestJson<StreamingCameraLiveView[]>(
    "/api/streams/live-views",
    { signal: options.signal },
    "Failed to list live cameras",
  );
}

export async function listStreamingPublications(
  cameraId?: string,
  options: AbortableRequestOptions = {},
): Promise<StreamingStreamPublication[]> {
  const params = new URLSearchParams();
  const normalizedCameraId = String(cameraId || "").trim();
  if (normalizedCameraId) params.set("camera_id", normalizedCameraId);
  const query = params.toString();
  return requestJson<StreamingStreamPublication[]>(
    `/api/streams/publications${query ? `?${query}` : ""}`,
    { signal: options.signal },
    "Failed to list streaming publications",
  );
}

export async function updateStreamingCameraSourcePublication(
  cameraId: string,
  sourceId: string,
  patch: Partial<Pick<StreamingStreamPublication, "enabled" | "label" | "role" | "host_server_id" | "quality_policy" | "transport_policy">>,
): Promise<StreamingStreamPublication> {
  return requestJson<StreamingStreamPublication>(
    `/api/streams/publications/camera-sources/${encodeURIComponent(cameraId)}/${encodeURIComponent(sourceId)}`,
    jsonRequest("PUT", patch),
    "Failed to update streaming publication",
  );
}

export async function reconcileStreamingPublications(): Promise<unknown> {
  return requestJson<unknown>("/api/streams/reconcile", { method: "POST" }, "Failed to reconcile streaming publications");
}

export async function updateStreamingCameraLiveView(
  liveViewId: string,
  liveView: StreamingCameraLiveView,
): Promise<StreamingCameraLiveView> {
  return requestJson<StreamingCameraLiveView>(
    `/api/streams/camera-live-views/${encodeURIComponent(liveViewId)}`,
    jsonRequest("PUT", liveView),
    `Failed to update live camera view ${liveViewId}`,
  );
}

export type StreamingCameraLivePlaybackOptions = {
  context?: StreamingCameraLiveContext;
  variantId?: string | null;
  signal?: AbortSignal;
};

export async function getStreamingCameraLiveViewPlayback(
  liveViewId: string,
  options: StreamingCameraLivePlaybackOptions = {},
): Promise<StreamingCameraLiveViewPlaybackResponse> {
  const params = new URLSearchParams();
  if (options.context) params.set("context", options.context);
  const variantId = String(options.variantId || "").trim();
  if (variantId) params.set("variant_id", variantId);
  const query = params.toString();
  return requestJson<StreamingCameraLiveViewPlaybackResponse>(
    `/api/streams/live-views/${encodeURIComponent(liveViewId)}/playback${query ? `?${query}` : ""}`,
    { signal: options.signal },
    `Failed to resolve live camera playback for ${liveViewId}`,
  );
}

export async function getStreamingQualityProfiles(options: AbortableRequestOptions = {}): Promise<StreamingQualityProfilesResponse> {
  return requestJson<StreamingQualityProfilesResponse>(
    "/api/streams/quality-profiles",
    { signal: options.signal },
    "Failed to fetch streaming quality profiles",
  );
}

export type StreamingTransmissionUrlSelectionOptions = {
  outputId?: string | null;
  qualityProfileId?: StreamingQualityProfileId | null;
};

export type StreamingTransmissionUrlRequestOptions = StreamingTransmissionUrlSelectionOptions & AbortableRequestOptions;

function streamingTransmissionUrlSelectionQuery(options?: StreamingTransmissionUrlSelectionOptions): string {
  const params = new URLSearchParams();
  const outputId = String(options?.outputId || "").trim();
  const qualityProfileId = String(options?.qualityProfileId || "").trim();
  if (outputId) params.set("output_id", outputId);
  if (qualityProfileId) params.set("quality_profile_id", qualityProfileId);
  const query = params.toString();
  return query ? `?${query}` : "";
}

export async function getStreamingTransmissionUrls(
  transmissionId: string,
  options?: StreamingTransmissionUrlRequestOptions,
): Promise<StreamingTransmissionUrlsResponse> {
  const query = streamingTransmissionUrlSelectionQuery(options);
  return requestJson<StreamingTransmissionUrlsResponse>(
    `/api/streams/transmissions/${encodeURIComponent(transmissionId)}/urls${query}`,
    { signal: options?.signal },
    `Failed to fetch streaming URLs for ${transmissionId}`,
  );
}

export async function getStreamingTransmissionPlaybackPlan(
  transmissionId: string,
  options?: StreamingTransmissionUrlRequestOptions & {
    client?: "app" | "web" | "ha_ingress" | "ha_entity";
    context?: StreamingCameraLiveContext;
    lowLatency?: boolean;
  },
): Promise<StreamingPlaybackPlanResponse> {
  const params = new URLSearchParams();
  const outputId = String(options?.outputId || "").trim();
  const qualityProfileId = String(options?.qualityProfileId || "").trim();
  const client = String(options?.client || "web").trim();
  const context = String(options?.context || "").trim();
  if (outputId) params.set("output_id", outputId);
  if (qualityProfileId) params.set("quality_profile_id", qualityProfileId);
  if (client) params.set("client", client);
  if (context) params.set("context", context);
  if (options?.lowLatency) params.set("low_latency", "true");
  const query = params.toString() ? `?${params.toString()}` : "";
  return requestJson<StreamingPlaybackPlanResponse>(
    `/api/streams/transmissions/${encodeURIComponent(transmissionId)}/playback-plan${query}`,
    { signal: options?.signal },
    `Failed to fetch streaming playback plan for ${transmissionId}`,
  );
}

export async function primeStreamingTransmissionDemand(
  transmissionId: string,
  options?: StreamingTransmissionUrlSelectionOptions,
): Promise<StreamingTransmissionDemandPrimeResponse> {
  const query = streamingTransmissionUrlSelectionQuery(options);
  return requestJson<StreamingTransmissionDemandPrimeResponse>(
    `/api/streams/transmissions/${encodeURIComponent(transmissionId)}/demand/prime${query}`,
    { method: "POST" },
    `Failed to prime streaming demand for ${transmissionId}`,
  );
}

export async function heartbeatStreamingTransmissionDemand(
  transmissionId: string,
  request: StreamingTransmissionDemandHeartbeatRequest,
): Promise<StreamingTransmissionDemandHeartbeatResponse> {
  return requestJson<StreamingTransmissionDemandHeartbeatResponse>(
    `/api/streams/transmissions/${encodeURIComponent(transmissionId)}/demand/heartbeat`,
    jsonRequest("POST", {
      playback_session_id: request.playbackSessionId,
      output_id: request.outputId ?? null,
      quality_profile_id: request.qualityProfileId ?? null,
      transport: request.transport,
      source: request.source ?? "player",
      ttl_seconds: request.ttlSeconds ?? null,
    }),
    `Failed to renew streaming demand for ${transmissionId}`,
  );
}

export async function getStreamingTransmissionCameraPresets(
  transmissionId: string,
  options: AbortableRequestOptions = {},
): Promise<StreamingTransmissionCameraPresetsResponse> {
  return requestJson<StreamingTransmissionCameraPresetsResponse>(
    `/api/streams/transmissions/${encodeURIComponent(transmissionId)}/camera/presets`,
    { signal: options.signal },
    `Failed to fetch PTZ presets for ${transmissionId}`,
  );
}

export async function gotoStreamingTransmissionCameraPreset(
  transmissionId: string,
  presetToken: string,
): Promise<{ ok: boolean }> {
  return requestJson<{ ok: boolean }>(
    `/api/streams/transmissions/${encodeURIComponent(transmissionId)}/camera/goto-preset`,
    jsonRequest("POST", { preset_token: presetToken }),
    `Failed to go to PTZ preset for ${transmissionId}`,
  );
}

export async function getStreamingTransmissionCameraStatus(
  transmissionId: string,
  options: AbortableRequestOptions = {},
): Promise<StreamingTransmissionCameraStatusResponse> {
  return requestJson<StreamingTransmissionCameraStatusResponse>(
    `/api/streams/transmissions/${encodeURIComponent(transmissionId)}/camera/status`,
    { signal: options.signal },
    `Failed to fetch PTZ status for ${transmissionId}`,
  );
}

export async function moveStreamingTransmissionCamera(
  transmissionId: string,
  payload: { pan: number; tilt: number; zoom: number; timeout_s?: number | null },
): Promise<{ ok: boolean }> {
  return requestJson<{ ok: boolean }>(
    `/api/streams/transmissions/${encodeURIComponent(transmissionId)}/camera/move`,
    jsonRequest("POST", payload),
    `Failed to move PTZ camera for ${transmissionId}`,
  );
}

export async function stopStreamingTransmissionCamera(
  transmissionId: string,
  payload?: { pan_tilt?: boolean; zoom?: boolean },
): Promise<{ ok: boolean }> {
  return requestJson<{ ok: boolean }>(
    `/api/streams/transmissions/${encodeURIComponent(transmissionId)}/camera/stop`,
    jsonRequest("POST", payload ?? {}),
    `Failed to stop PTZ camera for ${transmissionId}`,
  );
}

export async function getStreamingOutputsRuntime(options: AbortableRequestOptions = {}): Promise<StreamingOutputsRuntimeResponse> {
  return requestJson<StreamingOutputsRuntimeResponse>(
    "/api/streams/runtime/outputs",
    { signal: options.signal },
    "Failed to fetch streaming runtime outputs",
  );
}

export async function getStreamingRuntimeHealth(options: AbortableRequestOptions = {}): Promise<StreamingRuntimeHealthResponse> {
  return requestJson<StreamingRuntimeHealthResponse>(
    "/api/streams/runtime/health",
    { signal: options.signal },
    "Failed to fetch streaming runtime health",
  );
}

export async function getStreamingRuntimePipelines(options: AbortableRequestOptions = {}): Promise<StreamingRuntimePipelinesResponse> {
  return requestJson<StreamingRuntimePipelinesResponse>(
    "/api/streams/runtime/pipelines",
    { signal: options.signal },
    "Failed to fetch streaming runtime pipelines",
  );
}

export async function postStreamingPlaybackEvents(payload: StreamingPlaybackEventsRequest): Promise<void> {
  await requestVoid(
    "/api/streams/runtime/playback-events",
    jsonRequest("POST", payload),
    "Failed to post streaming playback events",
  );
}


export type VisualHistorySetup = {
  ready: boolean;
  install_supported: boolean;
  model_id?: string;
  server_id?: string;
  reason?: string;
  job?: { job_id: string; status: string; progress_pct: number } | null;
};

export async function getVisualHistorySetup(signal?: AbortSignal): Promise<VisualHistorySetup> {
  const response = await fetch("/api/ai/history/visual-setup", { signal });
  if (!response.ok) throw new Error(`Visual search setup: ${response.status}`);
  return response.json();
}


export type NotificationDataOption = { value: string; label: string | null };
export async function getNotificationDataOptions(field: string, labelField: string, signal?: AbortSignal): Promise<NotificationDataOption[]> {
  const params = new URLSearchParams({ field, label_field: labelField });
  const response = await fetch(resolveToposyncUrl(`/api/notifications/data-options?${params}`), { signal });
  if (!response.ok) throw new Error(`History options: ${response.status}`);
  return (await response.json()).options;
}

export function fetchLivePositions(compositionId: string, signal: AbortSignal) {
  const query = new URLSearchParams({ composition_id: compositionId });
  return requestJson<{ observing: boolean; positions: Array<{ x: number; z: number }> }>(
    resolveToposyncUrl(`/api/automatic/positions?${query}`), { signal }, "Live positions unavailable",
  );
}

export async function fetchAutomatic(signal?: AbortSignal): Promise<import("./automatic").AutomaticSnapshot> {
  return requestJson(resolveToposyncUrl("/api/automatic"), { signal }, "Automatic unavailable");
}
export async function retryAutomaticProviders(signal: AbortSignal): Promise<import("./automatic").AutomaticSnapshot> {
  const next = await requestHostJson<import("./automatic").AutomaticSnapshot>("/api/automatic/providers/retry", {
    method: "POST", signal: AbortSignal.any([signal, AbortSignal.timeout(30_000)]),
  });
  if (!Number.isSafeInteger(next?.configuration?.revision) || !Array.isArray(next.configuration.intents)
    || !Array.isArray(next.catalog) || !Array.isArray(next.targets) || !Array.isArray(next.provider_errors)
    || !next.activities || typeof next.activities !== "object") {
    throw new Error("Invalid Automatic snapshot");
  }
  return next;
}
export async function previewAutomatic(configuration: import("./automatic").AutomaticConfiguration, expectedRevision: number): Promise<import("./automatic").AutomaticPreview> {
  return requestJson(resolveToposyncUrl("/api/automatic/preview"), jsonRequest("POST", { configuration, expected_revision: expectedRevision }), "Could not prepare activity");
}
export async function saveAutomatic(configuration: import("./automatic").AutomaticConfiguration, expectedRevision: number, reviewedPreparations: Record<string, string> = {}): Promise<import("./automatic").AutomaticSnapshot> {
  return requestJson(resolveToposyncUrl("/api/automatic"), jsonRequest("PUT", { configuration, expected_revision: expectedRevision, reviewed_preparations: reviewedPreparations }), "Could not save activity");
}
export async function useAutomaticInFlow(intentId: string, expectedRevision: number, productionRevision?: string): Promise<void> {
  await requestJson(resolveToposyncUrl(`/api/automatic/${encodeURIComponent(intentId)}/flow`), jsonRequest("POST", { expected_revision: expectedRevision, production_revision: productionRevision }), "Could not create manual flow");
}
