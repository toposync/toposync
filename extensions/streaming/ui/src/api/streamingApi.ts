import { requestJson, requestVoid } from "@toposync/plugin-api";

import type {
  CameraLiveView,
  CameraLiveViewGenerateResponse,
  CameraIndexResponse,
  EngineStatusResponse,
  StreamingDestinationStatus,
  ProcessingServer,
  ProcessingServersListResponse,
  StreamingOutputsRuntimeResponse,
  StreamingCameraIngestAuthResponse,
  StreamingHlsProbeResponse,
  StreamingJsmpegStatusResponse,
  StreamingRuntimeHealthResponse,
  StreamingRuntimeEncodersResponse,
  StreamingRuntimeObservabilityResponse,
  StreamingRuntimePipelinesResponse,
  StreamingQualityProfilesResponse,
  TransmissionDemandResponse,
  StreamingExtensionSettings,
  StreamingPreferredPorts,
  StreamPublication,
  StreamingWizardCreatePipelineRequest,
  StreamingWizardCreatePipelineResponse,
  StreamsHealthResponse,
  Transmission,
  TransmissionUrlsResponse,
} from "../types";

type EngineAction = "start" | "stop" | "restart" | "reclaim";

export type CreateTransmissionRequest = {
  name: string;
  path: string;
  enabled?: boolean;
  host_server_id?: string;
  camera_controls?: { enabled: boolean; camera_id: string; camera_source_id?: string | null } | null;
  outputs?: Array<{
    id?: string;
    protocol: "hls" | "rtsp" | "webrtc";
    enabled?: boolean;
    resolution?: { width: number; height: number };
    fps_limit?: number;
  }>;
};

type PatchStreamingSettingsRequest = {
  camera_live_views?: CameraLiveView[];
  transmissions?: Transmission[];
  publications?: StreamPublication[];
  engine?: {
    enabled?: boolean;
    expose_to_lan?: boolean;
    metrics_enabled?: boolean;
    encoder_policy?: {
      mode?: "auto" | "cpu";
      quarantine_enabled?: boolean;
      quarantine_after_restarts?: number;
      quarantine_window_seconds?: number;
      quarantine_duration_seconds?: number;
      max_restarts_per_minute?: number;
    };
    media_auth?: {
      mode?: "signed_proxy" | "open";
      token_ttl_seconds?: number;
      renew_margin_seconds?: number;
    };
    preferred_ports?: StreamingPreferredPorts;
    mediamtx_version?: string;
    webrtc_ice_servers?: string[];
    webrtc_additional_hosts?: string[];
  };
};

type GenerateCameraLiveViewsRequest = {
  camera_id?: string | null;
  host_server_id?: string;
  replace_existing?: boolean;
};

export async function fetchStreamsHealth(signal?: AbortSignal): Promise<StreamsHealthResponse> {
  return requestJson<StreamsHealthResponse>("/api/streams/health", { signal });
}

function nonEmptyString(value: unknown): value is string {
  return typeof value === "string" && value.trim() !== "";
}

function validDestination(destination: StreamingDestinationStatus): boolean {
  if (!nonEmptyString(destination?.host_server_id) || !nonEmptyString(destination.desired_revision)) return false;
  const { application_state: state, application_reason: reason, applied_revision: applied } = destination;
  if (state === "applied" || state === "stopped") return reason === null && applied === destination.desired_revision;
  return (state === "pending" || state === "failed")
    && (applied === null || nonEmptyString(applied))
    && [null, "applying", "unconfirmed", "port_blocked", "engine_unavailable", "waiting_recovery", "apply_failed"].includes(reason);
}

async function requestEngineStatus(path: string, init: RequestInit): Promise<EngineStatusResponse> {
  const status = await requestJson<EngineStatusResponse>(path, init);
  if (!validDestination(status)
    || typeof status.running !== "boolean"
    || (status.application_state === "applied" && !status.running)
    || (status.application_state === "stopped" && status.running)
    || (status.can_write_settings !== undefined && typeof status.can_write_settings !== "boolean")
    || (status.pipeline_reconciliation_pending !== undefined && typeof status.pipeline_reconciliation_pending !== "boolean")
    || (status.remote_destinations !== undefined
      && (!Array.isArray(status.remote_destinations) || !status.remote_destinations.every(validDestination)))) {
    throw new Error("invalid_engine_status");
  }
  return status;
}

export async function fetchEngineStatus(signal?: AbortSignal): Promise<EngineStatusResponse> {
  return requestEngineStatus("/api/streams/engine/status", { signal });
}

export function applyEngineRevision(expectedRevision: string): Promise<EngineStatusResponse> {
  return requestEngineStatus("/api/streams/engine/apply", {
    method: "POST",
    headers: { "content-type": "application/json" },
    body: JSON.stringify({ expected_revision: expectedRevision }),
  });
}

