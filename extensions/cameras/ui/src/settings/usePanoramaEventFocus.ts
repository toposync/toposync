import { useEffect, useState } from "react";
import { requestJson } from "@toposync/plugin-api";
import type { CameraSourcePanoramaArtifact } from "../types";
import { wrapPanoramaCoordinate, type PanoramaPoint } from "./panoramaCrop";

// Only the authorized, current session may place a marker. A rejected or
// superseded event can still be the newest item in decision history.
type EventFocus = {
  event_key: string;
  event_id: string;
  subject_id: string;
  camera_id: string;
  source_id: string;
  source_artifact_id: string;
  source_artifact_revision: number;
  geometry_digest: string;
  panorama_point: PanoramaPoint;
  last_confirmed_at: number;
  stale: boolean;
};

type AttentionStatus = {
  generated_at: number;
  devices: Array<{
    active_event_key: string;
    state: string;
    paused: boolean;
    event_focus?: EventFocus | null;
  }>;
};

function samePanorama(focus: EventFocus, artifact: CameraSourcePanoramaArtifact) {
  return focus.camera_id === artifact.camera_id && focus.source_id === artifact.source_id &&
    focus.source_artifact_id === artifact.id && focus.source_artifact_revision === artifact.revision &&
    focus.geometry_digest === artifact.geometry_digest;
}

function currentFocus(status: AttentionStatus, artifact: CameraSourcePanoramaArtifact) {
  const matches = status.devices.filter(device => {
    const focus = device.event_focus;
    return !device.paused && device.state !== "MANUAL_OVERRIDE" && focus?.event_key &&
      focus.event_key === device.active_event_key && samePanorama(focus, artifact);
  });
  const focus = matches.length === 1 ? matches[0].event_focus : null;
  const point = focus?.panorama_point;
  if (!point || !focus || typeof focus.event_id !== "string" || !focus.event_id ||
    typeof focus.subject_id !== "string" || !focus.subject_id || typeof focus.stale !== "boolean" ||
    !Number.isFinite(focus.last_confirmed_at) || focus.last_confirmed_at <= 0 ||
    !Number.isFinite(point.x) || point.x < 0 || point.x > 1 ||
    !Number.isFinite(point.y) || point.y < 0 || point.y > 1) return null;
  return { ...focus, u: wrapPanoramaCoordinate(point.x), v: point.y };
}

export function usePanoramaEventFocus(artifact: CameraSourcePanoramaArtifact, enabled: boolean) {
  const [focus, setFocus] = useState<ReturnType<typeof currentFocus>>(null);
  const { id, camera_id, source_id, geometry_digest, revision } = artifact;
  const active = enabled && !artifact.stale && artifact.projection === "equirectangular" && Boolean(geometry_digest);
  useEffect(() => {
    setFocus(null);
    if (!active) return;
    let cancelled = false;
    let timer: number;
    let controller: AbortController;
    let latest = 0;
    async function refresh() {
      controller = new AbortController();
      const timeout = window.setTimeout(() => controller.abort(), 6000);
      try {
        const status = await requestJson<AttentionStatus>("/api/ptz-attention/status", {
          signal: controller.signal, cache: "no-store",
        });
        if (cancelled || controller.signal.aborted) return;
        if (!Number.isFinite(status.generated_at) || Date.now() / 1000 - status.generated_at > 10) {
          setFocus(null);
        } else if (status.generated_at >= latest) {
          latest = status.generated_at;
          setFocus(currentFocus(status, artifact));
        }
      } catch (error) {
        if (cancelled) return;
        setFocus(null);
        if ([401, 403, 404].includes((error as { status?: number })?.status ?? 0)) return;
      } finally {
        window.clearTimeout(timeout);
      }
      if (!cancelled) timer = window.setTimeout(refresh, 2500);
    }
    void refresh();
    return () => {
      cancelled = true;
      controller.abort();
      window.clearTimeout(timer);
    };
  }, [active, camera_id, source_id, id, revision, geometry_digest]);
  return active && focus && samePanorama(focus, artifact) ? focus : null;
}
