import type { HostApi } from "@toposync/plugin-api";

import type {
  AttentionCatalogResponse,
  AttentionCommand,
  AttentionDecisionsResponse,
  AttentionProfile,
  AttentionProfilesResponse,
  AttentionRouteBinding,
  AttentionStatusResponse,
  AttentionValidationResponse,
  OpticalPointBinding,
} from "./types";

export function supportsEventFocus(catalog: AttentionCatalogResponse | null): boolean {
  return ["return", "abandon", "adopt"].every(action =>
    catalog?.services?.[`cameras.panorama.${action}_optical_focus`] === true);
}

export class AttentionApiError extends Error {
  readonly status: number;
  readonly code: string;

  constructor(message: string, status: number, code = "") {
    super(message);
    this.name = "AttentionApiError";
    this.status = status;
    this.code = code;
  }
}

function isRecord(value: unknown): value is Record<string, unknown> {
  return Boolean(value) && typeof value === "object" && !Array.isArray(value);
}

function textValue(value: unknown): string {
  if (typeof value === "string") return value.trim();
  if (typeof value === "number" || typeof value === "boolean") return String(value);
  return "";
}

async function parseError(response: Response): Promise<AttentionApiError> {
  const fallback = `HTTP ${response.status}`;
  try {
    const payload = (await response.json()) as unknown;
    if (isRecord(payload)) {
      if (Array.isArray(payload.detail)) {
        const messages = payload.detail.flatMap((item) => {
          if (!isRecord(item)) return [];
          const location = Array.isArray(item.loc) ? item.loc.map(textValue).filter(Boolean).join(".") : "";
          const message = textValue(item.msg);
          return message ? [`${location ? `${location}: ` : ""}${message}`] : [];
        });
        if (messages.length) return new AttentionApiError(messages.join(" · "), response.status);
      }
      const detail = isRecord(payload.detail) ? payload.detail : payload;
      const code = textValue(detail.code ?? payload.code);
      const issueMessages = Array.isArray(detail.issues)
        ? detail.issues.flatMap((item) => {
            if (!isRecord(item)) return [];
            const message = textValue(item.message);
            const issueCode = textValue(item.code);
            return message ? [message] : issueCode ? [issueCode.replace(/_/g, " ")] : [];
          })
        : [];
      const message =
        textValue(detail.message) ||
        textValue(detail.detail) ||
        textValue(payload.detail) ||
        textValue(payload.message) ||
        issueMessages.slice(0, 3).join(" · ") ||
        code.replace(/_/g, " ") ||
        fallback;
      return new AttentionApiError(message, response.status, code);
    }
  } catch {
    // Fall through to the status-only error.
  }
  return new AttentionApiError(fallback, response.status);
}

async function requestJson<T>(api: HostApi, input: string, init?: RequestInit): Promise<T> {
  const response = await api.fetch(input, init);
  if (!response.ok) throw await parseError(response);
  return (await response.json()) as T;
}

export async function fetchAttentionCatalog(api: HostApi, signal?: AbortSignal): Promise<AttentionCatalogResponse> {
  const extensionCatalog = await requestJson<Partial<AttentionCatalogResponse>>(
    api,
    "/api/ptz-attention/catalog",
    { signal },
  );
  return {
    generated_at: Number(extensionCatalog.generated_at) || Date.now() / 1000,
    operator_id: textValue(extensionCatalog.operator_id) || "ptz_attention.request",
    modes: Array.isArray(extensionCatalog.modes) ? extensionCatalog.modes : [],
    states: Array.isArray(extensionCatalog.states) ? extensionCatalog.states : [],
    event_types: Array.isArray(extensionCatalog.event_types) ? extensionCatalog.event_types : [],
    cameras: Array.isArray(extensionCatalog.cameras) ? extensionCatalog.cameras : [],
    bindings: Array.isArray(extensionCatalog.bindings) ? extensionCatalog.bindings : [],
    permissions: isRecord(extensionCatalog.permissions)
      ? {
          configure: extensionCatalog.permissions.configure === true,
          control: extensionCatalog.permissions.control === true,
        }
      : { configure: false, control: false },
    services: isRecord(extensionCatalog.services) ? extensionCatalog.services as Record<string, boolean> : {},
    partial_errors: Array.isArray(extensionCatalog.partial_errors) ? extensionCatalog.partial_errors : [],
  };
}

export async function fetchAttentionProfiles(api: HostApi, signal?: AbortSignal): Promise<AttentionProfilesResponse> {
  return requestJson<AttentionProfilesResponse>(api, "/api/ptz-attention/profiles", { signal });
}

type RoutePoint = { id: string; revision: number };
type RouteCatalog = {
  running: boolean;
  recovery_required: boolean;
  points: Array<RoutePoint & { name: string }>;
  zoom_sources?: Array<{ id: string; name: string }>;
  routes: Array<{
    id: string;
    revision: number;
    home: RoutePoint;
    sector: RoutePoint;
    status: string;
    zoom_source_id?: string;
    zoom_gain_confirmed?: boolean;
  }>;
};
export type AttentionRouteOption = { binding: AttentionRouteBinding; home: string; sector: string; zoom: string };

type OpticalPointDescription = OpticalPointBinding & {
  camera_id: string;
  source_id: string;
  home_name?: string;
  recovery_required: boolean;
  areas: Array<{ id: string; name: string }>;
  qualified: boolean;
  reason?: string;
};
export type OpticalPointOption = {
  binding: OpticalPointBinding;
  home: string;
  areas: string[];
  qualified: boolean;
  reason: string;
};

