import { requestJson, resolveToposyncUrl } from "@toposync/plugin-api";
import { appendNotificationSelection, type NotificationSelection, type PipelineTelemetryImageMarker } from "./api";

export type Capture = PipelineTelemetryImageMarker & {
  image_width?: number | null;
  image_height?: number | null;
  group_id?: string;
  camera_id?: string | null;
  camera_name?: string | null;
  camera_inferred?: boolean;
  notification_id?: string | null;
  world?: { x: number; z: number; composition_id: string } | null;
};

export type CaptureGroup = {
  id: string;
  count: number;
  markers: Capture[];
};

export type CapturePage = {
  total: number;
  group_count: number;
  markers: Capture[];
  groups: CaptureGroup[];
  bins: number[];
  next_cursor: string | null;
  partial: boolean;
  matched_notifications?: boolean;
  earliest_ts: number | null;
};

export type CaptureQuery = {
  mode?: "items" | "groups" | "bins" | "spatial" | "cameras";
  createdAfter?: number;
  createdBefore?: number;
  pipelineNames?: readonly string[];
  cameraIds?: readonly string[];
  groupIds?: readonly string[];
  includeInferred?: boolean;
  linkedOnly?: boolean;
  notificationFilter?: Pick<NotificationSelection, "priorities" | "types" | "query" | "dataFilter">;
  notificationId?: string;
  bins?: number;
  limit?: number;
  cursor?: string | null;
  signal?: AbortSignal;
};

export async function listCaptures(options: CaptureQuery): Promise<CapturePage> {
  const params = new URLSearchParams({ mode: options.mode ?? "items" });
  if (options.createdAfter != null) params.set("created_after", String(options.createdAfter));
  if (options.createdBefore != null) params.set("created_before", String(options.createdBefore));
  if (options.limit != null) params.set("limit", String(options.limit));
  if (options.bins != null) params.set("bins", String(options.bins));
  if (options.cursor) params.set("cursor", options.cursor);
  if (options.includeInferred) params.set("include_inferred", "true");
  if (options.notificationId != null) {
    if (!options.notificationId.trim()) throw new Error("Missing notification identifier");
    params.set("notification_id", options.notificationId);
  }
  if (options.notificationFilter && !options.notificationId) {
    params.set("match_notifications", "true");
    params.set("linked_only", "true");
    appendNotificationSelection(params, options.notificationFilter);
  }
  if (options.linkedOnly) params.set("linked_only", "true");
  for (const name of options.pipelineNames ?? []) params.append("pipeline_name", name);
  for (const id of options.cameraIds ?? []) params.append("camera_id", id);
  for (const id of options.groupIds ?? []) params.append("group_id", id);
  const page = await requestJson<CapturePage>(`/api/pipelines/telemetry/all/captures?${params}`,
    { signal: options.signal, cache: "no-store" }, "Capture history unavailable");
  if (options.notificationFilter && !options.notificationId && page?.matched_notifications !== true) {
    throw new Error("Capture history did not apply notification filters");
  }
  if (!Array.isArray(page?.markers) || !Array.isArray(page.groups) || !Array.isArray(page.bins) ||
    !Number.isFinite(page.total) || !Number.isFinite(page.group_count) ||
    page.groups.some(group => !Array.isArray(group.markers))) throw new Error("Invalid capture page");
  if (options.notificationId != null) {
    // Older servers may silently ignore unknown query parameters.
    const unrelated = (item: Capture) => item.notification_id !== options.notificationId;
    if (page.markers.some(unrelated) || page.groups.some(group => group.markers.some(unrelated))) {
      throw new Error("Unexpected notification in capture history");
    }
  }
  return page;
}

export function captureFileUrl(capture: Capture): string {
  const parts = (capture.rel_path || "").split("/");
  if (parts.some(part => !part || part === "." || part === ".." || part.includes("\\"))) return "";
  return resolveToposyncUrl("/files/" + parts.map(encodeURIComponent).join("/"));
}

export function captureId(capture: Capture): string {
  return capture.rel_path;
}

export function captureEventCode(capture: Capture): string {
  const raw = (capture.event_code || capture.event_id || capture.tracking_id || "").trim();
  if (!/^trk[:_]/.test(raw)) return raw;
  return raw.split(raw[3]).filter(Boolean).at(-1) || raw;
}
