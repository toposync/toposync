import React, { useEffect, useMemo, useRef, useState } from "react";
import { i18n } from "../../../util/i18n";
import {
  buildBandPath, buildLinePath, captureTone, clamp01, durationAxisMaximum, sampleAt, splitIntoSegments, timeTicks,
  type MetricSeries, type TimeWindow,
} from "./telemetryScale";

type Props = {
  series: MetricSeries[];
  width: number;
  range: TimeWindow;
  highlight?: TimeWindow;
  counts?: number[];
  captureOnly?: boolean;
  bucketSeconds?: number;
  descriptionId?: string;
  onZoom: (start: number, end: number) => void;
  onInspect: (time: number, pin: boolean) => void;
  pan: boolean;
};

type Gesture =
  | { kind: "drag"; start: number; current: number }
  | { kind: "pinch"; center: number; distance: number; scale: number };

function Curve({ series, range, width, height, durationMax }: Pick<Props, "range" | "width"> & {
  series: MetricSeries; height: number; durationMax?: number;
}) {
  const { points, color, bucketSeconds } = series;
  const minimum = durationMax === undefined ? series.minimum : 0;
  const maximum = durationMax ?? series.maximum;
  const x = (time: number) => width * (time - range.start) / (range.end - range.start);
  const y = (fraction: number) => 8 + (1 - clamp01(fraction)) * (height - 16);
  const ordinate = (value: number) => y((value - minimum) / Math.max(1e-9, maximum - minimum));
  const visible = points.filter(point =>
    point.bucket_start_s >= range.start && point.bucket_start_s < range.end);
  return (
    <g>
      {splitIntoSegments(visible, bucketSeconds).map(segment => {
        const first = segment[0];
        return segment.length === 1 ? (
          <g key={first.bucket_start_s}>
            <line x1={x(first.bucket_start_s)} x2={x(first.bucket_start_s)}
              y1={ordinate(first.min)} y2={ordinate(first.max)} stroke={color} strokeWidth={3} />
            <circle cx={x(first.bucket_start_s)} cy={ordinate(first.avg)} r={3} fill={color} />
          </g>
        ) : (
          <g key={first.bucket_start_s}>
            <path d={buildBandPath(segment, x, y, minimum, maximum)} fill={color} fillOpacity={0.18} />
            <path d={buildLinePath(segment, x, y, minimum, maximum)} stroke={color} strokeWidth={2} fill="none" />
            {range.end - range.start <= 900 && segment.map(point =>
              <circle key={point.bucket_start_s} cx={x(point.bucket_start_s)} cy={ordinate(point.avg)} r={2.5} fill={color} />)}
          </g>
        );
      })}
    </g>
  );
}

