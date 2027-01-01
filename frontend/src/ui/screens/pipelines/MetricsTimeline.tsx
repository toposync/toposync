import React, { useCallback, useEffect, useId, useLayoutEffect, useMemo, useRef, useState } from "react";
import { i18n } from "../../../util/i18n";
import type { Capture } from "../../../util/captures";
import { Icon } from "../../Icon";
import { CaptureBrowser, type CaptureBrowserProps, type CaptureReadingState } from "../../activity/CaptureBrowser";
import { TelemetryPlot } from "./TelemetryPlot";
import { captureBins, captureTone, constrainWindow, type CaptureBin, type TimeWindow } from "./telemetryScale";
import { useCaptureCounts, useTimelineSeries, type TimelineSource } from "./useTelemetryTimeline";
import "./telemetryTimeline.css";

type Pin = { time: number; exact: boolean; divisions: number };
type GalleryReading = CaptureReadingState & { panelTop?: number };
export type MetricsReadingState = {
  pipelineNames?: string[];
  timeline?: { scope: string; zoom?: TimeWindow; pin?: Pin; hidden: Set<string>; gallery: GalleryReading };
};

type NotificationLink = Pick<CaptureBrowserProps, "onOpenNotification" | "activeNotificationId">;
type Props = TimelineSource & NotificationLink & {
  onApplyRange?: (startSeconds: number, endSeconds: number) => void;
  externalRefreshNonce?: number;
  suspended?: boolean;
  readingState?: MetricsReadingState;
};

function IconButton({ icon, label, ...props }: { icon: string; label: string } & React.ButtonHTMLAttributes<HTMLButtonElement>) {
  return <button className="iconButton" type="button" title={label} aria-label={label} {...props}><Icon name={icon} /></button>;
}

function MeasurementGallery({ bin, pipelineNames, pinned, position, size, move, toggle, ...link }: NotificationLink & {
  bin: CaptureBin;
  readingState?: CaptureReadingState;
  refreshRevision: number;
  pipelineNames: string[];
  pinned: boolean;
  position: number;
  size: number;
  move: (offset: number) => void;
  toggle: () => void;
  onCaptureFocus: (item: Capture, expanded: boolean) => void;
}) {
  const { t, locale } = i18n.useI18n();
  const gallery = useRef<HTMLDivElement>(null);
  useLayoutEffect(() => {
    const element = gallery.current;
    const panel = element?.closest<HTMLElement>(".activityMetrics");
    if (!pinned || !element || !panel) return;
    // A rotation can move the entire pinned gallery below the outer scrollport.
    // Follow the reader only while the gallery was visible, not after scrolling back to the chart.
    let reading = true;
    let width = panel.clientWidth;
    let height = panel.clientHeight;
    const remember = () => {
      // Browser scroll anchoring can fire before ResizeObserver on orientation changes.
      if (width !== panel.clientWidth || height !== panel.clientHeight) return;
      reading = element.getBoundingClientRect().top < panel.getBoundingClientRect().bottom;
    };
    const reveal = () => {
      width = panel.clientWidth;
      height = panel.clientHeight;
      if (!reading || panel.querySelector(".metricsCard :focus-visible")) return;
      const bounds = panel.getBoundingClientRect();
      const gallery = element.getBoundingClientRect();
      const visible = bounds.bottom - gallery.top;
      const needed = Math.min(height, gallery.height);
      if (gallery.top < bounds.top) panel.scrollTop += gallery.top - bounds.top;
      else if (visible < needed) panel.scrollTop += needed - visible;
    };
    const resize = new ResizeObserver(reveal);
    resize.observe(panel);
    resize.observe(element.parentElement!);
    panel.addEventListener("scroll", remember);
    return () => { resize.disconnect(); panel.removeEventListener("scroll", remember); };
  }, [pinned]);
  const range = useMemo(() => ({
    createdAfter: bin.start, createdBefore: bin.end, timezone: Intl.DateTimeFormat().resolvedOptions().timeZone,
  }), [bin.start, bin.end]);
  const [pageRange, setPageRange] = useState<typeof range>(range);
  useEffect(() => {
    // Hovering across the entire timeline should not request an image page per pixel.
    if (pageRange === range) return;
    if (pinned) { setPageRange(range); return; }
    const timer = window.setTimeout(() => setPageRange(range), 160);
    return () => window.clearTimeout(timer);
  }, [range, pinned, pageRange]);
  const format = new Intl.DateTimeFormat(locale, bin.end - bin.start < 1 ? {
    hour: "2-digit", minute: "2-digit", second: "2-digit", fractionalSecondDigits: 3, hourCycle: "h23",
  } : { timeStyle: "medium", dateStyle: new Date(bin.start * 1000).toDateString() === new Date(bin.end * 1000).toDateString() ? undefined : "short" });
  return (
    <div className="metricsGallery" ref={gallery}>
      <div className="metricsGalleryBar">
        <div>
          <strong>{bin.count === 1 ? t("core.metrics.one") : t("core.metrics.many", { count: bin.count.toLocaleString(locale) })}</strong>
          <span className="metricsPinned"> · {pinned ? t("core.metrics.pinned") : t("core.metrics.preview")}</span>
          <div className="metricsTimes">{format.format(bin.start * 1000)} – {format.format(bin.end * 1000)}</div>
        </div>
        <div className="metricsButtons">
          <IconButton icon="chevron-left" disabled={position === 0}
            label={t("core.ui.pipelines.telemetry.overview.cluster.prev")} onClick={() => move(-1)} />
          <span className="metricsPosition">{position + 1} / {size}</span>
          <IconButton icon="chevron-right" disabled={position + 1 === size}
            label={t("core.ui.pipelines.telemetry.overview.cluster.next")} onClick={() => move(1)} />
          <IconButton icon={pinned ? "xmark" : "thumbtack"} label={t(pinned ? "core.metrics.unpin" : "core.metrics.pin")} onClick={toggle} />
        </div>
      </div>
      <div className="metricsGalleryContent" aria-busy={pageRange !== range}
        onClickCapture={() => { if (!pinned) toggle(); }}
        onScrollCapture={() => { if (!pinned) toggle(); }}>
        {pageRange === range && <CaptureBrowser key={range.createdAfter + ":" + range.createdBefore}
          embedded mode="captures" timeRange={range} live={false} pipelineNames={pipelineNames} {...link} />}
      </div>
    </div>
  );
}

