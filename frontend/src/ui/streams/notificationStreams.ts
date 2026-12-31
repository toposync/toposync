import type { Notification } from "@toposync/plugin-api";
import type { StreamingCameraLiveView } from "../../util/api";

function record(value: unknown): Record<string, unknown> {
  return value && typeof value === "object" && !Array.isArray(value) ? value as Record<string, unknown> : {};
}

function id(value: unknown): string {
  return typeof value === "string" ? value.trim() : "";
}

// A permission scope, a pipeline name or a stream correlation key doesn't establish a camera origin.
export function notificationSources(notification: Notification): Map<string, Set<string>> {
  const sources = new Map<string, Set<string>>();
  const add = (camera: unknown, source?: unknown) => {
    const cameraId = id(camera);
    if (!cameraId) return;
    const variants = sources.get(cameraId) ?? new Set<string>();
    if (id(source)) variants.add(id(source));
    sources.set(cameraId, variants);
  };
  const payload = record(notification.payload);
  const data = record(payload.data);
  const descriptor = record(data.source);
  const device = descriptor.kind === "camera" ? id(descriptor.device_id) : "";
  const cameras = new Set([id(data.camera_id), id(payload.camera_id), device].filter(Boolean));
  if (cameras.size === 1 && !data.camera_inferred && !payload.camera_inferred) {
    add([...cameras][0], id(descriptor.source_id) || id(data.camera_source_id) || id(payload.camera_source_id) || id(data.source_id));
  }
  const occurrence = record(data.occurrence);
  for (const activity of [record(data.entity_activity), occurrence]) {
    for (const pairs of [activity.active_origins, activity.origins]) {
      if (!Array.isArray(pairs)) continue;
      for (const pair of pairs) if (Array.isArray(pair) && pair.length === 2) add(pair[0], pair[1]);
    }
  }
  for (const evidence of Object.values(record(occurrence.evidence))) {
    const sample = record(evidence);
    if (!sample.camera_inferred) add(sample.camera_id, sample.source_id);
  }
  for (const images of Object.values(record(payload.stored_images))) {
    if (!Array.isArray(images)) continue;
    for (const image of images) {
      const sample = record(image);
      if (!sample.camera_inferred) add(sample.camera_id, sample.camera_source_id ?? sample.source_id);
    }
  }
  return sources;
}

export function notificationStreams(
  sources: ReadonlyMap<string, ReadonlySet<string>>,
  catalog: StreamingCameraLiveView[],
  single: boolean,
) {
  const views: StreamingCameraLiveView[] = [];
  const variants: Record<string, string> = {};
  for (const [cameraId, sourceIds] of sources) {
    for (const view of catalog) {
      if (view.enabled === false || view.owner_kind === "pipeline_output" || view.camera_id !== cameraId) continue;
      const variant = view.variants.find(item => item.enabled !== false && sourceIds.has(id(item.camera_source_id)));
      if (sourceIds.size && !variant) continue;
      views.push(view);
      variants[view.id] = variant?.id ?? "";
      if (single) return { views, variants };
    }
  }
  return { views, variants };
}
