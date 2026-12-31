import { useMain2DViewport } from "./useMain2DViewport";
import { Main2DMarkers } from "./Main2DMarkers";
import { LivePositionMarkers } from "../automatic/LivePositions";
import React, { useCallback, useEffect, useMemo, useRef, useState } from "react";

import type {
  BoundsXZ,
  CompositionElement,
  ElementType,
  Main2DMarker,
  Notification,
  NotificationRenderer,
} from "@toposync/plugin-api";

import { effectTargetsFor } from "./effectTargets";
import { i18n } from "../../util/i18n";
import { Notification2DPinView } from "../notifications/Notification2DPinView";
import { buildSignatureElements, getOrCreateMain2DRenderManifest } from "./render2dCache";
import { useRenderManifest } from "./useRenderManifest";
import {
  stableStringify,
  projectWorldToStage,
  type Main2DMarkerStage,
} from "./shared";

type Props = {
  elements: CompositionElement[];
  elementTypesById: Record<string, ElementType>;
  compositionId: string;
  initialViewBounds?: BoundsXZ;
  autoFrameNotification?: boolean;
  onElementActivated?: (elementId: string, intent?: "click" | "dblclick" | "longpress") => void;
  activeNotification?: Notification | null;
  activeNotificationRenderer?: NotificationRenderer | null;
};

export function MainViewport2D({
  compositionId,
  initialViewBounds,
  autoFrameNotification,
  elements,
  elementTypesById,
  onElementActivated,
  activeNotification,
  activeNotificationRenderer,
}: Props): React.ReactElement {
  const { t } = i18n.useI18n();
  const invalidateRafRef = useRef<number | null>(null);
  const [stateVersion, setStateVersion] = useState(0);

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
    const out = rawMarkers.map(({ elementId, marker }) => {
      const stage = projectWorldToStage({ x: marker.x, z: marker.z }, manifest.bounds, manifest.widthPx, manifest.heightPx);
      const id = `${elementId}:${marker.id ?? ""}`;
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

  const { containerRef, transform, viewportSize, gesture, frameNotification, recenter, returnLabel } = useMain2DViewport({
    compositionId, initialViewBounds, autoFrameNotification, notificationId: activeNotification?.id,
    notificationOverlay, stateVersion,
    bounds: manifest?.bounds, stageWidth: manifest?.widthPx ?? 0, stageHeight: manifest?.heightPx ?? 0,
    maximumZoom: 6,
  });

  const project = (p: { x: number; z: number }) => {
    if (!manifest) return { x: 0, y: 0 };
    const stage = projectWorldToStage(p, manifest.bounds, manifest.widthPx, manifest.heightPx);
    return { x: transform.x + stage.x * transform.scale, y: transform.y + stage.y * transform.scale };
  };

  const notificationPin = useMemo(() => {
    if (!notificationOverlay || !manifest) return null;
    const pinData = notificationOverlay.pin();
    if (!pinData) return null;

    const head = project({ x: pinData.x, z: pinData.z });
    const trails = (pinData.trails ?? (pinData.trail ? [pinData.trail] : [])).map(segment => segment.map(project));
    return { screenX: head.x, screenY: head.y, trails, priority: pinData.priority, closed: pinData.closed, image: pinData.image, companions: pinData.companions?.map(item => { const point = project(item); return { screenX: point.x, screenY: point.y, image: item.image }; }) };
  }, [manifest, notificationOverlay, transform, stateVersion]);

  return (
    <div
      className="viewportRoot main2dRoot"
      ref={containerRef}
      style={{ touchAction: "none" }}
      {...gesture}
    >
      {manifest && onElementActivated && <button type="button" className="button viewportRecenter"
        onClick={recenter}>{t(returnLabel)}</button>}
      {render.phase !== "ready" ? (
        <div className="main2dCenterHint" data-viewport-control="">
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
            <Main2DMarkers key={compositionId} elements={elements} elementTypesById={elementTypesById}
              markers={markersStage} transform={transform} projectCapture={project} notificationPin={notificationPin} viewportSize={viewportSize} onElementActivated={onElementActivated} />
          </div>
        </>
      ) : null}
    </div>
  );
}
