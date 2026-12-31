import { useEffect, useState } from "react";
import { getPipelineTelemetryNumeric, getPipelinesTelemetryNumericOverview, isAbortError } from "../../../util/api";
import { listCaptures } from "../../../util/captures";
import { activityNow, activeTimeRange, type NotificationTimeRange } from "../../../util/notificationPeriod";
import type { MetricTarget } from "./telemetryMetrics";
import { metricAccentColor, type MetricSeries, type TimeWindow } from "./telemetryScale";

export type TimelineSource = {
  targets: MetricTarget[];
  pipelineNames: string[];
  timeRange?: NotificationTimeRange;
  live?: boolean;
  activeNotificationId?: string | null;
  // Only the editor requests a metric for a specific node instead of the winning series.
  diagnosticSeconds?: number;
};

type Snapshot = {
  range?: TimeWindow;
  series: MetricSeries[];
  bucketSeconds?: number[];
  partial: boolean;
  error: boolean;
  updated: number;
};

async function loadSeries(source: TimelineSource, signal: AbortSignal): Promise<Snapshot> {
  const { targets, pipelineNames, diagnosticSeconds } = source;
  const now = activityNow();
  if (source.activeNotificationId) {
    // Numeric samples are aggregated across events. Only linked captures identify this alert.
    const page = await listCaptures({ notificationId: source.activeNotificationId, limit: 1, signal });
    const first = page.earliest_ts;
    const last = page.markers[0]?.ts;
    const snapshot = { series: [], partial: page.partial, error: false, updated: now };
    if (first == null || last == null) return snapshot;
    // Leave room at both ends, including when just one image was retained.
    const padding = Math.max(2, (last - first) * 0.04);
    return { ...snapshot, range: { start: Math.max(0, first - padding), end: last + padding } };
  }
  const period = activeTimeRange(source.timeRange, now);
  const end = period && !source.live ? period.createdBefore : Math.min(period?.createdBefore ?? Infinity, now / 1000);
  const requestedStart = diagnosticSeconds ? end - diagnosticSeconds : period?.createdAfter;
  const [numeric, captures] = await Promise.allSettled([
    !targets.length ? [] : diagnosticSeconds
      ? Promise.all(targets.map(target => getPipelineTelemetryNumeric(
          pipelineNames[0], target.nodeId, target.metricId, 5000, diagnosticSeconds, signal,
        )))
      : getPipelinesTelemetryNumericOverview({
          pipelineNames, metricIds: targets.map(target => target.metricId), aggregation: "max",
          pointLimit: 5000, createdAfter: requestedStart, createdBefore: end, signal,
        }).then(data => data.series),
    requestedStart == null
      ? listCaptures({ pipelineNames, createdBefore: end, limit: 1, signal }).then(page => page.earliest_ts)
      : null,
  ]);
  const samples = numeric.status === "fulfilled" ? numeric.value : [];
  const error = numeric.status === "rejected" || captures.status === "rejected";
  const series: MetricSeries[] = [];
  let first = captures.status === "fulfilled" ? captures.value ?? end : end;
  let partial = false;
  for (const [index, target] of targets.entries()) {
    const sample = diagnosticSeconds ? samples[index] : samples.find(item => item.metric_id === target.metricId.trim().toLowerCase());
    if (!sample || !Array.isArray(sample.points)) continue;
    if (sample.window_seconds > 0 && (requestedStart ?? first) < now / 1000 - sample.window_seconds - sample.bucket_seconds) {
      partial = true;
    }
    const points = sample.points.filter(point => point.count > 0 && point.bucket_start_s < end
      && (requestedStart == null || point.bucket_start_s >= requestedStart));
    if (!points.length) continue;
    first = Math.min(first, points[0].bucket_start_s);
    series.push({ ...target, color: metricAccentColor(index), points, bucketSeconds: sample.bucket_seconds });
  }
  const start = requestedStart ?? Math.min(first, end - 60);
  const bucketSeconds = Array.from(new Set(samples.map(item => item.bucket_seconds).filter(seconds => seconds > 0)));
  return { series, bucketSeconds, range: { start, end }, partial, error, updated: now };
}

export function useTimelineSeries(
  { targets, pipelineNames, timeRange, diagnosticSeconds, live, activeNotificationId }: TimelineSource,
  visible: boolean,
  paused: boolean,
  refresh: number,
) {
  const [tick, setTick] = useState(0);
  const [error, setError] = useState(false);
  const [loading, setLoading] = useState(true);
  const [snapshot, setSnapshot] = useState<Snapshot | null>(null);
  // MetricsTimeline is keyed by the query. Editor updates with equal inputs must not restart requests.
  const [source] = useState(() => ({ targets, pipelineNames, timeRange, diagnosticSeconds, live, activeNotificationId }));

  useEffect(() => {
    if (!visible) return;
    const controller = new AbortController();
    setLoading(true);
    setError(false);
    const timer = window.setTimeout(() => {
      loadSeries(source, controller.signal).then(next => {
        if (!controller.signal.aborted) setSnapshot(next);
      }).catch(reason => {
        if (controller.signal.aborted || isAbortError(reason)) return;
        setError(true);
        setSnapshot(null);
      }).finally(() => { if (!controller.signal.aborted) setLoading(false); });
    }, source.diagnosticSeconds ? 120 : 0);
    return () => { window.clearTimeout(timer); controller.abort(); };
  }, [source, visible, tick, refresh]);

  useEffect(() => {
    if (!visible || !live || paused || loading) return;
    const timer = window.setInterval(() => {
      if (!document.hidden) setTick(value => value + 1);
    }, 15_000);
    return () => window.clearInterval(timer);
  }, [live, visible, paused, loading]);

  return { snapshot, error: error || snapshot?.error, loading };
}

export function useCaptureCounts(range: TimeWindow | undefined, pipelineNames: string[], count: number, zoomRefresh?: number, notificationId?: string) {
  const [result, setResult] = useState<{ range: TimeWindow; counts: number[]; partial: boolean; error: boolean; full: boolean }>();
  useEffect(() => {
    if (!range || count <= 0) return;
    const full = zoomRefresh == null;
    const controller = new AbortController();
    const timer = window.setTimeout(() => {
      listCaptures({ mode: "bins", bins: count, notificationId, pipelineNames, createdAfter: range.start, createdBefore: range.end, signal: controller.signal })
        .then(page => {
          if (!controller.signal.aborted) setResult({ range, counts: page.bins, partial: page.partial, error: false, full });
        }).catch(reason => {
          if (!controller.signal.aborted && !isAbortError(reason)) setResult({ range, counts: [], partial: false, error: true, full });
        });
    }, full ? 0 : 90);
    return () => { controller.abort(); window.clearTimeout(timer); };
  }, [range, pipelineNames, count, zoomRefresh, notificationId]);
  // A live refresh keeps the previous rail on screen until the next counts arrive.
  const refreshing = range && zoomRefresh == null && result?.full && result.counts.length === count;
  return refreshing || result?.range === range ? result : undefined;
}