export function TelemetryPlot({ series, width, range, highlight, counts, captureOnly, bucketSeconds, descriptionId, onZoom, onInspect, pan }: Props): React.ReactElement {
  const { t, locale } = i18n.useI18n();
  const height = width < 260 ? 120 : width < 510 ? 148 : 234;
  const span = range.end - range.start;
  const firstComplete = bucketSeconds ? Math.ceil(range.start / bucketSeconds) * bucketSeconds : range.start;
  const lastStart = bucketSeconds ? Math.floor(range.end / bucketSeconds) * bucketSeconds : range.end;
  const panel = useRef<HTMLDivElement>(null);
  const [cursor, setCursor] = useState<number | null>(null);
  const pointers = useRef(new Map<number, number>());
  const [gesture, setGesture] = useState<Gesture | null>(null);
  const hideTimer = useRef<number>();
  const decimal = useMemo(() => new Intl.NumberFormat(locale, { maximumFractionDigits: 4 }), [locale]);
  const ticks = useMemo(() => timeTicks(range, width), [range, width]);
  const durationMax = useMemo(() => durationAxisMaximum(series, range), [series, range]);
  const showPercent = !captureOnly && (durationMax === undefined || series.some(item => item.unit !== "ms"));
  const volume = captureOnly ? counts ?? [] : [];
  const minimum = Math.min(...volume.filter(value => value > 0));
  const maximum = Math.max(1, ...volume);
  const steps = Math.min(4, maximum);
  const levels = captureOnly ? Array.from({ length: steps + 1 }, (_, i) => Math.round(i * maximum / steps)) : [0, 25, 50, 75, 100];
  const y = (value: number) => height - 8 - value / (captureOnly ? maximum : 100) * (height - 16);
  const tickStep = ticks.length > 1 ? ticks[1] - ticks[0] : span;
  const multiDay = new Date(range.start * 1000).toDateString() !== new Date(range.end * 1000 - 1).toDateString();
  const date = useMemo(() => new Intl.DateTimeFormat(locale, { day: "2-digit", month: "2-digit" }), [locale]);
  const clock = useMemo(() => new Intl.DateTimeFormat(locale, {
    hour: "2-digit", minute: "2-digit", second: tickStep < 60 ? "2-digit" : undefined, hourCycle: "h23",
  }), [locale, tickStep]);
  // A crosshair update must not regenerate up to 5,000 samples per series.
  const curves = useMemo(() => series.map(item => (
    <Curve key={item.seriesKey} series={item} range={range} width={width} height={height}
      durationMax={item.unit === "ms" ? durationMax : undefined} />
  )), [series, range, width, height, durationMax]);
  const timeAt = (fraction: number) => range.start + fraction * span;

  useEffect(() => {
    const element = panel.current;
    if (!element) return;
    const wheel = (event: WheelEvent) => {
      if (!event.shiftKey || !event.deltaY && !event.deltaX) return;
      event.preventDefault();
      const center = range.start + span * clamp01((event.clientX - element.getBoundingClientRect().left) / width);
      const factor = (event.deltaY || event.deltaX) > 0 ? 1.3 : 1 / 1.3;
      onZoom(center + (range.start - center) * factor, center + (range.end - center) * factor);
    };
    element.addEventListener("wheel", wheel, { passive: false });
    return () => element.removeEventListener("wheel", wheel);
  }, [onZoom, range, width, span]);

  useEffect(() => {
    pointers.current.clear();
    setCursor(null);
    setGesture(null);
    return () => window.clearTimeout(hideTimer.current);
  }, [range]);

  function position(event: React.PointerEvent<HTMLDivElement>) {
    return clamp01((event.clientX - event.currentTarget.getBoundingClientRect().left) / width);
  }
  function begin(event: React.PointerEvent<HTMLDivElement>) {
    if (event.button !== 0 || pointers.current.size >= 2) return;
    window.clearTimeout(hideTimer.current);
    event.currentTarget.setPointerCapture(event.pointerId);
    const x = position(event);
    pointers.current.set(event.pointerId, x);
    if (pointers.current.size === 1) {
      setGesture({ kind: "drag", start: x, current: x });
    } else {
      const [a, b] = [...pointers.current.values()];
      setGesture({ kind: "pinch", center: (a + b) / 2, distance: Math.abs(a - b), scale: 1 });
    }
    setCursor(null);
  }
  function move(event: React.PointerEvent<HTMLDivElement>) {
    const x = position(event);
    if (gesture && pointers.current.has(event.pointerId)) {
      pointers.current.set(event.pointerId, x);
      if (gesture.kind === "drag") setGesture({ ...gesture, current: x });
      else {
        const [a, b] = [...pointers.current.values()];
        setGesture({ ...gesture, scale: Math.max(0.05, gesture.distance) / Math.max(0.05, Math.abs(a - b)) });
      }
    } else if (event.pointerType !== "touch" && !event.buttons) {
      setCursor(x);
      onInspect(timeAt(x), false);
    }
  }
  function cancel() {
    pointers.current.clear();
    setGesture(null);
    setCursor(null);
  }
  function finish(event: React.PointerEvent<HTMLDivElement>) {
    if (!gesture || !pointers.current.has(event.pointerId)) return;
    cancel();
    if (gesture.kind === "pinch") {
      const { center, scale } = gesture;
      onZoom(timeAt(center * (1 - scale)), timeAt(center + (1 - center) * scale));
      return;
    }
    const x = position(event);
    const dx = x - gesture.start;
    if (Math.abs(dx * width) < 8) {
      setCursor(x);
      onInspect(timeAt(x), true);
      if (event.pointerType === "touch") hideTimer.current = window.setTimeout(() => setCursor(null), 2500);
    } else if (pan) {
      onZoom(range.start - dx * span, range.end - dx * span);
    } else {
      onZoom(timeAt(Math.min(x, gesture.start)), timeAt(Math.max(x, gesture.start)));
    }
  }
  const percent = (time: number) => (time - range.start) / span * 100 + "%";
  const samples = cursor == null ? [] : series.flatMap(item => {
    const point = sampleAt(item, timeAt(cursor));
    return point && point.bucket_start_s >= range.start && point.bucket_start_s < range.end ? [{ item, point }] : [];
  });
  const count = cursor != null && counts?.length ? counts[Math.min(counts.length - 1, Math.floor(cursor * counts.length))] : undefined;
  const tooltip = cursor == null ? "" : new Date(timeAt(cursor) * 1000).toLocaleString(locale)
    + (count == null ? "" : " · " + (count === 1 ? t("core.metrics.one") : t("core.metrics.many", { count: count.toLocaleString(locale) })));
  const overlay = gesture?.kind === "drag" && !pan ? {
    start: timeAt(Math.min(gesture.start, gesture.current)), end: timeAt(Math.max(gesture.start, gesture.current)),
  } : highlight;
  const transform = gesture?.kind === "pinch"
    ? "translate(" + gesture.center * width + " 0) scale(" + (1 / gesture.scale) + " 1) translate(" + (-gesture.center * width) + " 0)"
    : gesture?.kind === "drag" && pan ? "translate(" + ((gesture.current - gesture.start) * width) + " 0)" : undefined;

  return (
    <div ref={panel} className={"metricsPlot" + (pan ? " isPan" : "")}
      style={{ marginBottom: multiDay && tickStep < 86400 ? 38 : 26 }}
      onPointerDown={begin} onPointerMove={move} onPointerUp={finish} onPointerCancel={cancel}
      onPointerLeave={event => { if (event.pointerType === "mouse") setCursor(null); }}
      role="slider" tabIndex={0} aria-describedby={descriptionId} aria-label={t(captureOnly ? "core.metrics.focus" : "core.ui.pipelines.telemetry.overview.title")}
      aria-valuemin={range.start} aria-valuemax={range.end} aria-valuenow={timeAt(cursor ?? 0)}
      aria-valuetext={tooltip + samples.map(({ item, point }) => " " + item.label + " " + decimal.format(point.avg)).join("")}
      onFocus={event => {
        if (!event.currentTarget.matches(":focus-visible")) return;
        setCursor(0);
        onInspect(range.start, false);
      }}
      onBlur={() => setCursor(null)}
      onKeyDown={event => {
        const x = cursor ?? 0;
        const step = Math.min(1, Math.max(1 / width, Math.min(60, span / 10) / span));
        const direction = ["ArrowDown", "ArrowLeft"].includes(event.key) ? -1 : ["ArrowUp", "ArrowRight"].includes(event.key) ? 1 : 0;
        if (direction || event.key === "Home" || event.key === "End") {
          event.preventDefault(); event.stopPropagation();
          const next = event.key === "Home" ? 0 : event.key === "End" ? 1 : clamp01(x + step * direction);
          setCursor(next);
          onInspect(timeAt(next), false);
        } else if (event.key === "Enter") { onInspect(timeAt(x), true); }
      }}>
      <svg className="pipelinesTelemetryTimeline" viewBox={`0 0 ${width} ${height}`} preserveAspectRatio="none" aria-hidden="true">
        {levels.map(value => <line key={value} x1={0} y1={y(value)} x2={width} y2={y(value)} className="pipelinesTelemetryAxis" />)}
        {ticks.map(time => <line key={time} x1={percent(time)} x2={percent(time)} y1={8} y2={height - 8} className="pipelinesTelemetryAxis" />)}
        <g transform={transform}>
          {curves}
          {volume.map((value, index) => value > 0 && <rect className="metricsCaptureBar" key={index}
            x={(index + .15) * width / volume.length} width={.7 * width / volume.length}
            y={y(value)} height={y(0) - y(value)} rx={2}
            fill={captureTone(value, minimum, maximum).backgroundColor} />)}
        </g>
      </svg>
      {durationMax !== undefined && levels.map(value => <span key={value} className="metricsValueLabel isDuration"
        style={{ top: y(value) }}>{decimal.format(value * durationMax / 100)} ms</span>)}
      {(captureOnly || showPercent) && levels.map(value => <span key={value}
        className={"metricsValueLabel" + (durationMax === undefined ? "" : " isSecondary")}
        style={{ top: y(value) }}>{captureOnly ? value : value + "%"}</span>)}
      {ticks.map(time => <span key={time} className="metricsTimeLabel" style={{ left: percent(time) }}>
        {tickStep < 86400 && clock.format(time * 1000)}
        {(multiDay || tickStep >= 86400) && <span>{date.format(time * 1000)}</span>}
      </span>)}
      {firstComplete > range.start && <span className="metricsEdge" style={{ left: 0, width: percent(Math.min(firstComplete, range.end)) }} />}
      {lastStart >= range.start && lastStart < range.end && <span className="metricsEdge" style={{ right: 0, left: percent(lastStart) }} />}
      {overlay && <span className="metricsHighlight" style={{ left: percent(overlay.start), right: 100 - (overlay.end - range.start) / span * 100 + "%" }} />}
      {cursor != null && <>
        <span className="metricsCrosshair" style={{ left: cursor * 100 + "%" }} />
        <div className="pipelinesTelemetryHoverTooltip" style={{ [cursor > 0.5 ? "right" : "left"]: 0 }}>
          <span className="pipelinesTelemetryHoverTime">{tooltip}</span>
          {samples.map(({ item, point }) => (
            <div key={item.seriesKey} className="pipelinesTelemetryHoverRow">
              <span className="pipelinesTelemetryHoverSwatch" style={{ backgroundColor: item.color }} />
              <div className="pipelinesTelemetryHoverRowText">
                <span>{item.label} · {decimal.format(point.avg)}</span>
                <span className="pipelinesTelemetryHoverRowStats">
                  {t("core.ui.pipelines.telemetry.total_min")} {decimal.format(point.min)} · {t("core.ui.pipelines.telemetry.total_max")} {decimal.format(point.max)}
                </span>
              </div>
            </div>
          ))}
        </div>
      </>}
    </div>
  );
}
