import React, { useLayoutEffect, useMemo, useRef, useState } from "react";
import { createPortal } from "react-dom";
import { activateModalFocus, type HostI18n, type Main2DMarker, type RenderViewContext } from "@toposync/plugin-api";

import { clusterMain2DMarkers, type Main2DMarkerStage } from "../../../../frontend/shared/main2d/markers";
import type { MarkerVideoStatus } from "./markers";

type Props = Pick<RenderViewContext, "compositionId" | "elements" | "elementTypesById" | "onElementActivated"> & {
  i18n: HostI18n;
  markers: { elementId: string; marker: Main2DMarker }[];
  statuses: ReadonlyMap<string, MarkerVideoStatus>;
  project: (marker: Main2DMarker, elementId: string) => { x: number; y: number } | null;
  width: number;
  height: number;
  perspective?: boolean;
  frameControl: (points: ReadonlyArray<{ x: number; z: number }>) => void;
  cameraSources?: RenderViewContext["notificationCameraSources"];
};

const size = 44;
const fallbackIcon = { "--fa": '"\\f192"' } as React.CSSProperties;
const transform = { x: 0, y: 0, scale: 1 };

function ControlDialog({ title, closeLabel, close, children }: {
  title: string; closeLabel: string; close: () => void; children: React.ReactNode;
}) {
  const panel = useRef<HTMLDivElement>(null);
  const pointer = useRef<{ x: number; y: number } | null>(null);
  const checkDrag = (event: React.PointerEvent) => {
    const start = pointer.current;
    if (start && Math.hypot(event.clientX - start.x, event.clientY - start.y) > 6) pointer.current = null;
  };
  useLayoutEffect(() => {
    if (panel.current && typeof activateModalFocus === "function") return activateModalFocus(panel.current, close);
  }, [close]);
  return createPortal(<div className="modalBackdrop" role="presentation"
    onPointerDownCapture={event => { pointer.current = event.isPrimary ? { x: event.clientX, y: event.clientY } : null; }}
    onPointerMoveCapture={checkDrag} onPointerUpCapture={checkDrag}
    onPointerCancelCapture={() => { pointer.current = null; }}
    onKeyDownCapture={event => { if (event.repeat && event.key === "Enter") event.preventDefault(); }}
    onClickCapture={event => {
      if (event.detail && (!pointer.current || event.detail > 1)) event.stopPropagation();
      pointer.current = null;
    }}
    onClick={event => { if (event.target === event.currentTarget) close(); }}>
    <div ref={panel} className="modalPanel" tabIndex={-1} role="dialog" aria-modal="true" aria-label={title}
      style={{ width: "min(420px, calc(100vw - 28px))", background: "var(--color-surface-solid)" }}>
      <div className="modalHeader">
        <div className="modalTitle">{title}</div>
        <button type="button" className="iconButton" aria-label={closeLabel} onClick={close}>
          <i className="fa-solid fa-xmark" aria-hidden="true" />
        </button>
      </div>
      <div className="modalBody"><div className="main2dClusterList">{children}</div></div>
    </div>
  </div>, document.body);
}

