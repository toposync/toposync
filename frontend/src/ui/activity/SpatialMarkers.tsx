import React, { useContext, useEffect, useLayoutEffect, useRef, useState } from "react";
import { captureId } from "../../util/captures";
import { i18n } from "../../util/i18n";
import { Icon } from "../Icon";
import { CaptureImage } from "./CaptureImage";
import { SpatialContext } from "./SpatialActivity";
import { controlObstacle, spatialLabels, type Obstacle, type SpatialLabel, type SpatialProject } from "./SpatialLayout";

type Viewport = { width: number; height: number };

function previewBounds(label: SpatialLabel, { width, height }: Viewport) {
  const cardWidth = Math.min(224, width - 12);
  const above = label.top;
  const below = height - label.top - 44;
  const cardHeight = Math.min(174, Math.max(above, below) - 12);
  const center = label.left + label.width / 2;
  return {
    width: cardWidth,
    height: cardHeight,
    left: Math.max(6, Math.min(width - cardWidth - 6, center - cardWidth / 2)) - label.left,
    top: above > below ? -cardHeight - 6 : 50,
  };
}

function SpatialThumbnail({ label, active, viewport }: { label: SpatialLabel; active: boolean; viewport: Viewport }) {
  const { locale } = i18n.useI18n();
  const [ready, setReady] = useState(false);
  const [step, setStep] = useState(0);
  const markers = label.groups.slice(0, 4).flatMap(group => group.markers).sort((a, b) => b.ts - a.ts).slice(0, 4);
  const first = captureId(markers[0]);
  useEffect(() => {
    // Do not start fetching fresh originals for every pixel crossed on a pan.
    setReady(false);
    const timer = window.setTimeout(() => setReady(true), 180);
    return () => window.clearTimeout(timer);
  }, [first]);
  useEffect(() => {
    if (!active) { setStep(0); return; }
    if (markers.length < 2 || window.matchMedia("(prefers-reduced-motion: reduce)").matches) return;
    let index = 0;
    const interval = window.setInterval(() => {
      if (document.hidden) return;
      setStep(++index);
      if (index >= markers.length - 1) window.clearInterval(interval);
    }, 1800);
    return () => window.clearInterval(interval);
  }, [active, markers.length, first]);
  const marker = markers[active ? step % markers.length : 0];
  return <span className="spatialThumbnail" aria-hidden="true">
    {active && label.preview && (markers.length > 1 ? <span>{step % markers.length + 1}/{markers.length}</span> : <Icon name="image" />)}
    {ready && <span className={active ? "spatialPreview" : "spatialMiniature"}
      style={active ? previewBounds(label, viewport) : undefined}>
      <CaptureImage key={captureId(marker)} capture={marker} />
      {active && <span>
        {marker.camera_name || marker.camera_id || marker.pipeline_name}
        <time>{new Date(marker.ts * 1000).toLocaleTimeString(locale)}</time>
      </span>}
    </span>}
  </span>;
}