export function MetricsTimeline(props: Props) {
  // A changed scope discards the previous query, including any open gallery and zoom.
  const key = JSON.stringify([props.activeNotificationId, props.timeRange, props.live, props.pipelineNames, props.diagnosticSeconds, props.targets]);
  return <ScopedTimeline key={key} scope={key} {...props} />;
}

function ScopedTimeline(props: Props & { scope: string }) {
  const { t, locale } = i18n.useI18n();
  const container = useRef<HTMLDivElement>(null);
  const [width, setWidth] = useState(0);
  const { readingState, scope } = props;
  const saved = readingState?.timeline?.scope === scope ? readingState.timeline : undefined;
  const [zoom, setZoom] = useState(saved?.zoom);
  const restoreFocus = useRef<HTMLButtonElement | null>(null);
  const [pan, setPan] = useState(false);
  const [refresh, setRefresh] = useState(0);
  const [pin, setPin] = useState(saved?.pin);
  const pinnedAt = pin?.time;
  const focusedCapture = useRef<number>();
  const focusCapture = useCallback((item: Capture, expanded: boolean) => {
    focusedCapture.current = item.ts;
    // User-requested zoom still centers the chosen capture.
    setPin(current => current && (expanded || !current.exact) ? { ...current, time: item.ts, exact: true } : current);
  }, []);
  // No inspection defaults to the newest group. An inspected gap has no preview.
  const [hoverAt, setHoverAt] = useState<number | null>();
  const [hidden, setHidden] = useState(() => saved?.hidden ?? new Set<string>());
  const [gallery] = useState<GalleryReading>(() => saved?.gallery ?? {});
  useLayoutEffect(() => {
    if (!pin) gallery.panelTop = undefined;
    if (readingState) readingState.timeline = { scope, zoom, pin, hidden, gallery };
  }, [readingState, scope, zoom, pin, hidden, gallery]);
  const [interacting, setInteracting] = useState(false);
  const focused = Boolean(props.activeNotificationId);
  const minimumSpan = focused ? 4 : 60;
  const paused = interacting || zoom != null || pinnedAt != null;
  const revision = refresh + (props.externalRefreshNonce ?? 0);
  const { snapshot, error, loading } = useTimelineSeries(props, width > 0 && !props.suspended, paused, revision);
  const full = snapshot?.range;
  // While pinned, reflow the dots rather than replacing the gallery with another time range.
  const binCount = width > 0 ? pin?.divisions ?? Math.max(2, Math.min(512, Math.floor(width / 47) * 2)) : 0;
  // A rolling period can advance while a different view is mounted.
  const windowInPeriod = useMemo(() => {
    if (!full || !zoom || zoom.end <= full.start || zoom.start >= full.end) return full;
    if (zoom.start >= full.start && zoom.end <= full.end) return zoom;
    return constrainWindow(full, zoom.start, zoom.end, minimumSpan);
  }, [full, zoom, minimumSpan]);
  useEffect(() => {
    if (full && zoom && windowInPeriod !== zoom) setZoom(windowInPeriod === full ? undefined : windowInPeriod);
  }, [full, zoom, windowInPeriod]);
  const data = useCaptureCounts(windowInPeriod, props.pipelineNames, props.suspended ? 0 : binCount,
    windowInPeriod !== full ? revision : undefined, props.activeNotificationId ?? undefined);
  const range = full ? data?.range ?? windowInPeriod : undefined;
  const start = range?.start ?? 0;
  const end = range?.end ?? 0;
  const span = end - start;
  const visible = useMemo(() => snapshot?.series.filter(item => !hidden.has(item.seriesKey)) ?? [], [snapshot, hidden]);
  const latest = useMemo(() => snapshot?.series.map(item =>
    item.points.filter(point => point.bucket_start_s >= start && point.bucket_start_s < end).at(-1)
  ) ?? [], [snapshot, start, end]);
  const bins = useMemo(() => data && range ? captureBins(data.counts, range) : [], [data, range]);
  const minimum = Math.min(...bins.map(bin => bin.count));
  const maximum = Math.max(...bins.map(bin => bin.count));
  const total = bins.reduce((sum, bin) => sum + bin.count, 0);
  const partial = snapshot?.partial || data?.partial;
  const rows = bins.length === 1 ? 1 : Math.max(2, Math.ceil(binCount * 44 / Math.max(1, width)));
  const empty = !error && snapshot && (!full || (!zoom && data && !data.error && !snapshot.series.length && !total));
  const ramp = bins.length ? Array.from({ length: 13 }, (_, i) =>
    captureTone(minimum + (maximum - minimum) * i / 12, minimum, maximum).backgroundColor).join(",") : "";
  const selectedTime = pinnedAt ?? hoverAt ?? -1;
  const selectedBin = bins.find(bin => bin.start <= selectedTime && bin.end > selectedTime);
  const active = selectedBin ?? (hoverAt === null ? undefined : bins.at(-1));
  const pinned = pinnedAt != null && !!selectedBin;
  const descriptionId = useId();
  const bucketSeconds = snapshot?.bucketSeconds?.length === 1 ? snapshot.bucketSeconds[0] : undefined;
  const minutes = bucketSeconds === 60;
  const partialEdges = snapshot?.bucketSeconds?.some(seconds => start % seconds !== 0 || end % seconds !== 0);
  const aggregation = !focused && !props.diagnosticSeconds && snapshot?.series.length
    ? t(minutes ? "core.metrics.minute_peak" : "core.metrics.interval_peak") : undefined;
  const position = active ? bins.indexOf(active) : -1;
  const format = useMemo(() => new Intl.NumberFormat(locale, { maximumFractionDigits: 4 }), [locale]);
  const clock = useMemo(() => new Intl.DateTimeFormat(locale, { timeStyle: "medium" }), [locale]);
  const dateTime = useMemo(() => new Intl.DateTimeFormat(locale, { dateStyle: "short", timeStyle: "medium" }), [locale]);

  useLayoutEffect(() => {
    // The gallery and its enclosing metrics panel scroll independently on small screens.
    const panel = container.current?.closest(".activityMetrics");
    if (!panel || !pinned || props.suspended || !readingState) return;
    if (gallery.panelTop != null) panel.scrollTop = gallery.panelTop;
    const remember = () => { gallery.panelTop = panel.scrollTop; };
    remember();
    panel.addEventListener("scroll", remember);
    return () => panel.removeEventListener("scroll", remember);
  }, [gallery, pinned, props.suspended, readingState]);

  useLayoutEffect(() => {
    const button = restoreFocus.current;
    if (!button || !data || zoom) return;
    restoreFocus.current = null;
    if (document.activeElement !== document.body && document.activeElement !== button) return;
    container.current?.querySelector<HTMLElement>(pinned ? '.metricsDot[aria-pressed="true"]' : ".metricsPlot")
      ?.focus({ preventScroll: true });
  }, [data, zoom, pinned]);

  useEffect(() => {
    if (data && !data.error && !selectedBin && pinnedAt != null) setPin(undefined);
  }, [data, selectedBin, pinnedAt]);

  useEffect(() => {
    if (props.suspended) { setInteracting(false); return; }
    if (!container.current) return;
    const observer = new ResizeObserver(entries => setWidth(Math.floor(entries[0].contentRect.width)));
    observer.observe(container.current);
    return () => observer.disconnect();
  }, [props.suspended]);

  const changeZoom = useCallback((low: number, high: number) => {
    if (!full) return;
    const next = constrainWindow(full, low, high, minimumSpan);
    if (pinnedAt != null && (pinnedAt < next.start || pinnedAt >= next.end)) setPin(undefined);
    setHoverAt(undefined);
    setZoom(next.start === full.start && next.end === full.end ? undefined : next);
  }, [full, pinnedAt, minimumSpan]);

  // Preserve the normal zoom, pinned capture and legend without rendering or polling behind a focused alert.
  if (props.suspended) return null;

  const magnify = (factor: number) => {
    const center = pinnedAt ?? (start + end) / 2;
    changeZoom(center + (start - center) * factor, center + (end - center) * factor);
  };
  const choose = (bin: CaptureBin, toggle: boolean) => {
    const middle = (bin.start + bin.end) / 2;
    setHoverAt(middle);
    const time = focusedCapture.current;
    const selected = time != null && time >= bin.start && time < bin.end
      ? { time, exact: true } : { time: middle, exact: false };
    setPin(toggle && pinnedAt != null && active === bin ? undefined : { ...selected, divisions: binCount });
  };
  const move = (offset: number) => {
    const next = bins[position + offset];
    if (!next) return;
    choose(next, false);
    container.current?.querySelector<HTMLButtonElement>('[data-bin="' + next.index + '"]')?.focus({ preventScroll: true });
  };
  const inspect = (time: number, pin: boolean) => {
    const target = bins.find(bin => bin.start <= time && (time < bin.end || time === end && bin.end === end));
    if (target && pin) choose(target, true);
    else if (pinnedAt == null) setHoverAt(target ? (target.start + target.end) / 2 : null);
  };

  const notice = props.activeNotificationId;
  return (
    <div className="metricsTimeline" onKeyDown={event => {
      if (event.defaultPrevented || pinnedAt == null || event.target instanceof Element && event.target.closest('[role="dialog"],input,select,textarea')) return;
      if (event.key === "Escape") {
        setHoverAt(pinnedAt);
        setPin(undefined);
      } else if ((event.key === "ArrowLeft" || event.key === "ArrowRight") &&
        event.target instanceof Element && event.target.closest(".metricsDot")) move(event.key === "ArrowLeft" ? -1 : 1);
      else return;
      event.stopPropagation();
      event.preventDefault();
    }}>
      <div className="metricsCard">
        <div className="metricsTools">
          {empty && <div className="metricsEmpty">
            <div role="status">{t(partial ? "core.metrics.partial" : focused ? "core.metrics.focus_empty" : "core.metrics.empty")}</div>
            {notice && props.onOpenNotification && <button type="button" className="pillButton" onClick={() => props.onOpenNotification?.(notice)}>
              {t("core.ui.notifications.details.open")}
            </button>}
          </div>}
          <div className="pipelinesTelemetryLegend">
            {focused && range && <span className="metricsTimes">{dateTime.format(start * 1000)} – {dateTime.format(end * 1000)}</span>}
            {snapshot?.series.map((item, index) => {
              const last = latest[index];
              const off = hidden.has(item.seriesKey);
              return (
                <button key={item.seriesKey} className={"pipelinesTelemetryLegendItem isToggleable" + (off ? " isHidden" : "")}
                  type="button" aria-pressed={!off}
                  title={[t("core.ui.pipelines.telemetry.overview.legend." + (off ? "show" : "hide")), aggregation,
                    last && `${dateTime.format(last.bucket_start_s * 1000)} · ${t("core.ui.pipelines.telemetry.total_min")} ${format.format(last.min)} · ${t("core.ui.pipelines.telemetry.total_max")} ${format.format(last.max)}`].filter(Boolean).join("\n")}
                  onClick={() => {
                    const next = new Set(hidden);
                    if (off) next.delete(item.seriesKey); else next.add(item.seriesKey);
                    setHidden(next);
                  }}>
                  <span className="pipelinesTelemetryLegendSwatch" style={off ? undefined : { backgroundColor: item.color }} />
                  <span>{item.label}</span><b>{last ? format.format(last.avg) : "—"}</b>
                </button>
              );
            })}
          </div>
          <div className={"metricsButtons" + (empty ? " isEmpty" : "")}>
            {!empty && <>
              <IconButton icon="chevron-left" label={t("core.metrics.backward")} disabled={!full || start <= full.start}
                onClick={() => changeZoom(start - span / 2, end - span / 2)} />
              <IconButton icon="minus" label={t("core.metrics.zoom_out")} disabled={!zoom} onClick={() => magnify(2)} />
              <IconButton icon="plus" label={t("core.metrics.zoom_in")} disabled={span <= minimumSpan} onClick={() => magnify(0.5)} />
              <IconButton icon="chevron-right" label={t("core.metrics.forward")} disabled={!full || end >= full.end}
                onClick={() => changeZoom(start + span / 2, end + span / 2)} />
              <IconButton icon="hand" aria-pressed={pan} label={t("core.metrics.pan")} onClick={() => setPan(value => !value)} />
              <IconButton icon="expand" label={t("core.metrics.restore")} disabled={!zoom} onClick={event => {
                if (pinned || event.detail === 0) restoreFocus.current = event.currentTarget;
                if (full) changeZoom(full.start, full.end);
              }} />
            </>}
            <IconButton icon={loading ? "rotate fa-spin" : "rotate"} label={t("core.actions.refresh")} disabled={loading}
              onClick={() => setRefresh(value => value + 1)} />
          </div>
        </div>
        {!empty && range && (aggregation || partialEdges) && <div className="metricsExplanation" id={descriptionId}>
          {aggregation && <span>{aggregation}</span>}
          {aggregation && props.pipelineNames.length !== 1 && <span>{t("core.metrics.multiple_flows")}</span>}
          {partialEdges && <span className={bucketSeconds ? "metricsEdgeLabel" : undefined}>{t(minutes ? "core.metrics.partial_minutes" : "core.metrics.partial_intervals")}</span>}
        </div>}
        {loading && !snapshot && <div role="status" className="pipelinesHint">{t("core.ui.pipelines.telemetry.loading")}</div>}
        {(error || data?.error) && <div className="pipelinesInlineError" role="alert">{t("core.metrics.unavailable")}</div>}
        {zoom && !focused && <div className="metricsSelection">
          <span>{dateTime.format(start * 1000)} – {dateTime.format(end * 1000)}</span>
          {props.onApplyRange && <button type="button" className="pillButton" onClick={() => props.onApplyRange?.(start, end)}>
            {t("core.metrics.apply")}
          </button>}
        </div>}
        <div ref={container} className="metricsAxis"
          onPointerEnter={() => setInteracting(true)} onPointerLeave={() => setInteracting(false)}>
          {!empty && range && width > 0 && <>
            <TelemetryPlot width={width} range={range} series={visible} counts={data?.counts} captureOnly={focused}
              bucketSeconds={bucketSeconds} descriptionId={aggregation || partialEdges ? descriptionId : undefined}
              highlight={active} onZoom={changeZoom} onInspect={inspect} pan={pan} />
            {bins.length > 0 && data && (
              <div className="metricsRail" style={{ height: rows * 44 }} role="group" aria-label={t("core.ui.pipelines.telemetry.overview.images")}>
                {bins.map(bin => {
                  const isActive = active === bin;
                  const label = (bin.count === 1 ? t("core.metrics.one") : t("core.metrics.many", { count: bin.count }))
                    + " · " + dateTime.format(bin.start * 1000) + " – " + dateTime.format(bin.end * 1000);
                  const tone = captureTone(bin.count, minimum, maximum);
                  const diameter = bin.count < 10 ? 24 : bin.count < 100 ? 28 : bin.count < 1000 ? 32 : 38;
                  return (
                    <button key={bin.index} data-bin={bin.index} type="button"
                      aria-label={label} aria-pressed={isActive && pinned}
                      className={"metricsDot" + (isActive ? " isActive" : "")}
                      style={{ left: 100 * (bin.index + 0.5) / data.counts.length + "%", top: (bin.index % rows) * 44 }}
                      onPointerEnter={event => { if (event.pointerType === "mouse") inspect(bin.start, false); }}
                      onFocus={() => inspect(bin.start, false)}
                      onKeyDown={event => {
                        if (pinned || (event.key !== "ArrowLeft" && event.key !== "ArrowRight")) return;
                        event.preventDefault();
                        const next = event.key === "ArrowLeft" ? event.currentTarget.previousElementSibling : event.currentTarget.nextElementSibling;
                        if (next instanceof HTMLButtonElement) next.focus();
                      }}
                      onClick={event => { event.currentTarget.focus({ preventScroll: true }); choose(bin, true); }}>
                      <span style={{ ...tone, width: diameter, height: diameter, fontSize: bin.count > 9999 ? 10 : 12 }}>{bin.count}</span>
                    </button>
                  );
                })}
              </div>
            )}
          </>}
        </div>
        {!focused && !empty && snapshot && !error && !latest.some(Boolean) && <div className="pipelinesHint">{t("core.metrics.no_samples")}</div>}
        {!empty && data && !data.error && <div className="metricsVolume">
          {total === 0 ? t("core.metrics.no_captures") : total === 1 ? t("core.metrics.one") : t("core.metrics.many", { count: total.toLocaleString(locale) })}
          {bins.length > 0 && <span className="metricsScale" role="img" aria-label={t("core.metrics.volume", { min: minimum, max: maximum })}
            title={t("core.metrics.volume", { min: minimum, max: maximum })}>
            {minimum.toLocaleString(locale)}<i style={{ background: "linear-gradient(90deg, " + ramp + ")" }} />
            {minimum !== maximum && maximum.toLocaleString(locale)}
          </span>}
        </div>}
        {partial && !empty && <div className="metricsPartial" role="status">{t("core.metrics.partial")}</div>}
      </div>
      {!active && bins.length > 0 && <div className="metricsGalleryEmpty" role="status">
        {t("core.metrics.no_captures")}
      </div>}
      {active && <MeasurementGallery bin={active} pipelineNames={props.pipelineNames} pinned={pinned}
        refreshRevision={revision}
        readingState={pinned && readingState ? gallery : undefined} onCaptureFocus={focusCapture}
        onOpenNotification={props.onOpenNotification} activeNotificationId={props.activeNotificationId}
        position={position} size={bins.length} move={move} toggle={() => choose(active, true)} />}
      <div className="pipelinesHint metricsHelp">
        {snapshot && <span>{t("core.ui.pipelines.telemetry.overview.last_updated", { time: clock.format(snapshot.updated) })}</span>}
        {!empty && snapshot && " · " + t(focused ? "core.metrics.focus_help" : "core.metrics.guidance")}
      </div>
    </div>
  );
}
