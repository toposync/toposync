import { useCallback, useLayoutEffect, useMemo, useRef, useState } from "react";
import type { BoundsXZ, Notification2DOverlay } from "@toposync/plugin-api";

import { isViewportControl, transformViewport, useViewportGesture } from "../../../shared/main2d/useViewportGesture";
import { useViewportWheel } from "../../../shared/main2d/useViewportWheel";
import { NotificationFraming, fitNotificationPoints, pinPoints } from "../notifications/notificationFraming";
import { computeFitTransform, fitMain2DArea, preserveMain2DCenter, projectWorldToStage, type ViewTransform } from "./shared";

type Props = {
  compositionId: string;
  bounds?: BoundsXZ;
  stageWidth: number;
  stageHeight: number;
  initialViewBounds?: BoundsXZ;
  maximumZoom: number;
  notificationOverlay: Notification2DOverlay | null;
  notificationId?: string;
  autoFrameNotification?: boolean;
  frameOnlyNotification?: boolean;
  stateVersion: number;
};

type Mode = "initial" | "overview" | "notification" | "manual";

export function useMain2DViewport({
  compositionId, bounds, stageWidth, stageHeight, initialViewBounds, maximumZoom,
  notificationOverlay, notificationId, autoFrameNotification = true, frameOnlyNotification = false, stateVersion,
}: Props) {
  const containerRef = useRef<HTMLDivElement>(null);
  const [viewportSize, setViewportSize] = useState({ width: 1, height: 1 });
  const current = useRef<ViewTransform>({ x: 0, y: 0, scale: 1 });
  const [transform, setTransform] = useState(current.current);
  const mode = useRef<Mode>("initial");
  const raf = useRef<number>();
  const framing = useRef(new NotificationFraming());
  const framedId = useRef<string>();
  const selection = autoFrameNotification ? notificationId : undefined;

  useLayoutEffect(() => {
    const container = containerRef.current!;
    const resize = () => {
      const { clientWidth: width, clientHeight: height } = container;
      if (width && height) setViewportSize(old => old.width === width && old.height === height ? old : { width, height });
    };
    resize();
    const observer = new ResizeObserver(resize);
    observer.observe(container);
    return () => {
      observer.disconnect();
      if (raf.current !== undefined) window.cancelAnimationFrame(raf.current);
      raf.current = undefined;
    };
  }, []);

  // Live states may reconstruct the bounds object without changing its extent.
  const layout = useMemo(() => {
    if (!bounds || !stageWidth || !stageHeight) return null;
    const { width, height } = viewportSize;
    const stage = { bounds, stageWidth, stageHeight, viewportWidth: width, viewportHeight: height };
    const overview = computeFitTransform(width, height, stageWidth, stageHeight);
    const initial = initialViewBounds ? fitMain2DArea(stage, initialViewBounds) : overview;
    const maximum = maximumZoom * Math.max(1, initial.scale / overview.scale);
    return { ...stage, compositionId, initial, overview, maximum, area: initialViewBounds };
  }, [viewportSize, stageWidth, stageHeight, compositionId, maximumZoom,
    bounds?.minX, bounds?.minZ, bounds?.maxX, bounds?.maxZ,
    initialViewBounds?.minX, initialViewBounds?.minZ, initialViewBounds?.maxX, initialViewBounds?.maxZ]);
  const previous = useRef<typeof layout>(null);

  function apply(next: ViewTransform, target: Mode) {
    current.current = next;
    mode.current = target;
    setTransform(next);
  }

  const frameNotification = useCallback((force = false) => {
    if (!layout || (!force && (!selection || !framing.current.canFit()))) return;
    const pin = notificationOverlay?.pin();
    if (!pin) return;
    const points = pinPoints(pin).map(p => projectWorldToStage(p, layout.bounds, layout.stageWidth, layout.stageHeight));
    if (!layout.area && !frameOnlyNotification) points.push({ x: 0, y: 0 }, { x: layout.stageWidth, y: layout.stageHeight });
    const next = fitNotificationPoints(layout.viewportWidth, layout.viewportHeight, points);
    if (!next) return;
    framedId.current = notificationId;
    framing.current.didFit();
    apply(next, "notification");
  }, [layout, notificationId, notificationOverlay, selection, frameOnlyNotification]);

  useLayoutEffect(() => {
    framing.current.select(`${compositionId}:${selection ?? ""}`);
    if (!layout) return;
    // A passive feed update must not retarget a previously framed occurrence
    // on the next resize. Closing the occurrence restores the initial area.
    if (mode.current === "notification" && notificationId !== framedId.current) {
      if (!notificationId) apply(layout.initial, "initial");
      else mode.current = "manual";
    }
    const last = previous.current;
    previous.current = layout;
    if (last !== layout) {
      const changedArea = last?.area && (last.area.minX !== layout.area?.minX || last.area.maxX !== layout.area?.maxX ||
        last.area.minZ !== layout.area?.minZ || last.area.maxZ !== layout.area?.maxZ);
      if (!last || last.compositionId !== compositionId) {
        apply(layout.initial, "initial");
      } else if (mode.current === "notification") {
        frameNotification(true);
      } else if (changedArea) {
        apply(layout.initial, "initial");
      } else if (mode.current === "manual") {
        apply(preserveMain2DCenter(last, layout, current.current), "manual");
      } else if (mode.current === "overview") {
        apply(layout.overview, "overview");
      } else {
        apply(layout.initial, "initial");
      }
    }
    frameNotification();
  }, [compositionId, layout, selection, notificationId, frameNotification, stateVersion]);

  const move = useCallback((motion: Parameters<typeof transformViewport>[1]) => {
    if (!layout) return;
    framing.current.interact();
    mode.current = "manual";
    // Rotation can reduce the normal ceiling. Do not jump out on the next pan.
    const maximum = Math.max(layout.maximum, current.current.scale / layout.overview.scale);
    current.current = transformViewport(current.current, motion, layout.overview.scale, maximum);
    if (raf.current === undefined) raf.current = window.requestAnimationFrame(() => {
      raf.current = undefined;
      setTransform(current.current);
    });
  }, [layout]);
  const gesture = useViewportGesture(move);
  const wheel = useCallback((event: WheelEvent) => {
    if (!layout || isViewportControl(event.target)) return;
    event.preventDefault();
    const rect = containerRef.current!.getBoundingClientRect();
    const anchor = { x: event.clientX - rect.left, y: event.clientY - rect.top };
    move({ from: anchor, to: anchor, factor: Math.exp(-event.deltaY * (event.ctrlKey ? 0.0042 : 0.0024)) });
  }, [layout, move]);
  useViewportWheel(containerRef, wheel);

  const showAll = layout?.area && mode.current === "initial";
  const returnLabel = !layout?.area ? "core.map.recenter" :
    showAll ? "core.ui.initial_view.show_all" : "core.ui.initial_view.return";
  function recenter() {
    if (!layout) return;
    framing.current.interact();
    if (showAll) apply(layout.overview, "overview");
    else apply(layout.initial, "initial");
  }
  return { containerRef, transform, viewportSize, gesture, frameNotification, recenter, returnLabel };
}
