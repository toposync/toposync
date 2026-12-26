export type AttentionExecutionMode = "disabled" | "shadow" | "live_preset" | "live_panorama" | "paused";
export type AttentionResumableMode = Exclude<AttentionExecutionMode, "paused">;

export type AttentionRuntimeState =
  | "IDLE"
  | "CANDIDATE"
  | "ACQUIRING"
  | "FOLLOWING"
  | "FOCUSED"
  | "GRACE"
  | "RETURNING"
  | "MANUAL_OVERRIDE"
  | "FAULT";

export type AttentionEventTypeCatalogItem = {
  event_type: string;
  profile_ids: string[];
};

export type AttentionBindingCatalogItem = {
  pipeline_name: string;
  node_id: string;
  profile_id: string;
  event_type: string;
  event_type_field: string;
  observer_camera_id?: string | null;
  enabled: boolean;
};

export type AttentionViewCatalogItem = {
  id: string;
  label: string;
  composition_id: string;
  composition_name: string;
  camera_element_id: string;
  preset_name: string;
  quality: string;
  pose_bound: boolean;
  compatible_source_ids: string[];
  compatible_roles: string[];
  physical_view_id: string;
};

export type AttentionCameraCatalogItem = {
  id: string;
  name: string;
  enabled: boolean;
  actuator_id: string;
  control_source_id: string;
  automation_exclusive_control_confirmed: boolean | null;
  automation_ready_reason: string;
  permissions: {
    configure: boolean;
    control: boolean;
  };
  sources: Array<{
    id: string;
    name: string;
    role: string;
    kind: string;
    enabled: boolean;
    is_default: boolean;
    view_id: string;
    has_ptz: boolean;
  }>;
  views: AttentionViewCatalogItem[];
  panorama_mappings?: Array<{
    composition_id: string;
    composition_name: string;
    element_id: string;
    element_name?: string;
    source_id: string;
    job_id?: string;
    revision?: number;
    ready: boolean;
    reason: string;
    applies: boolean;
    attention_qualified: boolean;
  }>;
};

export type AttentionRouteBinding = {
  job_id: string;
  route_id: string;
  route_revision: number;
};

export type OpticalPointBinding = {
  binding_id: string;
  revision: number;
  zoom_source_id: string;
};

export type AttentionCatalogResponse = {
  generated_at: number;
  operator_id: string;
  modes: AttentionExecutionMode[];
  states: AttentionRuntimeState[];
  event_types: AttentionEventTypeCatalogItem[];
  cameras: AttentionCameraCatalogItem[];
  bindings: AttentionBindingCatalogItem[];
  permissions: {
    configure: boolean;
    control: boolean;
  };
  services: Record<string, boolean>;
  partial_errors: Array<{
    source: string;
    code: string;
    message: string;
  }>;
};

export type AttentionEventPolicy = {
  event_type: string;
  enabled: boolean;
  priority: number;
  preferred_view_id: string;
  route?: AttentionRouteBinding | null;
};

export type AttentionProfile = {
  id: string;
  name: string;
  mode: AttentionExecutionMode;
  operator_managed?: boolean;
  follow_view_updates?: boolean;
  follow_interval_seconds?: number;
  follow_observation_timeout_seconds?: number;
  resume_mode?: AttentionResumableMode | null;
  campaign_ends_at?: number | null;
  campaign_command_budget?: { maximum_commands: number; return_commands_reserved: number } | null;
  camera_id: string;
  source_id: string;
  ptz_device_id: string;
  same_head_observer_acknowledged: boolean;
  composition_id: string;
  panorama_element_id?: string;
  optical_point?: OpticalPointBinding | null;
  event_focus?: { min_redirect_seconds: number };
  home_target?: { x: number; z: number; y?: number } | null;
  attention_region?: Array<{ x: number; z: number }>;
  home_view_id: string;
  eligible_view_ids: string[];
  event_policies: AttentionEventPolicy[];
  equal_priority_policy?: "keep_current" | "newest_confirmed";
  candidate_confirm_seconds: number;
  min_focus_seconds: number;
  max_focus_seconds: number;
  close_grace_seconds: number;
  border_grace_seconds: number;
  interior_grace_seconds: number;
  cooldown_seconds: number;
  stale_timeout_seconds: number;
  settle_timeout_seconds: number;
  lease_ttl_seconds: number;
  max_movements_per_minute: number;
  minimum_target_confidence: number;
};

