import React, { useCallback, useEffect, useRef, useState } from "react";
import type { BoundsXZ, HostI18n, Notification2DPin } from "@toposync/plugin-api";

type SpatialFrame = {
  mode: "initial" | "all" | "manual" | "occurrence" | "control";
  bounds?: BoundsXZ;
};

export function pinTrails(pin: Notification2DPin) {
  return pin.trails ?? (pin.trail ? [pin.trail] : []);
}

export function pinBounds(pin: Notification2DPin | null | undefined): BoundsXZ | null {
  if (!pin || !Number.isFinite(pin.x) || !Number.isFinite(pin.z)) return null;
  const bounds = { minX: pin.x, maxX: pin.x, minZ: pin.z, maxZ: pin.z };
  for (const trail of pinTrails(pin)) {
    for (const { x, z } of trail) {
      if (!Number.isFinite(x) || !Number.isFinite(z)) continue;
      bounds.minX = Math.min(bounds.minX, x);
      bounds.maxX = Math.max(bounds.maxX, x);
      bounds.minZ = Math.min(bounds.minZ, z);
      bounds.maxZ = Math.max(bounds.maxZ, z);
    }
  }
  return bounds;
}

// Both projection modes share the same selection rules. A changing reading or a
// late projection must never reclaim the camera after the user has navigated.
export function useSpatialFraming(
  i18n: HostI18n,
  compositionId: string,
  initial: BoundsXZ | undefined,
  notificationId: string | undefined,
  evidence: BoundsXZ | null | undefined,
  autoFrameNotification?: boolean,
) {
  // Older hosts provide an overlay but no request to move the camera.
  const automaticNotificationId = autoFrameNotification ? notificationId : undefined;
  const [frame, setFrame] = useState<SpatialFrame>({ mode: "initial", bounds: initial });
  const frameRef = useRef(frame);
  const waitingForEvidence = useRef(Boolean(automaticNotificationId));
  const choose = useCallback((next: SpatialFrame) => {
    waitingForEvidence.current = false;
    frameRef.current = next;
    setFrame(next);
  }, []);
  const interact = useCallback(() => {
    if (frameRef.current.mode !== "manual") choose({ mode: "manual" });
  }, [choose]);

  // The pin can be a single point, so include space for its icon.
  const occurrence = evidence && evidence.minX <= evidence.maxX && evidence.minZ <= evidence.maxZ
    && [evidence.minX, evidence.maxX, evidence.minZ, evidence.maxZ].every(Number.isFinite) ? {
    minX: evidence.minX - 0.8, maxX: evidence.maxX + 0.8,
    minZ: evidence.minZ - 0.8, maxZ: evidence.maxZ + 0.8,
  } : undefined;
  const selection = useRef({ compositionId, initial, automaticNotificationId });
  useEffect(() => {
    const previous = selection.current;
    selection.current = { compositionId, initial, automaticNotificationId };
    const compositionChanged = previous.compositionId !== compositionId;
    const requestChanged = previous.automaticNotificationId !== automaticNotificationId;
    const areaChanged = previous.initial?.minX !== initial?.minX || previous.initial?.minZ !== initial?.minZ
      || previous.initial?.maxX !== initial?.maxX || previous.initial?.maxZ !== initial?.maxZ;
    // Losing the request cancels pending evidence without undoing a pan or Show all.
    if (compositionChanged || requestChanged) waitingForEvidence.current = Boolean(automaticNotificationId);
    if (waitingForEvidence.current && occurrence) {
      choose({ mode: "occurrence", bounds: occurrence });
      return;
    }
    const mode = frameRef.current.mode;
    const closedOccurrence = mode === "occurrence" && !notificationId;
    const resetArea = areaChanged && mode !== "occurrence" && (previous.initial || mode !== "manual");
    if (compositionChanged || (requestChanged && automaticNotificationId) || closedOccurrence || resetArea) {
      frameRef.current = { mode: "initial", bounds: initial };
      setFrame(frameRef.current);
    }
  }, [compositionId, initial, notificationId, automaticNotificationId, occurrence, choose]);

  const frameControl = useCallback((points: ReadonlyArray<{ x: number; z: number }>) => {
    if (!points.length) return;
    const x = points.map(point => point.x);
    const z = points.map(point => point.z);
    choose({ mode: "control", bounds: {
      minX: Math.min(...x) - 0.8, maxX: Math.max(...x) + 0.8,
      minZ: Math.min(...z) - 0.8, maxZ: Math.max(...z) + 0.8,
    } });
  }, [choose]);
  const showAll = initial && frame.mode === "initial";
  const controls = <>
    <button type="button" className="button viewportRecenter"
      onClick={() => choose(showAll ? { mode: "all" } : { mode: "initial", bounds: initial })}>
      {i18n.t(!initial ? "core.map.recenter" : showAll ? "core.ui.initial_view.show_all" : "core.ui.initial_view.return")}
    </button>
    {occurrence && <button type="button" className="notificationFrameButton"
      onClick={() => choose({ mode: "occurrence", bounds: occurrence })}>
      {i18n.t("core.ui.notifications.frame_selection")}
    </button>}
  </>;
  return { frame, frameRef, interact, controls, frameControl, hasLocation: Boolean(occurrence) };
}

export function SpatialProjectionStatus({ count, i18n }: { count: number; i18n: HostI18n }) {
  const label = i18n.t("ext.spatial_video.saved_count", { count });
  return <>
    <style>{`
      @keyframes spatialVideoMarkerSpin { to { transform: rotate(360deg); } }
      .spatialProjectionStatus {
        position: absolute;
        bottom: calc(12px + env(safe-area-inset-bottom));
        left: max(12px, env(safe-area-inset-left));
        z-index: 4;
        padding: 6px 10px;
        background: var(--color-surface-solid);
        color: var(--color-text-primary);
        border-radius: 8px;
        pointer-events: none;
      }
      .spatialProjectionStatus .compactCount { display: none; }
      @media (max-width: 540px) {
        .spatialProjectionStatus .fullCount { display: none; }
        .spatialProjectionStatus .compactCount { display: inline; }
      }
    `}</style>
    {count > 0 && <span role="status" aria-label={label} data-testid="panorama-ground-status"
      className="spatialProjectionStatus">
      <span className="fullCount">{label}</span>
      <span className="compactCount" aria-hidden="true"><i className="fa-solid fa-panorama" /> {count}</span>
    </span>}
  </>;
}