export async function fetchOpticalPoints(api: HostApi, cameraId: string, sourceId: string, signal: AbortSignal) {
  const catalog = await requestJson<{
    running: boolean; recovery_required: boolean; bindings: OpticalPointDescription[];
  }>(api,
    `/api/cameras/cameras/${encodeURIComponent(cameraId)}/sources/${encodeURIComponent(sourceId)}/optical-points`,
    { signal });
  const options: OpticalPointOption[] = [];
  if (catalog.recovery_required !== false) return { state: "recovery", options } as const;
  if (catalog.running !== false) return { state: "running", options } as const;
  // Retain only the versioned identity. Geometry and camera authorization stay in Cameras.
  const named = (value: unknown) => typeof value === "string" && Boolean(value.trim());
  for (const entry of catalog.bindings) {
    const { binding_id, revision, zoom_source_id, areas, qualified } = entry;
    if (entry.camera_id !== cameraId || entry.source_id !== sourceId || entry.recovery_required !== false ||
        !named(binding_id) || !Number.isSafeInteger(revision) || revision < 1 ||
        !named(zoom_source_id) || zoom_source_id === sourceId ||
        !Array.isArray(areas) || !areas.length || areas.some(area => !named(area.id)) ||
        typeof qualified !== "boolean") continue;
    options.push({
      binding: { binding_id, revision, zoom_source_id }, home: textValue(entry.home_name) || binding_id,
      areas: areas.map(area => textValue(area.name) || area.id), qualified, reason: textValue(entry.reason),
    });
  }
  return { state: options.length ? "ready" : "empty", options } as const;
}

export async function fetchAttentionRoutes(api: HostApi, cameraId: string, jobId: string, signal: AbortSignal) {
  const catalog = await requestJson<RouteCatalog>(api,
    `/api/cameras/cameras/${encodeURIComponent(cameraId)}/panorama/${encodeURIComponent(jobId)}/attention-routes`,
    { signal });
  // Trial evidence stays in Cameras. Bind only an approved revision and its current optical pair.
  const options: AttentionRouteOption[] = [];
  if (catalog.recovery_required !== false) return { state: "recovery", options } as const;
  if (catalog.running !== false) return { state: "running", options } as const;
  const point = (ref: RoutePoint) => catalog.points.find(item => item.id === ref.id && item.revision === ref.revision);
  for (const route of catalog.routes) {
    if (route.status !== "approved" || route.zoom_gain_confirmed !== true ||
        typeof route.id !== "string" || !/^\S{1,200}$/.test(route.id) ||
        !Number.isSafeInteger(route.revision) || route.revision < 1) continue;
    const home = point(route.home);
    const sector = point(route.sector);
    const zoom = catalog.zoom_sources?.find(source => source.id === route.zoom_source_id);
    if (!home || !sector || home.id === sector.id || !zoom) continue;
    options.push({
      binding: { job_id: jobId, route_id: route.id, route_revision: route.revision },
      home: home.name || home.id, sector: sector.name || sector.id, zoom: zoom.name || zoom.id,
    });
  }
  return { state: options.length ? "ready" : "empty", options } as const;
}

export async function createAttentionProfile(api: HostApi, profile: AttentionProfile): Promise<AttentionProfile> {
  return requestJson<AttentionProfile>(api, "/api/ptz-attention/profiles", {
    method: "POST",
    headers: { "content-type": "application/json" },
    body: JSON.stringify(profile),
  });
}

export async function updateAttentionProfile(api: HostApi, profile: AttentionProfile): Promise<AttentionProfile> {
  return requestJson<AttentionProfile>(api, `/api/ptz-attention/profiles/${encodeURIComponent(profile.id)}`, {
    method: "PUT",
    headers: { "content-type": "application/json" },
    body: JSON.stringify(profile),
  });
}

export async function deleteAttentionProfile(api: HostApi, profileId: string): Promise<void> {
  const response = await api.fetch(`/api/ptz-attention/profiles/${encodeURIComponent(profileId)}`, {
    method: "DELETE",
  });
  if (!response.ok) throw await parseError(response);
}

export async function validateAttentionProfile(
  api: HostApi,
  profile: AttentionProfile,
  signal?: AbortSignal,
): Promise<AttentionValidationResponse> {
  return requestJson<AttentionValidationResponse>(api, "/api/ptz-attention/profiles/validate", {
    method: "POST",
    headers: { "content-type": "application/json" },
    body: JSON.stringify(profile),
    signal,
  });
}

export async function validateStoredAttentionProfile(
  api: HostApi,
  profileId: string,
  signal?: AbortSignal,
): Promise<AttentionValidationResponse> {
  return requestJson<AttentionValidationResponse>(
    api,
    `/api/ptz-attention/profiles/${encodeURIComponent(profileId)}/validate`,
    { method: "POST", signal },
  );
}

export async function fetchAttentionStatus(api: HostApi, signal?: AbortSignal): Promise<AttentionStatusResponse> {
  return requestJson<AttentionStatusResponse>(api, "/api/ptz-attention/status", { signal });
}

export async function fetchAttentionDecisions(
  api: HostApi,
  profileId: string,
  signal?: AbortSignal,
  before?: number,
): Promise<AttentionDecisionsResponse> {
  const params = new URLSearchParams({ profile_id: profileId, limit: "40" });
  if (Number.isFinite(before)) params.set("before", String(before));
  return requestJson<AttentionDecisionsResponse>(api, `/api/ptz-attention/decisions?${params.toString()}`, { signal });
}

export async function commandAttentionProfile(
  api: HostApi,
  profileId: string,
  command: AttentionCommand,
): Promise<{ ok: boolean }> {
  return requestJson<{ ok: boolean }>(api, `/api/ptz-attention/${command}`, {
    method: "POST",
    headers: { "content-type": "application/json" },
    body: JSON.stringify({ profile_id: profileId }),
  });
}
