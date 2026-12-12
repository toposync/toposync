import type { LiveViewFrame } from "@toposync/plugin-api";
import type { CameraConfig, CameraSourceConfig, RtspProbeStatus } from "../types";
import {
  fetchCameraLiveViews,
  fetchStreamPublications,
  fetchVideoEngineStatus,
  reconcileStreamPublications,
  startVideoEngine,
  updateCameraSourcePublication,
  type CameraLiveView,
} from "../api/camerasApi";

export function videoAddressValid(address: string): boolean {
  try {
    const url = new URL(address);
    return Boolean(url.hostname && /^rtsps?:$/.test(url.protocol) && !/\s/.test(address));
  } catch {
    return false;
  }
}

export function safeVideoAddress(address: string): string {
  try {
    const parsed = new URL(address);
    return parsed.protocol + "//" + parsed.host;
  } catch {
    return "";
  }
}

export function savedVideoMatches(camera: CameraConfig, source: CameraSourceConfig, saved?: CameraConfig): boolean {
  return saved?.id === camera.id && saved.enabled === camera.enabled &&
    JSON.stringify(saved.onvif) === JSON.stringify(camera.onvif) &&
    JSON.stringify(saved.sources.find(item => item.id === source.id)) === JSON.stringify(source);
}

function publishedInputs(cameras: CameraConfig[]) {
  return cameras.flatMap(camera => camera.sources
    .filter(source => source.kind === "video" && source.enabled && source.ingest.mode !== "direct")
    .map(source => [camera.id, camera.enabled, camera.onvif, source]));
}

// Join Strict Mode remounts and all saved sources into a single write. Never run on draft changes.
const publicationSaves = new WeakMap<object, { revision: number; pending: Promise<void> }>();

export function reconcileSavedVideos(
  settings: Record<string, unknown>, revision: number, previous: CameraConfig[] | null, saved: CameraConfig[],
): Promise<void> {
  if (!revision) return Promise.resolve();
  const cached = publicationSaves.get(settings);
  if (cached?.revision === revision) return cached.pending;
  const changed = JSON.stringify(publishedInputs(previous ?? [])) !== JSON.stringify(publishedInputs(saved));
  const pending = changed ? reconcileStreamPublications(AbortSignal.timeout(30000)) : Promise.resolve();
  publicationSaves.set(settings, { revision, pending });
  return pending;
}

export function matchingLiveView(views: CameraLiveView[], cameraId: string, sourceId: string): string | undefined {
  return views.find(view => view.owner_kind === "camera_source" && view.enabled !== false &&
    view.camera_id === cameraId && view.variants.some(variant =>
      variant.id && variant.enabled !== false && variant.camera_source_id === sourceId))?.id;
}

export function videoFailure(error: unknown, fallback: "service" | "access" | "network" | "connection" = "service") {
  const status = (error as { status?: number })?.status;
  const message = error instanceof Error ? error.message : "";
  if (status === 401 || status === 403) return "permission";
  if (status === 409 || /port.*(busy|conflict|in use)/i.test(message)) return "port";
  if (/unauthori[sz]ed|401|notauthorized|forbidden|authentication/i.test(message)) return "access";
  if (/timeout|timed out/i.test(message) || (error as Error)?.name === "TimeoutError") return "slow";
  return fallback;
}

export function probeOutcome(status: RtspProbeStatus) {
  if (status === "ok") return "reachable";
  if (status === "unauthorized") return "access";
  if (status === "timeout") return "slow";
  return "connection";
}

export type VideoStage = "inspect" | "direct" | "enable" | "disabled" | "missing" | "connecting" | "photo" | "reachable"
  | "active" | "stale" | ReturnType<typeof videoFailure>;
export type VideoAction = "check" | "start" | "publish" | "retry";
export type VideoResult = { stage: VideoStage; liveViewId?: string };

export async function prepareVideo(
  cameraId: string, source: CameraSourceConfig, action: VideoAction, signal: AbortSignal,
): Promise<VideoResult> {
  if (source.ingest.mode === "direct") return { stage: "direct" };
  const isLocal = source.ingest.mode === "centralized" && source.ingest.host_server_id === "local";
  const publication = async () => (await fetchStreamPublications(cameraId, signal)).find(item =>
    item.owner_kind === "camera_source" && item.camera_id === cameraId && item.camera_source_id === source.id);
  const view = async () => matchingLiveView(await fetchCameraLiveViews(signal), cameraId, source.id);
  let current = await publication();
  if (current?.enabled === false && action !== "publish") return { stage: "disabled" };
  let liveViewId = await view();
  // A missing response is not proof of a failed write. Re-read before offering another attempt.
  if ((current?.enabled === false && action === "publish") || (!liveViewId && action === "retry")) {
    let failure: unknown;
    try {
      if (current?.enabled === false) {
        await updateCameraSourcePublication(cameraId, source.id, { enabled: true }, signal);
      } else {
        await reconcileStreamPublications(signal);
      }
    } catch (error) {
      failure = error;
    }
    current = await publication();
    liveViewId = await view();
    if (failure && (!liveViewId || current?.enabled === false)) throw failure;
  }
  if (current?.enabled === false) return { stage: "disabled" };
  if (!liveViewId) return { stage: "missing" };
  if (isLocal) {
    let engine = await fetchVideoEngineStatus(signal);
    if (!engine.running && action === "start") {
      let failure: unknown;
      try {
        await startVideoEngine(signal);
      } catch (error) {
        failure = error;
      }
      engine = await fetchVideoEngineStatus(signal);
      if (!engine.running && engine.port_blocking_errors?.length) return { stage: "port" };
      if (!engine.running && failure) throw failure;
      if (!engine.running) return { stage: "service" };
    }
    if (!engine.running) return { stage: "enable" };
  }
  return { stage: "connecting", liveViewId };
}

export function presentedVideo(cameraId: string, sourceId: string) {
  let previous: Pick<LiveViewFrame, "epoch" | "sequence" | "mediaTime" | "presentedAt"> | null = null;
  let advancedAt = -Infinity;
  return {
    accept(frame: LiveViewFrame | null, now: number) {
      if (!frame || frame.cameraId !== cameraId || frame.sourceId !== sourceId ||
        frame.width <= 0 || frame.height <= 0 || !(now - frame.presentedAt >= 0 && now - frame.presentedAt < 5000)) {
        previous = null;
        advancedAt = -Infinity;
        return;
      }
      if (previous && previous.epoch === frame.epoch && frame.sequence > previous.sequence &&
        frame.mediaTime > previous.mediaTime && frame.presentedAt > previous.presentedAt &&
        frame.presentedAt - previous.presentedAt < 5000) {
        advancedAt = frame.presentedAt;
      } else if (previous && frame.epoch !== previous.epoch) {
        advancedAt = -Infinity;
      }
      previous = frame;
    },
    recent: (now: number) => now - advancedAt < 5000,
  };
}