export type AttentionProfilesResponse = {
  profiles: AttentionProfile[];
};

export type AttentionReadinessIssue = {
  severity: "warning" | "error";
  code: string;
  message: string;
  blocking: boolean;
};

export type AttentionValidationResponse = {
  qualification_progress?: {
    required_marks: number;
    repetitions: number;
    completed_marks: number;
    passes: number[];
  };
  ok: boolean;
  profile_id: string;
  mode: AttentionExecutionMode;
  issues: AttentionReadinessIssue[];
  resolved_targets?: Record<string, { revision: number; target: { ray: number[] } }>;
  resolved_views: Record<string, {
    view_id?: string;
    confidence?: number;
    reason?: string;
  }>;
  automation_ready: boolean | null;
  automation_ready_reason: string;
  services: Record<string, boolean>;
};

export type EventFocusStatus = {
  event_key: string;
  event_id: string;
  subject_id: string;
  area_id: string;
  camera_id: string;
  source_id: string;
  source_artifact_id: string;
  source_artifact_revision: number;
  geometry_digest: string;
  panorama_point: { x: number; y: number };
  observed_seconds: number;
  redirect_remaining_seconds: number;
  last_confirmed_at: number;
  reason: string;
  stale: boolean;
};

export type AttentionSession = {
  campaign_command_budget?: {
    profile_id: string;
    campaign_ends_at: number;
    maximum_commands: number;
    return_commands_reserved: number;
    consumed: number;
  } | null;
  campaign_expired?: boolean;
  campaign_finishing?: boolean;
  follow_view_updates?: boolean;
  ptz_device_id: string;
  profile_id: string;
  state: AttentionRuntimeState;
  state_since: number;
  active_event_key: string;
  event_focus?: EventFocusStatus | null;
  active_view_id: string;
  active_target?: { ray: number[]; revision: number; source_id: string } | null;
  following_framing?: {
    kind: "projected_framing_during_command";
    source_id: string;
    center_error_pixels: number;
    within_center_tolerance: boolean;
    observation_age_seconds: number;
    arrival_verified: false;
    stop_confirmed: false;
    subject_visibility_verified: false;
  } | null;
  observed_framing?: {
    observed_after_arrival?: boolean;
    publication_age_seconds?: number | null;
    publication_recent?: boolean;
    on_selected_source?: boolean;
    box_with_margin?: boolean;
  } | null;
  active_priority?: number | null;
  candidate_event_key: string;
  candidate_view_id: string;
  pending_events: number;
  lease_active: boolean;
  focused_since?: number | null;
  grace_until?: number | null;
  cooldown_until?: number | null;
  last_heartbeat_at?: number | null;
  movements_last_minute: number;
  paused: boolean;
  fault: string;
};

export type AttentionStatusResponse = {
  generated_at: number;
  devices: AttentionSession[];
  services: Record<string, boolean>;
};

export type AttentionDecision = {
  seq: number;
  id: string;
  ptz_device_id: string;
  profile_id: string;
  event_key: string;
  pipeline_name: string;
  state: AttentionRuntimeState;
  action: string;
  reason: string;
  priority: number;
  created_at: number;
  details: Record<string, unknown>;
};

export type AttentionDecisionsResponse = {
  decisions: AttentionDecision[];
  next_cursor?: number | null;
};

export type AttentionCommand = "pause" | "resume" | "return-home";

export type AttentionRequestOperatorConfig = {
  preview_follow_views?: boolean;
  profile_id: string;
  camera_id: string;
  source_id: string;
  composition_id: string;
  priority: number;
  hold_after_close_seconds: number | null;
  hold_after_border_seconds: number | null;
  hold_after_interior_seconds: number | null;
  native_tracking_disabled_confirmed: boolean;
  event_type: string;
  event_type_field: string;
  event_id_field: string;
  world_envelope_field: string;
  world_anchor_field: string;
  bbox01_field: string;
  target_member_role?: string;
  preferred_view_id_field: string;
};