export function useSpatialControls({
  compositionId, elements, elementTypesById, onElementActivated, i18n, markers, statuses, project, width, height, perspective, frameControl, cameraSources,
}: Props) {
  const { t } = i18n.useI18n();
  const [selection, setSelection] = useState<{ space: string; ids: string[] } | null>(null);
  const pendingFocus = useRef<{ id: string; before: typeof project }>();
  const triggers = useRef(new Map<string, HTMLButtonElement>());
  const close = React.useCallback(() => setSelection(null), []);
  const controls = useMemo(() => {
    const projected: Main2DMarkerStage[] = [];
    const byId = new Map<string, Main2DMarker>();
    for (const { marker, elementId } of markers) {
      byId.set(elementId, marker);
      const p = project(marker, elementId);
      if (!p || !(p.x >= 0 && p.x < width && p.y >= 0 && p.y < height)) continue;
      // Keep the touch target above the bottom controls (12px inset,
      // a 44px button and a 4px gap). Cluster *after* adjusting the edges.
      const bottom = p.x >= width - 188 || p.x < 100 ? 12 + size + 4 : 0;
      projected.push({ ...marker, elementId, id: elementId,
        stageX: Math.min(width - size / 2, Math.max(size / 2, p.x)),
        stageY: Math.max(size / 2, Math.min(height - bottom - size / 2, p.y)) });
    }
    const entries = clusterMain2DMarkers({ markers: projected, thresholdPx: size, transform,
      clusterTitle: count => t("core.ui.main2d.cluster.tooltip", { count }) });
    const groups = new Map<string, string[]>();
    for (const entry of entries) {
      if (entry.kind !== "cluster") continue;
      const ids = entry.markers.map(item => item.elementId);
      for (const id of ids) groups.set(id, ids);
    }
    return { entries, groups, byId };
  }, [markers, project, height, width, t]);
  const byId = useMemo(() => new Map(elements.map(element => [element.id, element])), [elements]);

  // The original location can still be hit on the map or model after a group
  // replaces its buttons. Resolve those hits through the same chooser.
  const pick = useRef<(ids: string[], trigger: HTMLElement) => void>(() => {});
  pick.current = (ids, trigger) => {
    if (!ids.length || !onElementActivated) return;
    const actions = ids.filter(id => {
      const element = byId.get(id);
      const type = element && elementTypesById[element.type];
      return controls.byId.has(id) || type?.primaryAction || type?.renderActionModal;
    });
    // Never send a command through an opaque foreground surface.
    const targets = actions[0] === ids[0] ? [...new Set(actions.flatMap(id => controls.groups.get(id) ?? [id]))] : [];
    if (targets.length > 1) {
      trigger.focus({ preventScroll: true });
      setSelection({ space: compositionId, ids: targets });
      return;
    }
    const id = targets[0] ?? ids[0];
    onElementActivated(id, controls.byId.get(id)?.hasPrimaryAction === false ? "longpress" : "click");
  };

  const ids = selection?.space === compositionId ? selection.ids.filter(id => byId.has(id)) : [];
  useLayoutEffect(() => {
    if (selection && !ids.length) close();
  }, [selection, ids.length, close]);

  useLayoutEffect(() => {
    if (!pendingFocus.current || pendingFocus.current.before === project) return;
    const { id } = pendingFocus.current;
    pendingFocus.current = undefined;
    const entry = controls.entries.find(item => item.kind === "cluster"
      ? item.markers.some(marker => marker.elementId === id) : item.elementId === id);
    if (entry) triggers.current.get(entry.id)?.focus({ preventScroll: true });
  }, [controls, project]);

  // A notification can have a confirmed camera without a measured position.
  // Offer a separate, explicit frame target without claiming it was the event location.
  const cameras = useMemo(() => new Map(cameraSources?.size ? elements.flatMap(element => {
    const id = elementTypesById[element.type]?.getCaptureCameraId?.(element);
    return id && cameraSources.has(id) ? [[element.id, element.position] as const] : [];
  }) : []), [elements, elementTypesById, cameraSources]);

  const cameraButton = cameras.size > 0 && <button type="button" className="notificationFrameButton spatialCameraFrame"
    onClick={() => frameControl([...cameras.values()])}>
    {t(cameras.size === 1 ? "ext.spatial_video.frame_camera" : "ext.spatial_video.frame_cameras")}
  </button>;
  const buttons = <>
    {controls.entries.map(entry => {
      const group = entry.kind === "cluster";
      // A group centroid can land on an unrelated control. A member nearest
      // the centroid is guaranteed to be separated from every other group.
      const anchor = group ? entry.markers.reduce((best, next) => {
        const distance = (point: typeof best) => Math.hypot(point.screenX - entry.screenX, point.screenY - entry.screenY);
        return distance(next) < distance(best) ? next : best;
      }) : entry;
      const source = group ? entry.markers.some(item => cameras.has(item.elementId)) : cameras.has(entry.elementId);
      const status = !group && statuses.get(entry.elementId);
      const label = group ? [entry.title, ...entry.markers.slice(0, 4).map(item => item.title)].join(", ") : entry.title;
      return <button key={entry.id} type="button" data-viewport-marker=""
        ref={button => { if (button) triggers.current.set(entry.id, button); else triggers.current.delete(entry.id); }}
        onKeyDown={event => { if (event.repeat && event.key === "Enter") event.preventDefault(); }}
        className={["main2dMarkerButton", perspective && "spatialVideo3dMarker",
          group ? "main2dMarkerCluster" : entry.className,
          !group && entry.state === "on" && "isOn", !group && entry.state === "off" && "isOff",
          !group && entry.state === "unknown" && "isUnknown"].filter(Boolean).join(" ")}
        title={[label, !group && entry.subtitle, status && status.title].filter(Boolean).join(" · ")}
        aria-label={label} aria-current={source || undefined} aria-haspopup={group ? "dialog" : undefined}
        style={{ ...fallbackIcon, left: anchor.screenX, top: anchor.screenY, pointerEvents: "auto", padding: 0,
          backgroundColor: "var(--color-surface-solid)",
          ...(source && { border: "2px solid var(--color-accent-teal)", boxShadow: "0 0 0 2px var(--color-surface-solid)" }) }}
        onClick={event => {
          if (event.detail <= 1) pick.current([anchor.elementId], event.currentTarget);
        }}>
        <i className={`fa-solid fa-${group ? "layer-group" : entry.icon || "circle-dot"}`} aria-hidden="true" />
        {group && <span className="main2dMarkerClusterCount">{entry.markers.length}</span>}
        {status && <span aria-hidden="true" style={{ position: "absolute", right: -4, bottom: -4, width: 17, height: 17,
          borderRadius: 999, display: "grid", placeItems: "center", border: `1px solid ${status.border}`,
          background: status.background, color: status.color }}>
          <i className={`fa-solid fa-${status.icon}`} style={{ fontSize: 10,
            animation: status.kind === "loading" ? "spatialVideoMarkerSpin 0.9s linear infinite" : undefined }} />
        </span>}
      </button>;
    })}
    {ids.length > 0 && <ControlDialog close={close} closeLabel={t("core.modal.aria.close")}
      title={t("core.ui.main2d.cluster.title", { count: ids.length })}>
      {ids.map(id => {
        const element = byId.get(id)!;
        const definition = elementTypesById[element.type];
        const marker = controls.byId.get(id);
        const name = marker?.title || element.name || id;
        const action = !!definition?.primaryAction && !definition.renderActionModal && marker?.hasPrimaryAction !== false;
        const label = t(action ? "core.ui.main2d.run_action" : "core.ui.main2d.details", { name });
        const state = marker?.state && marker.state !== "neutral" ? t(`core.ui.main2d.state.${marker.state}`) : "";
        const type = definition?.name;
        const kind = typeof type === "string" ? type : type && t(type.key, type.params, type.fallback);
        const duplicate = ids.some(other => other !== id && (controls.byId.get(other)?.title || byId.get(other)?.name) === name);
        const subtitle = [cameras.has(id) && t("ext.spatial_video.camera_origin"),
          duplicate ? marker?.subtitle || id : state || kind, statuses.get(id)?.title].filter(Boolean).join(" · ");
        const zoom = t("ext.spatial_video.frame_control", { name });
        return <div key={id} className="main2dClusterRow">
          <button type="button" className="main2dClusterPrimary" aria-label={[label, subtitle].filter(Boolean).join(", ")}
            onClick={() => {
              close();
              onElementActivated?.(id, action ? "click" : "longpress");
            }}>
            <span className="main2dClusterIcon" style={fallbackIcon}><i className={`fa-solid fa-${marker?.icon || "circle-dot"}`} aria-hidden="true" /></span>
            <span className="main2dClusterMeta">
              <span className="main2dClusterTitle">{action ? label : name}</span>
              {subtitle && <span className="main2dClusterSubtitle">{subtitle}</span>}
            </span>
            {!action && <i className="fa-solid fa-chevron-right" aria-hidden="true" />}
          </button>
          {marker && <button type="button" className="iconButton" aria-label={zoom} title={zoom}
            style={{ minWidth: 44, minHeight: 44 }} onClick={() => {
              close();
              pendingFocus.current = { id, before: project };
              frameControl([marker]);
            }}>
            <i className="fa-solid fa-crosshairs" aria-hidden="true" />
          </button>}
        </div>;
      })}
    </ControlDialog>}
  </>;
  return { buttons, pick, cameraButton };
}
