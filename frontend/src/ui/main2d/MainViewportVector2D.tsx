import { useMain2DViewport } from "./useMain2DViewport";
import { Main2DMarkers } from "./Main2DMarkers";
import { effectTargetsFor } from "./effectTargets";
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

import { useRenderManifest } from "./useRenderManifest";
import { i18n } from "../../util/i18n";
import { Notification2DPinView } from "../notifications/Notification2DPinView";
import {
  clamp,
  computeMain2DVectorViewBox,
  computeMain2DBounds,
  orderElementsForMain2D,
  padBounds,
  projectWorldToStage,
  type Main2DMarkerStage,
} from "./shared";
import { describeEffects, getOrCreateMain2DEffectManifest } from "./vectorEffectCache";

type Props = {
  preview?: boolean;
  elements: CompositionElement[];
  elementTypesById: Record<string, ElementType>;
  compositionId: string;
  initialViewBounds?: BoundsXZ;
  autoFrameNotification?: boolean;
  onElementActivated?: (elementId: string, intent?: "click" | "dblclick" | "longpress") => void;
  activeNotification?: Notification | null;
  activeNotificationRenderer?: NotificationRenderer | null;
};

const STAGE_PX_PER_METER = 96;

export function MainViewportVector2D({
  preview = false,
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
    if (preview) return;
    const unsubscribers: Array<() => void> = [];
    for (const element of elements) {
      const def = elementTypesById[element.type];
      if (!def?.subscribeMain2DState) continue;
      try {
        const unsubscribe = def.subscribeMain2DState({ element, invalidate });
        if (typeof unsubscribe === "function") unsubscribers.push(unsubscribe);
      } catch (err) {
        console.warn(`[vector2d:subscribeMain2DState:${element.type}]`, err);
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
  }, [elementTypesById, elements, invalidate, preview]);

  const rawMarkers = useMemo(() => {
    const out: Array<{ elementId: string; marker: Main2DMarker }> = [];
    if (preview) return out;
    for (const element of elements) {
      const def = elementTypesById[element.type];
      if (!def?.getMain2DMarker) continue;
      try {
        const marker = def.getMain2DMarker({ element });
        if (marker) out.push({ elementId: element.id, marker });
      } catch (err) {
        console.warn(`[vector2d:getMain2DMarker:${element.type}]`, err);
      }
    }
    return out;
  }, [elementTypesById, elements, stateVersion, preview]);

  const bounds = useMemo(() => {
    const markerPoints = rawMarkers.map(({ marker }) => ({ x: marker.x, z: marker.z }));
    return padBounds(computeMain2DBounds(elements, elementTypesById, markerPoints), 0.08, 0.5);
  }, [elementTypesById, elements, rawMarkers]);

  const spanX = Math.max(1e-6, bounds.maxX - bounds.minX);
  const spanZ = Math.max(1e-6, bounds.maxZ - bounds.minZ);
  const stageWidth = Math.max(320, Math.round(spanX * STAGE_PX_PER_METER));
  const stageHeight = Math.max(320, Math.round(spanZ * STAGE_PX_PER_METER));

  const orderedElements = useMemo(() => orderElementsForMain2D(elements, elementTypesById), [elementTypesById, elements]);

  const markersStage = useMemo<Main2DMarkerStage[]>(() => {
    const out = rawMarkers.map(({ elementId, marker }) => {
      const stage = projectWorldToStage({ x: marker.x, z: marker.z }, bounds, stageWidth, stageHeight);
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
  }, [bounds, rawMarkers, stageHeight, stageWidth]);

  const effectTargets = useMemo(() => preview ? [] : effectTargetsFor(elements, elementTypesById), [elementTypesById, elements, stateVersion, preview]);

  const effectCacheKey = useMemo(() => effectTargets.length
    ? describeEffects({ elements, elementTypesById, bounds, targets: effectTargets }).signatureInput
    : null, [elements, elementTypesById, bounds, effectTargets]);
  const loadEffects = useCallback((signal: AbortSignal) =>
    getOrCreateMain2DEffectManifest({ compositionId, elements, elementTypesById, bounds, targets: effectTargets, signal }),
    [compositionId, elementTypesById, effectCacheKey],
  );
  // An unlit plan needs no WebGL passes. Once visible, retain this loader across
  // opacity changes so a switch never cancels a capture or reloads its images.
  const hasVisibleEffect = effectTargets.some(target => (target.opacity ?? 1) > 0);
  const [requestedEffects, setRequestedEffects] = useState<{ load: typeof loadEffects }>();
  useEffect(() => {
    setRequestedEffects(previous => previous?.load === loadEffects ? previous : hasVisibleEffect ? { load: loadEffects } : undefined);
  }, [hasVisibleEffect, loadEffects]);
  const effects = useRenderManifest(requestedEffects?.load === loadEffects ? loadEffects : null, "effects");
  const effectManifest = effects.manifest;

  const effectOpacityById = useMemo(() => {
    const out = new Map<string, number>();
    for (const target of effectTargets) out.set(target.id, clamp(target.opacity ?? 1, 0, 1));
    return out;
  }, [effectTargets]);

  const renderFallbackVector = (element: CompositionElement, key: string): React.ReactNode => (
    <g key={key} className="mainVector2dFallback">
      <circle cx={element.position.x} cy={element.position.z} r={0.16} />
      <title>{element.name || element.type}</title>
    </g>
  );

  const vectorElements = useMemo(
    () =>
      orderedElements.map((element, index) => {
        const key = `${element.id}:${index}`;
        const def = elementTypesById[element.type];
        if (!def?.renderMain2DVector) return renderFallbackVector(element, key);
        try {
          return <React.Fragment key={key}>{def.renderMain2DVector({ element, elements, ctx: { bounds, scale: 1 } })}</React.Fragment>;
        } catch (err) {
          console.warn(`[vector2d:renderMain2DVector:${element.type}]`, err);
          return renderFallbackVector(element, key);
        }
      }),
    [bounds, elementTypesById, orderedElements, stateVersion],
  );

  const notificationOverlay = useMemo(() => {
    if (!activeNotification || !activeNotificationRenderer?.create2DOverlay) return null;
    try {
      return activeNotificationRenderer.create2DOverlay(
        { compositionId, elements, requestRender: invalidate },
        activeNotification,
        { openImage: () => undefined },
      );
    } catch (err) {
      console.warn(`[vector2d:create2DOverlay:${activeNotificationRenderer.id}]`, err);
      return null;
    }
  }, [activeNotification, activeNotificationRenderer, compositionId, elements, invalidate]);

  useEffect(() => {
    return () => {
      notificationOverlay?.dispose?.();
    };
  }, [notificationOverlay]);

  const { containerRef, transform, viewportSize, gesture, frameNotification, recenter, returnLabel } = useMain2DViewport({
    compositionId, initialViewBounds, autoFrameNotification, frameOnlyNotification: preview, notificationId: activeNotification?.id,
    notificationOverlay, stateVersion,
    bounds, stageWidth, stageHeight, maximumZoom: 10,
  });

  const project = (point: { x: number; z: number }) => {
    const stage = projectWorldToStage(point, bounds, stageWidth, stageHeight);
    return { x: transform.x + stage.x * transform.scale, y: transform.y + stage.y * transform.scale };
  };

  const notificationPin = useMemo(() => {
    if (!notificationOverlay) return null;
    const pinData = notificationOverlay.pin();
    if (!pinData) return null;

    const { x: screenX, y: screenY } = project(pinData);

    const trails = (pinData.trails ?? (pinData.trail ? [pinData.trail] : [])).map(segment => segment.map(project));
    return { screenX, screenY, trails, priority: pinData.priority, closed: pinData.closed, image: pinData.image, companions: pinData.companions?.map(item => { const point = project(item); return { screenX: point.x, screenY: point.y, image: item.image }; }) };
  }, [bounds, notificationOverlay, stageHeight, stageWidth, transform, stateVersion]);

  const vectorViewBox = useMemo(() => {
    const viewBox = computeMain2DVectorViewBox({
      bounds,
      stageWidth,
      stageHeight,
      viewportWidth: viewportSize.width,
      viewportHeight: viewportSize.height,
      transform,
    });
    const width = Math.max(1e-6, viewBox.maxX - viewBox.minX);
    const height = Math.max(1e-6, viewBox.maxZ - viewBox.minZ);
    return `${viewBox.minX} ${viewBox.minZ} ${width} ${height}`;
  }, [bounds, stageHeight, stageWidth, transform, viewportSize.height, viewportSize.width]);

  return (
    <div
      className="viewportRoot mainVector2dRoot"
      ref={containerRef}
      style={{ touchAction: "none" }}
      {...gesture}
    >
      {(preview || onElementActivated) && <button type="button" className="button viewportRecenter"
        onClick={recenter}>{t(returnLabel)}</button>}
      <div className="mainVector2dStage">
        <svg
          className="mainVector2dSvg"
          viewBox={vectorViewBox}
          preserveAspectRatio="none"
          aria-hidden="true"
        >
          <defs>
            <filter id="mainVector2dSoftShadow" x="-20%" y="-20%" width="140%" height="140%">
              <feDropShadow dx="0" dy="0.035" stdDeviation="0.04" floodColor="rgba(0,0,0,0.24)" />
            </filter>
            <pattern id="mainVector2dGrassPattern" patternUnits="userSpaceOnUse" width="0.34" height="0.34">
              <path d="M 0.05 0.30 L 0.11 0.08 M 0.18 0.32 L 0.22 0.12 M 0.29 0.28 L 0.31 0.05" stroke="rgba(5,46,22,0.36)" strokeWidth="0.012" strokeLinecap="round" />
              <path d="M 0.08 0.32 L 0.14 0.18 M 0.23 0.31 L 0.28 0.18" stroke="rgba(134,239,172,0.28)" strokeWidth="0.008" strokeLinecap="round" />
            </pattern>
            <pattern id="mainVector2dConcretePattern" patternUnits="userSpaceOnUse" width="0.42" height="0.42">
              <path d="M 0.04 0.10 H 0.12 M 0.28 0.06 H 0.36 M 0.18 0.30 H 0.31" stroke="rgba(15,23,42,0.20)" strokeWidth="0.009" strokeLinecap="round" />
              <circle cx="0.12" cy="0.28" r="0.012" fill="rgba(255,255,255,0.14)" />
              <circle cx="0.34" cy="0.20" r="0.009" fill="rgba(15,23,42,0.16)" />
            </pattern>
            <linearGradient id="mainVector2dWaterGradient" x1="0%" y1="0%" x2="100%" y2="100%">
              <stop offset="0%" stopColor="rgba(186,230,253,0.50)" />
              <stop offset="45%" stopColor="rgba(14,165,233,0.28)" />
              <stop offset="100%" stopColor="rgba(3,105,161,0.46)" />
            </linearGradient>
            <pattern id="mainVector2dWaterPattern" patternUnits="userSpaceOnUse" width="0.52" height="0.30">
              <path d="M 0.02 0.17 C 0.12 0.08, 0.22 0.08, 0.32 0.17 S 0.48 0.26, 0.56 0.17" fill="none" stroke="rgba(224,242,254,0.34)" strokeWidth="0.012" strokeLinecap="round" />
              <path d="M -0.04 0.28 C 0.08 0.20, 0.18 0.20, 0.30 0.28 S 0.48 0.36, 0.60 0.28" fill="none" stroke="rgba(7,89,133,0.22)" strokeWidth="0.01" strokeLinecap="round" />
            </pattern>
          </defs>
          <g className="mainVector2dElements">{vectorElements}</g>
          {effectManifest ? (
            <g className="mainVector2dEffects">
              {effectManifest.effects.map((effect) => {
                const opacity = effectOpacityById.get(effect.id) ?? 0;
                return (
                  <image
                    key={effect.id}
                    href={effect.url}
                    onError={effects.onError}
                    x={effect.x}
                    y={effect.z}
                    width={effect.width}
                    height={effect.height}
                    preserveAspectRatio="none"
                    opacity={opacity}
                    style={effect.blendMode === "screen" ? { mixBlendMode: "screen" } : undefined}
                  />
                );
              })}
            </g>
          ) : null}
        </svg>
      </div>

      <div className="main2dButtonsOverlay">
        {!preview && <LivePositionMarkers compositionId={compositionId} project={project} />}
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
        {!preview && <Main2DMarkers key={compositionId} elements={elements} elementTypesById={elementTypesById}
          markers={markersStage} transform={transform} projectCapture={project} notificationPin={notificationPin} viewportSize={viewportSize} onElementActivated={onElementActivated} />}
      </div>

      {effects.phase !== "ready" ? (
        <div className="mainVector2dStatus" role="status" data-viewport-control="">
          {effects.phase === "error" ? t("core.ui.main2d.vector.effects_error") : t("core.ui.main2d.vector.effects_loading")}
          {effects.phase !== "loading" && (
            <button type="button" className="button" onClick={effects.retry}>{t("core.actions.retry")}</button>
          )}
        </div>
      ) : null}
    </div>
  );
}
