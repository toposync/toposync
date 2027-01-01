import type { PipelineTelemetryNumericPoint } from "../../../util/api";
import type { MetricTarget } from "./telemetryMetrics";

export type MetricSeries = MetricTarget & {
  color: string;
  points: PipelineTelemetryNumericPoint[];
  bucketSeconds: number;
};

export type TimeWindow = { start: number; end: number };
export type CaptureBin = TimeWindow & { index: number; count: number };

// Histogram bounds differ by metric. Durations share one axis, including the full visible band.
export function durationAxisMaximum(series: MetricSeries[], range: TimeWindow): number | undefined {
  let peak: number | undefined;
  for (const item of series) {
    if (item.unit !== "ms") continue;
    for (const point of item.points) {
      if (point.bucket_start_s >= range.start && point.bucket_start_s < range.end) {
        peak = Math.max(peak ?? 0, point.max);
      }
    }
  }
  if (peak === undefined) return undefined;
  // Four divisions, with fractional ticks only for short durations.
  return peak < 4 ? Math.max(1, Math.ceil(peak)) : Math.ceil(peak / 4) * 4;
}

export function captureBins(counts: number[], range: TimeWindow): CaptureBin[] {
  const boundary = (index: number) =>
    index === counts.length ? range.end : range.start + ((range.end - range.start) * index) / counts.length;
  return counts.flatMap((count, index) =>
    count > 0 ? [{ index, count, start: boundary(index), end: boundary(index + 1) }] : [],
  );
}

// The square root preserves contrast between low-volume groups when a single peak dominates.
export function captureTone(count: number, minimum: number, maximum: number) {
  const ratio = maximum === minimum ? 0.5 : Math.sqrt(clamp01((count - minimum) / (maximum - minimum)));
  const rgb = [32, 68, 91].map((dark, i) => Math.round(dark + ([95, 255, 205][i] - dark) * ratio));
  const luminance = rgb.reduce((sum, channel, i) =>
    sum + [0.2126, 0.7152, 0.0722][i] * ((channel / 255 + 0.055) / 1.055) ** 2.4, 0);
  return { backgroundColor: "rgb(" + rgb.join(",") + ")", color: luminance > 0.179 ? "#000" : "#fff" };
}

export function constrainWindow(full: TimeWindow, start: number, end: number, minimumSpan = 60): TimeWindow {
  const span = Math.min(full.end - full.start, Math.max(minimumSpan, end - start));
  const left = Math.min(full.end - span, Math.max(full.start, (start + end - span) / 2));
  return { start: left, end: left + span };
}

export function timeTicks(range: TimeWindow, width: number): number[] {
  const span = range.end - range.start;
  const desired = span / Math.max(2, width / (span < 180 ? 76 : 54));
  const step = [1, 2, 5, 10, 15, 30, 60, 120, 300, 600, 900, 1800, 3600, 7200, 10800, 21600, 43200,
    86400, 172800, 259200, 604800].find(value => value >= desired) ?? Math.ceil(desired / 86400) * 86400;
  const shift = new Date(range.start * 1000).getTimezoneOffset() * 60;
  const first = Math.ceil((range.start - shift) / step) * step + shift;
  const times: number[] = [];
  for (let at = first; at < range.end; at += step) times.push(at);
  return times;
}

const METRIC_SERIES_COLORS = [
  "#4f9dff",
  "#ff7a59",
  "#34c98a",
  "#b06bff",
  "#ffb13d",
  "#ec5d8e",
  "#26c5d8",
  "#c9d23a",
  "#ff5e7e",
  "#7c8cff",
  "#52d3a4",
  "#f57aaa",
  "#36a3ff",
  "#ffd166",
  "#9a7bff",
  "#5ed4c6",
  "#ff8c42",
  "#a3e048",
  "#e26ad6",
  "#5b9aff",
  "#ff6b6b",
  "#74e09a",
  "#cc7aff",
  "#ffae73",
];
export function clamp01(value: number): number {
  if (!Number.isFinite(value)) return 0;
  return Math.max(0, Math.min(1, value));
}

export function metricAccentColor(index: number): string {
  return METRIC_SERIES_COLORS[((index % METRIC_SERIES_COLORS.length) + METRIC_SERIES_COLORS.length) % METRIC_SERIES_COLORS.length];
}

export function buildLinePath(points: PipelineTelemetryNumericPoint[], x: (ts: number) => number, y: (value01: number) => number, min: number, max: number): string {
  const span = Math.max(1e-9, max - min);
  return points
    .map((point, index) => {
      const nx = x(point.bucket_start_s);
      const ny = y((point.avg - min) / span);
      return `${index === 0 ? "M" : "L"} ${nx.toFixed(2)} ${ny.toFixed(2)}`;
    })
    .join(" ");
}

export function buildBandPath(points: PipelineTelemetryNumericPoint[], x: (ts: number) => number, y: (value01: number) => number, min: number, max: number): string {
  if (points.length < 2) return "";
  const span = Math.max(1e-9, max - min);
  const top = points
    .map((point, index) => {
      const nx = x(point.bucket_start_s);
      const ny = y((point.max - min) / span);
      return `${index === 0 ? "M" : "L"} ${nx.toFixed(2)} ${ny.toFixed(2)}`;
    })
    .join(" ");
  const bottom = points
    .slice()
    .reverse()
    .map((point) => {
      const nx = x(point.bucket_start_s);
      const ny = y((point.min - min) / span);
      return `L ${nx.toFixed(2)} ${ny.toFixed(2)}`;
    })
    .join(" ");
  return `${top} ${bottom} Z`;
}

// A timestamp belongs to [bucket start, next bucket), never the nearest future sample.
export function sampleAt({ points, bucketSeconds }: MetricSeries, time: number) {
  let low = 0;
  let high = points.length - 1;
  while (low <= high) {
    const middle = (low + high) >> 1;
    const start = points[middle].bucket_start_s;
    if (time < start) high = middle - 1;
    else if (time >= start + bucketSeconds) low = middle + 1;
    else return points[middle];
  }
  return undefined;
}

export function splitIntoSegments(points: PipelineTelemetryNumericPoint[], bucketSeconds: number): PipelineTelemetryNumericPoint[][] {
  if (points.length <= 0) return [];
  const out: PipelineTelemetryNumericPoint[][] = [];
  const gapThreshold = bucketSeconds > 0 ? bucketSeconds * 1.5 : 0;
  let cur: PipelineTelemetryNumericPoint[] = [];

  for (const point of points) {
    if (cur.length === 0) {
      cur = [point];
      continue;
    }
    const prev = cur[cur.length - 1];
    const dt = Number(point.bucket_start_s) - Number(prev.bucket_start_s);
    if (gapThreshold > 0 && dt > gapThreshold) {
      out.push(cur);
      cur = [point];
      continue;
    }
    cur.push(point);
  }
  if (cur.length) out.push(cur);
  return out;
}
