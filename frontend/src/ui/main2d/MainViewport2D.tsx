import { useViewportWheel } from "../../../shared/main2d/useViewportWheel";
import { LivePositionMarkers } from "../automatic/LivePositions";
import React, { useCallback, useEffect, useMemo, useRef, useState } from "react";

import type {
  CompositionElement,
  ElementType,
  Main2DMarker,
  Notification,
  NotificationRenderer,
} from "@toposync/plugin-api";

import { effectTargetsFor } from "./effectTargets";
import { i18n } from "../../util/i18n";
import { NotificationFraming, fitNotificationPoints, pinPoints } from "../notifications/notificationFraming";
import { Notification2DPinView } from "../notifications/Notification2DPinView";
import { Icon } from "../Icon";
import { Modal } from "../Modal";
import { buildSignatureElements, getOrCreateMain2DRenderManifest } from "./render2dCache";
import { useRenderManifest } from "./useRenderManifest";
import {
  clusterMain2DMarkers,
  stableStringify,
  projectWorldToStage,
  type Main2DMarkerStage,
} from "./shared";

type Props = {
  elements: CompositionElement[];
  elementTypesById: Record<string, ElementType>;
  compositionId: string;
  onElementActivated?: (elementId: string, intent?: "click" | "dblclick" | "longpress") => void;
  activeNotification?: Notification | null;
  activeNotificationRenderer?: NotificationRenderer | null;
};

type ViewTransform = { scale: number; x: number; y: number };

function clamp(value: number, min: number, max: number): number {
  return Math.max(min, Math.min(max, value));
}

const MAIN2D_MARKER_BUTTON_SIZE_PX = 44;
const MAIN2D_MARKER_CLUSTER_THRESHOLD_PX = MAIN2D_MARKER_BUTTON_SIZE_PX * 0.92;

function markerKey(marker: Main2DMarker, fallbackElementId: string): string {
  return marker.id || marker.elementId || fallbackElementId;
}