export async function postEngineAction(action: EngineAction): Promise<EngineStatusResponse> {
  return requestEngineStatus(`/api/streams/engine/${action}`, { method: "POST" });
}

export async function postEngineDownload(): Promise<EngineStatusResponse> {
  return requestEngineStatus("/api/streams/engine/download", { method: "POST" });
}

export async function fetchStreamingSettings(signal?: AbortSignal): Promise<StreamingExtensionSettings> {
  return requestJson<StreamingExtensionSettings>("/api/streams/settings", { signal });
}

export async function patchStreamingSettings(patch: PatchStreamingSettingsRequest): Promise<StreamingExtensionSettings> {
  return requestJson<StreamingExtensionSettings>("/api/streams/settings", {
    method: "PATCH",
    headers: { "content-type": "application/json" },
    body: JSON.stringify(patch ?? {}),
  });
}

export function reconcileStreams(): Promise<void> {
  return requestVoid("/api/streams/reconcile", { method: "POST" });
}

export async function fetchTransmissions(signal?: AbortSignal): Promise<Transmission[]> {
  return requestJson<Transmission[]>("/api/streams/transmissions", { signal });
}

export async function fetchCameraLiveViews(signal?: AbortSignal): Promise<CameraLiveView[]> {
  return requestJson<CameraLiveView[]>("/api/streams/live-views", { signal });
}

export async function generateCameraLiveViews(
  payload: GenerateCameraLiveViewsRequest = {},
): Promise<CameraLiveViewGenerateResponse> {
  return requestJson<CameraLiveViewGenerateResponse>("/api/streams/camera-live-views/generate", {
    method: "POST",
    headers: { "content-type": "application/json" },
    body: JSON.stringify(payload),
  });
}

export async function updateCameraLiveView(liveViewId: string, payload: CameraLiveView): Promise<CameraLiveView> {
  return requestJson<CameraLiveView>(`/api/streams/camera-live-views/${encodeURIComponent(liveViewId)}`, {
    method: "PUT",
    headers: { "content-type": "application/json" },
    body: JSON.stringify(payload),
  });
}

export async function deleteCameraLiveView(liveViewId: string): Promise<void> {
  await requestVoid(`/api/streams/camera-live-views/${encodeURIComponent(liveViewId)}`, { method: "DELETE" });
}

export async function fetchStreamingQualityProfiles(signal?: AbortSignal): Promise<StreamingQualityProfilesResponse> {
  return requestJson<StreamingQualityProfilesResponse>("/api/streams/quality-profiles", { signal });
}

export async function createTransmission(payload: CreateTransmissionRequest): Promise<Transmission> {
  return requestJson<Transmission>("/api/streams/transmissions", {
    method: "POST",
    headers: { "content-type": "application/json" },
    body: JSON.stringify(payload),
  });
}

export async function updateTransmission(transmissionId: string, payload: Transmission): Promise<Transmission> {
  return requestJson<Transmission>(`/api/streams/transmissions/${encodeURIComponent(transmissionId)}`, {
    method: "PUT",
    headers: { "content-type": "application/json" },
    body: JSON.stringify(payload),
  });
}

export async function deleteTransmission(transmissionId: string): Promise<void> {
  await requestVoid(`/api/streams/transmissions/${encodeURIComponent(transmissionId)}`, { method: "DELETE" });
}

export async function fetchTransmissionUrls(transmissionId: string): Promise<TransmissionUrlsResponse> {
  return requestJson<TransmissionUrlsResponse>(`/api/streams/transmissions/${encodeURIComponent(transmissionId)}/urls`);
}

export async function applyTransmissionQualityProfiles(transmissionId: string): Promise<Transmission> {
  const payload = await requestJson<{ transmission: Transmission }>(
    `/api/streams/transmissions/${encodeURIComponent(transmissionId)}/quality-profiles/apply`,
    {
      method: "POST",
      headers: { "content-type": "application/json" },
      body: JSON.stringify({ mode: "replace_hls_profiles" }),
    },
  );
  return payload.transmission;
}

export async function applyTransmissionWebRtcCompanion(transmissionId: string): Promise<Transmission> {
  const payload = await requestJson<{ transmission: Transmission }>(
    `/api/streams/transmissions/${encodeURIComponent(transmissionId)}/webrtc/companion/apply`,
    { method: "POST" },
  );
  return payload.transmission;
}

export async function fetchStreamingOutputsRuntime(signal?: AbortSignal): Promise<StreamingOutputsRuntimeResponse> {
  return requestJson<StreamingOutputsRuntimeResponse>("/api/streams/runtime/outputs", { signal });
}

export async function fetchStreamingRuntimeHealth(signal?: AbortSignal): Promise<StreamingRuntimeHealthResponse> {
  return requestJson<StreamingRuntimeHealthResponse>("/api/streams/runtime/health", { signal });
}