function SpatialMarker({ label, open, viewport }: { label: SpatialLabel; open: () => void; viewport: Viewport }) {
  const { t, locale } = i18n.useI18n();
  const pointer = useRef<{ x: number; y: number }>();
  const [active, setActive] = useState(false);
  const count = label.count.toLocaleString(locale);
  const display = label.count < 10000 ? count : label.count.toLocaleString(locale, { notation: "compact", maximumFractionDigits: 1 });
  const description = display !== count ? t("spatial.count", { count }) : undefined;
  const title = [t("spatial." + label.origin), t(label.count === 1 ? "spatial.one" : "spatial.count", { count: display }),
    label.groups.length > 1 ? t("spatial.locations", { count: label.groups.length }) : label.groups[0].markers[0].camera_name || label.groups[0].markers[0].camera_id,
  ].filter(Boolean).join(" · ");
  return <button type="button" className="spatialCaptureMarker" data-viewport-marker="" data-origin={label.origin} data-preview={label.preview}
    aria-label={title} aria-description={description} aria-haspopup="dialog" title={active ? undefined : description ?? title}
    style={{ top: label.top, left: label.left, width: label.width }}
    onPointerEnter={event => { if (event.pointerType === "mouse") setActive(true); }}
    onPointerLeave={() => setActive(false)}
    onFocus={event => { if (event.target.matches(":focus-visible")) setActive(true); }}
    onBlur={() => setActive(false)}
    onPointerDown={event => { pointer.current = { x: event.clientX, y: event.clientY }; }}
    onKeyDown={event => { event.stopPropagation(); if (event.key === "Escape") setActive(false); }}
    onClick={event => {
      event.stopPropagation();
      if (event.detail && pointer.current && Math.hypot(pointer.current.x - event.clientX, pointer.current.y - event.clientY) > 8) return;
      setActive(false);
      event.currentTarget.focus({ preventScroll: true });
      open();
    }}>
    {(label.preview || active) && <SpatialThumbnail label={label} active={active} viewport={viewport} />}
    <Icon name={label.origin === "position" ? "location-dot" : "video"} />
    <span>{display}</span>
  </button>;
}

export function SpatialMarkers({ project, width, height, controls = [], obstacles = [], moving }: {
  moving?: boolean;
  project: SpatialProject; width: number; height: number;
  obstacles?: Obstacle[];
  controls?: { screenX: number; screenY: number }[];
}) {
  const layer = useContext(SpatialContext);
  const root = useRef<HTMLDivElement>(null);
  const [reserved, setReserved] = useState<Obstacle[]>([]);
  const enabled = Boolean(layer?.points.length && width && height);
  useLayoutEffect(() => {
    const container = root.current;
    const screen = container?.closest(".screenRoot");
    if (!enabled || !container || !screen) return;
    // Remeasure after wrapping, opening the rail, or adding the recenter button during a pan.
    function measure() {
      const origin = container!.getBoundingClientRect();
      const chrome = screen!.querySelectorAll(
        ".overlayTopRight > button, .overlayLeft, .viewportRecenter, .geographicRecenter, .geographicOptions, .leaflet-control, .notificationFrameButton",
      );
      setReserved(Array.from(chrome, element => {
        const rect = element.getBoundingClientRect();
        return { left: rect.left - origin.left, right: rect.right - origin.left, top: rect.top - origin.top, bottom: rect.bottom - origin.top };
      }));
    }
    const observer = new ResizeObserver(measure);
    for (const element of Array.from(screen.querySelectorAll(".overlayTopRight, .overlayLeft, .viewportRecenter, .geographicRecenter, .notificationFrameButton"))) {
      observer.observe(element);
    }
    observer.observe(container);
    const changes = new MutationObserver(records => {
      if (records.some(record => Array.from(record.addedNodes).concat(Array.from(record.removedNodes)).some(node =>
        node instanceof Element && node.matches(".geographicRecenter, .notificationFrameButton")))) measure();
    });
    if (container.parentElement) changes.observe(container.parentElement, { childList: true });
    measure();
    return () => { observer.disconnect(); changes.disconnect(); };
  }, [enabled]);
  if (!enabled || !layer) return null;
  const avoid = controls.map(control => controlObstacle(control)).concat(reserved, obstacles);
  const labels = spatialLabels(layer.points, project, width, height, avoid);
  return <div className="spatialCaptures" ref={root} style={moving ? { visibility: "hidden" } : undefined}>
    <svg width={width} height={height} aria-hidden="true">
      {labels.map(label => <g key={label.groups[0].id} data-origin={label.origin}>
        <line x1={label.x} y1={label.y} x2={label.left + label.width / 2} y2={label.top + 22} />
        <circle cx={label.x} cy={label.y} r={4} />
      </g>)}
    </svg>
    {labels.map(label => <SpatialMarker key={label.groups[0].id} label={label} viewport={{ width, height }}
      open={() => layer.show(label.origin, label.groups)} />)}
  </div>;
}