export function MainViewport2D({
  compositionId,
  elements,
  elementTypesById,
  onElementActivated,
  activeNotification,
  activeNotificationRenderer,
}: Props): React.ReactElement {
  const { t } = i18n.useI18n();
  const containerRef = useRef<HTMLDivElement | null>(null);
  const notificationFramingRef = useRef(new NotificationFraming());
  const notificationViewportSizeRef = useRef({ width: 0, height: 0 });
  notificationFramingRef.current.select(`${compositionId}:${activeNotification?.id ?? ""}`);

  const [transform, setTransform] = useState<ViewTransform>({ scale: 1, x: 0, y: 0 });
  const fitTransformRef = useRef<ViewTransform>({ scale: 1, x: 0, y: 0 });

  const isPanningRef = useRef(false);
  const lastPointerRef = useRef<{ x: number; y: number } | null>(null);
  const clickTimersRef = useRef<Map<string, number>>(new Map());
  const invalidateRafRef = useRef<number | null>(null);

  const [stateVersion, setStateVersion] = useState(0);
  const [clusterModalMarkers, setClusterModalMarkers] = useState<Main2DMarkerStage[] | null>(null);

  const renderableElements = useMemo(
    () =>
      elements.filter((element) => {
        const def = elementTypesById[element.type];
        return Boolean(def?.create3D || def?.getMain2DMarker || def?.getMain2DEffectTargets || def?.getMain2DBounds);
      }),
    [elementTypesById, elements],
  );

  const layoutKey = useMemo(() => stableStringify(buildSignatureElements(renderableElements)), [renderableElements]);
  const load = useCallback((signal: AbortSignal, verifyBase: boolean) =>
    getOrCreateMain2DRenderManifest({ compositionId, elements: renderableElements, elementTypesById, signal, verifyBase }),
    [compositionId, elementTypesById, layoutKey],
  );
  const render = useRenderManifest(renderableElements.length ? load : null, "image");
  const { manifest } = render;
  const invalidate = useCallback(() => {
    if (invalidateRafRef.current != null) return;
    invalidateRafRef.current = window.requestAnimationFrame(() => {
      invalidateRafRef.current = null;
      setStateVersion((prev) => prev + 1);
    });
  }, []);

  useEffect(() => {
    return () => {
      if (invalidateRafRef.current != null) window.cancelAnimationFrame(invalidateRafRef.current);
      invalidateRafRef.current = null;
    };
  }, []);

  useEffect(() => {
    const unsubscribers: Array<() => void> = [];
    for (const element of elements) {
      const def = elementTypesById[element.type];
      if (!def?.subscribeMain2DState) continue;
      try {
        const unsubscribe = def.subscribeMain2DState({ element, invalidate });
        if (typeof unsubscribe === "function") unsubscribers.push(unsubscribe);
      } catch (err) {
        console.warn(`[main2d:subscribeMain2DState:${element.type}]`, err);
      }
    }
    const onGlobalInvalidate = () => invalidate();
    window.addEventListener("toposync:invalidate", onGlobalInvalidate);
    return () => {
      window.removeEventListener("toposync:invalidate", onGlobalInvalidate);
      for (const unsubscribe of unsubscribers) {
        try {
          unsubscribe();
        } catch {
          // ignore
        }
      }
    };
  }, [elementTypesById, elements, invalidate]);

  const lastFit = useRef<{ load: typeof load; width: number; height: number; scale: number; x: number; y: number }>();
  const recomputeFit = useCallback(() => {
    const container = containerRef.current;
    if (!container || !manifest) return;

    const w = container.clientWidth;
    const h = container.clientHeight;
    const scale = Math.min(w / manifest.widthPx, h / manifest.heightPx) * 0.96;
    const x = (w - manifest.widthPx * scale) / 2;
    const y = (h - manifest.heightPx * scale) / 2;
    const next = { scale, x, y };
    // Reloading a missing layer at the same dimensions should keep manual navigation.
    const last = lastFit.current;
    if (last?.load === load && last.width === manifest.widthPx && last.height === manifest.heightPx &&
        last.scale === scale && last.x === x && last.y === y) return;
    lastFit.current = { load, width: manifest.widthPx, height: manifest.heightPx, ...next };
    fitTransformRef.current = next;
    if (!notificationFramingRef.current.preserveView) setTransform(next);
  }, [manifest, load]);

  useEffect(() => {
    recomputeFit();
  }, [recomputeFit]);

  const handleWheel = useCallback(
    (event: WheelEvent) => {
      if (!manifest) return;
      event.preventDefault();
      notificationFramingRef.current.interact();

      const container = containerRef.current;
      if (!container) return;

      const rect = container.getBoundingClientRect();
      const cursorX = event.clientX - rect.left;
      const cursorY = event.clientY - rect.top;

      const zoomSpeed = event.ctrlKey ? 0.0042 : 0.0024;
      const zoomFactor = Math.exp(-event.deltaY * zoomSpeed);

      setTransform((prev) => {
        const baseMin = fitTransformRef.current.scale;
        const minScale = Math.max(0.05, baseMin * 0.5);
        const maxScale = Math.max(minScale * 1.5, baseMin * 6);

        const nextScale = clamp(prev.scale * zoomFactor, minScale, maxScale);
        const stageX = (cursorX - prev.x) / prev.scale;
        const stageY = (cursorY - prev.y) / prev.scale;
        const nextX = cursorX - stageX * nextScale;
        const nextY = cursorY - stageY * nextScale;
        return { scale: nextScale, x: nextX, y: nextY };
      });
    },
    [manifest],
  );

  useViewportWheel(containerRef, handleWheel);

  const handlePointerDown = useCallback((event: React.PointerEvent) => {
    if (event.button !== 0) return;
    const container = containerRef.current;
    if (!container) return;
    isPanningRef.current = true;
    lastPointerRef.current = { x: event.clientX, y: event.clientY };
    try {
      container.setPointerCapture(event.pointerId);
    } catch {
      // ignore
    }
  }, []);

  const stopPanning = useCallback((event: React.PointerEvent) => {
    const container = containerRef.current;
    isPanningRef.current = false;
    lastPointerRef.current = null;
    if (container) {
      try {
        container.releasePointerCapture(event.pointerId);
      } catch {
        // ignore
      }
    }
  }, []);

  const handlePointerMove = useCallback((event: React.PointerEvent) => {
    if (!isPanningRef.current) return;
    notificationFramingRef.current.interact();
    const last = lastPointerRef.current;
    if (!last) return;
    const dx = event.clientX - last.x;
    const dy = event.clientY - last.y;
    lastPointerRef.current = { x: event.clientX, y: event.clientY };
    setTransform((prev) => ({ ...prev, x: prev.x + dx, y: prev.y + dy }));
  }, []);

  useEffect(() => {
    return () => {
      for (const timer of clickTimersRef.current.values()) window.clearTimeout(timer);
      clickTimersRef.current.clear();
    };
  }, []);

  const triggerClick = useCallback(
    (elementId: string) => {
      if (!onElementActivated) return;
      const prevTimer = clickTimersRef.current.get(elementId);
      if (prevTimer) window.clearTimeout(prevTimer);

      const timer = window.setTimeout(() => {
        clickTimersRef.current.delete(elementId);
        onElementActivated(elementId, "click");
      }, 180);
      clickTimersRef.current.set(elementId, timer);
    },
    [onElementActivated],
  );

  const triggerDoubleClick = useCallback(
    (elementId: string) => {
      if (!onElementActivated) return;
      const prevTimer = clickTimersRef.current.get(elementId);
      if (prevTimer) {
        window.clearTimeout(prevTimer);
        clickTimersRef.current.delete(elementId);
      }
      onElementActivated(elementId, "dblclick");
    },
    [onElementActivated],
  );

  const rawMarkers = useMemo(() => {
    const out: Array<{ elementId: string; marker: Main2DMarker }> = [];
    for (const element of elements) {
      const def = elementTypesById[element.type];
      if (!def?.getMain2DMarker) continue;
      try {
        const marker = def.getMain2DMarker({ element });
        if (marker) out.push({ elementId: element.id, marker });
      } catch (err) {
        console.warn(`[main2d:getMain2DMarker:${element.type}]`, err);
      }
    }
    return out;
  }, [elementTypesById, elements, stateVersion]);

  const markersStage = useMemo<Main2DMarkerStage[]>(() => {
    if (!manifest) return [];
    const out = rawMarkers.map(({ elementId, marker }, index) => {
      const stage = projectWorldToStage({ x: marker.x, z: marker.z }, manifest.bounds, manifest.widthPx, manifest.heightPx);
      const id = `${markerKey(marker, elementId)}:${index}`;
      return {
        ...marker,
        id,
        elementId: marker.elementId || elementId,
        stageX: stage.x,
        stageY: stage.y,
      };
    });
    out.sort((a, b) => a.title.localeCompare(b.title) || a.id.localeCompare(b.id));
    return out;
  }, [manifest, rawMarkers]);

  const markerEntries = useMemo(
    () =>
      clusterMain2DMarkers({
        markers: markersStage,
        transform,
        thresholdPx: MAIN2D_MARKER_CLUSTER_THRESHOLD_PX,
        clusterTitle: (count) => t("core.ui.main2d.cluster.tooltip", { count }, `${count} items`),
      }),
    [markersStage, t, transform],
  );

  const overlayViews = useMemo(() => {
    if (!manifest) return [];

    const targets = effectTargetsFor(elements, elementTypesById);
    const opacity = new Map(targets.map((target) => [target.id, target.opacity ?? 1]));
    return manifest.overlays.map((overlay) => {
      const key = [overlay.elementId, overlay.kind, "mode" in overlay ? overlay.mode : null].filter(Boolean).join(":");
      return { key, url: overlay.url, opacity: opacity.get(key) ?? 0 };
    });
  }, [elements, elementTypesById, manifest, stateVersion]);

  const notificationOverlay = useMemo(() => {
    if (!activeNotification || !activeNotificationRenderer?.create2DOverlay) return null;
    try {
      return activeNotificationRenderer.create2DOverlay(
        { compositionId, elements, requestRender: invalidate },
        activeNotification,
        { openImage: () => undefined },
      );
    } catch (err) {
      console.warn(`[main2d:create2DOverlay:${activeNotificationRenderer.id}]`, err);
      return null;
    }
  }, [activeNotification, activeNotificationRenderer, compositionId, elements, invalidate]);

  useEffect(() => {
    return () => {
      notificationOverlay?.dispose?.();
    };
  }, [notificationOverlay]);

  const project = (p: { x: number; z: number }) => {
    if (!manifest) return { x: 0, y: 0 };
    const bounds = manifest.bounds;
    const spanX = Math.max(1e-6, bounds.maxX - bounds.minX);
    const spanZ = Math.max(1e-6, bounds.maxZ - bounds.minZ);
    const stageX = ((p.x - bounds.minX) / spanX) * manifest.widthPx;
    const stageY = ((p.z - bounds.minZ) / spanZ) * manifest.heightPx;
    return { x: transform.x + stageX * transform.scale, y: transform.y + stageY * transform.scale };
  };

  const notificationPin = useMemo(() => {
    if (!notificationOverlay || !manifest) return null;
    const pinData = notificationOverlay.pin();
    if (!pinData) return null;

    const head = project({ x: pinData.x, z: pinData.z });
    const trails = (pinData.trails ?? (pinData.trail ? [pinData.trail] : [])).map(segment => segment.map(project));
    return { screenX: head.x, screenY: head.y, trails, priority: pinData.priority, closed: pinData.closed, image: pinData.image, companions: pinData.companions?.map(item => { const point = project(item); return { screenX: point.x, screenY: point.y, image: item.image }; }) };
  }, [manifest, notificationOverlay, transform, stateVersion]);

  const frameNotification = useCallback((force = false) => {
    const container = containerRef.current;
    const pin = notificationOverlay?.pin();
    const framing = notificationFramingRef.current;
    if (!container || !pin || !manifest || !framing.canFit(force)) return;
    const { bounds, widthPx, heightPx } = manifest;
    const points = pinPoints(pin).map(point => ({
      x: (point.x - bounds.minX) / Math.max(1e-6, bounds.maxX - bounds.minX) * widthPx,
      y: (point.z - bounds.minZ) / Math.max(1e-6, bounds.maxZ - bounds.minZ) * heightPx,
    }));
    const next = fitNotificationPoints(container.clientWidth, container.clientHeight,
      [...points, { x: 0, y: 0 }, { x: widthPx, y: heightPx }]);
    if (!next) return;
    framing.didFit();
    fitTransformRef.current = next;
    setTransform(next);
  }, [manifest, notificationOverlay]);
  useEffect(() => { frameNotification(); }, [frameNotification, stateVersion]);
  useEffect(() => {
    const container = containerRef.current;
    if (!container) return;
    const observer = new ResizeObserver(() => {
      const previous = notificationViewportSizeRef.current;
      const next = { width: container.clientWidth, height: container.clientHeight };
      const resized = previous.width !== next.width || previous.height !== next.height;
      notificationViewportSizeRef.current = next;
      recomputeFit();
      if (resized && notificationFramingRef.current.canFitResize) frameNotification(true);
    });
    observer.observe(container);
    return () => observer.disconnect();
  }, [recomputeFit, frameNotification]);

  return (
    <div
      className="viewportRoot main2dRoot"
      ref={containerRef}
      onPointerDown={handlePointerDown}
      onPointerMove={handlePointerMove}
      onPointerUp={stopPanning}
      onPointerCancel={stopPanning}
    >
      {render.phase !== "ready" ? (
        <div className="main2dCenterHint" onPointerDown={event => event.stopPropagation()}>
          <div className="card">
            <div className="cardBody" role="status">
              {render.phase === "error" ? t("core.ui.main2d.image_error") : t("core.ui.loading")}
              {render.phase !== "loading" && (
                <button type="button" className="button" onClick={render.retry}>{t("core.actions.retry")}</button>
              )}
            </div>
          </div>
        </div>
      ) : null}

      {manifest ? (
        <>
          <div
            className="main2dStage"
            style={{
              width: manifest.widthPx,
              height: manifest.heightPx,
              transform: `translate(${transform.x}px, ${transform.y}px) scale(${transform.scale})`,
            }}
          >
            <img className="main2dImage main2dBase" src={manifest.base.url} alt="" draggable={false} onLoad={render.onLoad} onError={render.onError} />
            {overlayViews.map((overlay) => (
              <img
                key={overlay.key}
                className="main2dImage main2dOverlay"
                src={overlay.url}
                onError={render.onError}
                alt=""
                draggable={false}
                style={{ opacity: overlay.opacity }}
              />
            ))}
          </div>

          <div className="main2dButtonsOverlay">
        <LivePositionMarkers compositionId={compositionId} project={project} />
            {notificationPin ? <button className="notificationFrameButton" type="button"
        onPointerDown={event => event.stopPropagation()}
        onClick={() => frameNotification(true)}>{t("core.ui.notifications.frame_selection", {}, "Frame occurrence")}</button> : null}
      {notificationPin ? (
              <Notification2DPinView
                screenX={notificationPin.screenX}
                screenY={notificationPin.screenY}
                priority={notificationPin.priority}
                closed={notificationPin.closed}
                trails={notificationPin.trails}
                image={notificationPin.image}
                companions={notificationPin.companions}
              />
            ) : null}
            {markerEntries.map((entry) => {
              if (entry.kind === "cluster") {
                return (
                  <button
                    key={`cluster:${entry.id}`}
                    className="main2dMarkerButton main2dMarkerCluster"
                    type="button"
                    title={entry.title}
                    style={{ left: entry.screenX, top: entry.screenY }}
                    onPointerDown={(e) => e.stopPropagation()}
                    onClick={() => {
                      setClusterModalMarkers(
                        entry.markers.map(({ screenX: _screenX, screenY: _screenY, ...rest }) => rest),
                      );
                    }}
                  >
                    <Icon name="layer-group" />
                    <span className="main2dMarkerClusterCount">{entry.markers.length}</span>
                  </button>
                );
              }

              return (
                <button
                  key={entry.id}
                  className={[
                    "main2dMarkerButton",
                    entry.className ?? "",
                    entry.state === "on" ? "isOn" : "",
                    entry.state === "off" ? "isOff" : "",
                    entry.state === "unknown" ? "isUnknown" : "",
                  ]
                    .filter(Boolean)
                    .join(" ")}
                  type="button"
                  title={entry.title}
                  style={{ left: entry.screenX, top: entry.screenY }}
                  onPointerDown={(e) => e.stopPropagation()}
                  onClick={() => triggerClick(entry.elementId)}
                  onDoubleClick={() => triggerDoubleClick(entry.elementId)}
                >
                  <Icon name={entry.icon || "circle-dot"} />
                </button>
              );
            })}
          </div>
        </>
      ) : null}

      <Modal
        open={Boolean(clusterModalMarkers)}
        title={t(
          "core.ui.main2d.cluster.title",
          { count: clusterModalMarkers?.length ?? 0 },
          `Multiple items (${clusterModalMarkers?.length ?? 0})`,
        )}
        onClose={() => setClusterModalMarkers(null)}
      >
        <div className="main2dClusterList">
          {(clusterModalMarkers ?? []).map((item) => (
            <div key={item.id} className="main2dClusterRow">
              <button
                className={[
                  "main2dClusterPrimary",
                  item.state === "on" ? "isOn" : "",
                  item.state === "off" ? "isOff" : "",
                  item.state === "unknown" ? "isUnknown" : "",
                ]
                  .filter(Boolean)
                  .join(" ")}
                type="button"
                onClick={() => onElementActivated?.(item.elementId, "click")}
              >
                <span className="main2dClusterIcon">
                  <Icon name={item.icon || "circle-dot"} />
                </span>
                <span className="main2dClusterMeta">
                  <span className="main2dClusterTitle">{item.title}</span>
                  {item.subtitle ? <span className="main2dClusterSubtitle">{item.subtitle}</span> : null}
                </span>
              </button>

              <button
                className="iconButton"
                type="button"
                aria-label={t("core.ui.action", {}, "Action")}
                title={t("core.ui.action", {}, "Action")}
                onClick={() => {
                  setClusterModalMarkers(null);
                  onElementActivated?.(item.elementId, "dblclick");
                }}
              >
                <Icon name="ellipsis" />
              </button>
            </div>
          ))}
        </div>
      </Modal>
    </div>
  );
}