export async function fetchStreamingRuntimePipelines(signal?: AbortSignal): Promise<StreamingRuntimePipelinesResponse> {
  return requestJson<StreamingRuntimePipelinesResponse>("/api/streams/runtime/pipelines", { signal });
}

export async function fetchStreamingRuntimeObservability(signal?: AbortSignal): Promise<StreamingRuntimeObservabilityResponse> {
  return requestJson<StreamingRuntimeObservabilityResponse>("/api/streams/runtime/observability", { signal });
}

export async function fetchStreamingRuntimeEncoders(signal?: AbortSignal): Promise<StreamingRuntimeEncodersResponse> {
  return requestJson<StreamingRuntimeEncodersResponse>("/api/streams/runtime/encoders", { signal });
}

export async function clearStreamingEncoderQuarantine(encoder?: string | null): Promise<StreamingRuntimeEncodersResponse> {
  const payload = await requestJson<{ encoders: StreamingRuntimeEncodersResponse }>("/api/streams/runtime/encoders/quarantine/clear", {
    method: "POST",
    headers: { "content-type": "application/json" },
    body: JSON.stringify({ encoder: encoder ?? null }),
  });
  return payload.encoders;
}

export async function fetchCameraIngestAuth(signal?: AbortSignal): Promise<StreamingCameraIngestAuthResponse> {
  return requestJson<StreamingCameraIngestAuthResponse>("/api/streams/runtime/camera-ingest/auth", { signal });
}

export async function revealCameraIngestAuth(): Promise<StreamingCameraIngestAuthResponse> {
  return requestJson<StreamingCameraIngestAuthResponse>("/api/streams/runtime/camera-ingest/auth/reveal", { method: "POST" });
}

export async function rotateCameraIngestAuth(): Promise<StreamingCameraIngestAuthResponse> {
  return requestJson<StreamingCameraIngestAuthResponse>("/api/streams/runtime/camera-ingest/auth/rotate", { method: "POST" });
}

export async function fetchStreamingRuntimeDiagnostics(signal?: AbortSignal): Promise<unknown> {
  return requestJson<unknown>("/api/streams/runtime/diagnostics", { signal });
}

export async function fetchStreamingDiagnosticSnapshot(signal?: AbortSignal): Promise<unknown> {
  return requestJson<unknown>("/api/streams/runtime/diagnostic-snapshot", { signal });
}

export async function fetchStreamingHlsProbe(
  transmissionId: string,
  outputId?: string,
  signal?: AbortSignal,
): Promise<StreamingHlsProbeResponse> {
  const query = outputId ? `?output_id=${encodeURIComponent(outputId)}` : "";
  return requestJson<StreamingHlsProbeResponse>(
    `/api/streams/transmissions/${encodeURIComponent(transmissionId)}/hls/probe${query}`,
    { signal },
  );
}

export async function fetchTransmissionDemand(transmissionId: string, signal?: AbortSignal): Promise<TransmissionDemandResponse> {
  return requestJson<TransmissionDemandResponse>(
    `/api/streams/transmissions/${encodeURIComponent(transmissionId)}/demand`,
    { signal },
  );
}

export async function fetchCamerasIndex(signal?: AbortSignal): Promise<CameraIndexResponse> {
  return requestJson<CameraIndexResponse>("/api/cameras/index", { signal });
}

export async function fetchProcessingServers(signal?: AbortSignal): Promise<ProcessingServer[]> {
  const payload = await requestJson<ProcessingServersListResponse>("/api/processing-servers", { signal });
  return Array.isArray(payload.servers) ? payload.servers : [];
}

export async function createPipelineFromTransmissionWizard(
  payload: StreamingWizardCreatePipelineRequest,
): Promise<StreamingWizardCreatePipelineResponse> {
  return requestJson<StreamingWizardCreatePipelineResponse>("/api/streams/wizard/create-pipeline", {
    method: "POST",
    headers: { "content-type": "application/json" },
    body: JSON.stringify(payload),
  });
}

function isCount(value: number): boolean {
  return Number.isSafeInteger(value) && value >= 0;
}

export async function fetchStreamingJsmpegStatus(signal?: AbortSignal): Promise<StreamingJsmpegStatusResponse> {
  const status = await requestJson<StreamingJsmpegStatusResponse>("/api/streams/jsmpeg/status", { signal });
  const sessions = status?.sessions_by_transmission;
  if (!sessions || typeof sessions !== "object" || Array.isArray(sessions)
    || !Object.values(sessions).every(isCount)
    || ![status.running_session_count, status.frames_encoded, status.bytes_sent].every(isCount)
    || !Array.isArray(status.warnings) || !status.warnings.every(warning => typeof warning === "string")
    || (status.last_error !== null && typeof status.last_error !== "string")) {
    throw new Error("invalid_jsmpeg_status");
  }
  return status;
}
