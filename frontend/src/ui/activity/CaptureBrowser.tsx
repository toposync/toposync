import React, { useEffect, useLayoutEffect, useMemo, useRef, useState } from "react";
import { captureEventCode, captureFileUrl, captureId, type Capture, type CaptureGroup, type CaptureQuery } from "../../util/captures";
import { i18n } from "../../util/i18n";
import type { NotificationTimeRange } from "../../util/notificationPeriod";
import { FullscreenImageViewer, requestFullscreenImageViewer } from "../FullscreenImageViewer";
import { Icon } from "../Icon";
import { Modal } from "../Modal";
import type { FlowSelection } from "./FlowFilter";
import { CaptureFilter, type SourceFilter } from "./CaptureFilter";
import { CaptureEventBadge, CaptureImage } from "./CaptureImage";
import { CaptureShelf, type CapturePosition } from "./CaptureShelf";
import { useCaptureHistory, type CaptureSnapshot } from "./useCaptureHistory";
import "./captures.css";

type CaptureMode = "captures" | "timeline";
type Reading = { key: string; snapshot: CaptureSnapshot; position: CapturePosition };
export type CaptureReadingState = Partial<Record<CaptureMode, Reading>> & {
  linked?: boolean;
  source?: SourceFilter;
  returnTo?: { key: string; itemId: string; notificationId: string };
};

export type CaptureBrowserProps = {
  mode: CaptureMode;
  readingState?: CaptureReadingState;
  refreshRevision?: number;
  timeRange?: NotificationTimeRange;
  live: boolean;
  onOpenNotification?: (id: string) => void;
  onCaptureFocus?: (item: Capture, expanded: boolean) => void;
  activeNotificationId?: string | null;
  activeNotificationHasSequence?: boolean;
  notificationFilter?: CaptureQuery["notificationFilter"];
  cameraIds?: readonly string[];
  flows?: FlowSelection;
  pipelineNames?: readonly string[];
  groupIds?: readonly string[];
  includeInferred?: boolean;
  embedded?: boolean;
};

function useLabels() {
  const { t, locale } = i18n.useI18n();
  return useMemo(() => {
    const day = new Intl.DateTimeFormat(locale, { day: "2-digit", month: "2-digit" });
    const time = new Intl.DateTimeFormat(locale, { hour: "2-digit", minute: "2-digit", second: "2-digit", hourCycle: "h23" });
    const number = new Intl.NumberFormat(locale);
    const percent = new Intl.NumberFormat(locale, { style: "percent", maximumFractionDigits: 1 });
    return {
      time: (item: Capture) => time.format(item.ts * 1000),
      date: (item: Capture) => day.format(item.ts * 1000),
      size: (item: Capture) => item.size_bytes ? t("core.ui.captures.sizeValue", { value: number.format(Math.ceil(item.size_bytes / 1024)) }) : "",
      confidence: (item: Capture) => item.confidence != null ? percent.format(item.confidence) : "",
      camera: (item: Capture) => item.camera_name || item.camera_id || t("core.ui.captures.unknown"),
      flow: (item: Capture) => item.pipeline_name || t("core.ui.captures.noFlow"),
      count: (count: number) => t(count === 1 ? "core.ui.captures.one" : "core.ui.captures.many", { count: number.format(count) }),
      groups: (count: number) => t(count === 1 ? "core.ui.captures.group" : "core.ui.captures.groups", { count: number.format(count) }),
    };
  }, [locale, t]);
}

type Labels = ReturnType<typeof useLabels>;

function captureTitle(item: Capture) {
  const code = captureEventCode(item);
  if (item.layer_label) return item.layer_label;
  if (item.notification_id) return i18n.t("core.ui.captures.notice");
  if (code) return i18n.t("core.ui.captures.event", { code });
  return i18n.t("core.ui.captures.single");
}

function CaptureTile({ item, labels, group, onClick, openNotice, tabIndex, position }: {
  tabIndex: number; position: number;
  item: Capture; labels: Labels; group?: CaptureGroup;
  onClick: () => void; openNotice?: () => void;
}) {
  const { t } = i18n.useI18n();
  const clock = labels.time(item);
  const source = labels.camera(item);
  const hasCamera = Boolean(item.camera_id || item.camera_name);
  const origin = hasCamera ? source : labels.flow(item);
  const subtitle = item.camera_inferred ? t("core.ui.captures.inferredTag") : hasCamera ? labels.flow(item) : t("core.ui.captures.noCamera");
  const name = item.camera_inferred ? `${source} · ${t("core.ui.captures.inferred")}` : source;
  const stamp = labels.date(item) + " · " + clock;
  const remaining = group && group.markers.length > 1 && group.count > group.markers.length
    ? "+" + (group.count - group.markers.length) : "";
  const title = group ? captureTitle(item) : "";
  const count = group ? labels.count(group.count) : "";
  // Keep the visible words together in reading order for speech control.
  const caption = group ? [stamp, title, origin, count, remaining] : [origin, subtitle, stamp, captureEventCode(item)];
  const label = [caption.filter(Boolean).join(" "), item.camera_inferred && t("core.ui.captures.inferred"),
    hasCamera && (group || item.camera_inferred) && labels.flow(item), !group && labels.size(item),
    item.notification_id && t("core.ui.captures.alertLink")].filter(Boolean).join(" · ");
  const noticeLabel = [t("core.ui.captures.open"), name, labels.date(item), clock, position].join(" · ");
  return <>
    <button type="button" tabIndex={tabIndex} className={group ? "captureTile isGroup" : "captureTile"}
      title={label} aria-label={label} onClick={event => {
        event.currentTarget.focus({ preventScroll: true });
        onClick();
      }}>
      <span className="captureFrame">
        <CaptureImage capture={item} />
      </span>
      {group ? <span className="captureStory">
        <time dateTime={new Date(item.ts * 1000).toISOString()}>{stamp}</time>{" "}
        <strong>{title}</strong>{" "}
        <span className="captureStats"><span>{item.camera_inferred && <Icon name="circle-question" />} {origin}</span>{" "}<span>{count}</span></span>{" "}
        {group.markers.length > 1 && <span className="captureStrip">
          {group.markers.slice(1, 4).map(marker => <span key={captureId(marker)}><CaptureImage capture={marker} /></span>)}
          {remaining && <span>{remaining}</span>}
        </span>}
      </span> : <span className="captureCaption">
        <strong>{item.camera_inferred && <Icon name="circle-question" />} {origin}</strong>{" "}
        <span className="captureSource">{subtitle}</span>{" "}
        <span className="captureStamp">
          <time dateTime={new Date(item.ts * 1000).toISOString()}>{stamp}</time>{" "}
          <CaptureEventBadge capture={item} />
        </span>
      </span>}
    </button>
    {openNotice && <button type="button" className="captureNotice" tabIndex={tabIndex} aria-label={noticeLabel} title={noticeLabel} onClick={openNotice}>
      <Icon name="bell" />
    </button>}
  </>;
}

function CaptureDetail({ item, labels, close, expand, sequence, onOpenNotification }: {
  item: Capture; labels: Labels; close: () => void; expand: () => void;
  sequence: (id: string) => void; onOpenNotification?: (id: string) => void;
}) {
  const { t, locale } = i18n.useI18n();
  const facts = [
    ["time", new Date(item.ts * 1000).toLocaleString(locale)],
    ["camera", labels.camera(item) + (item.camera_inferred ? " · " + t("core.ui.captures.inferred") : "")],
    ["flow", labels.flow(item)], ["category", item.layer_label], ["confidence", labels.confidence(item)], ["size", labels.size(item)],
  ];
  return <Modal open title={t("core.ui.captures.capture")} onClose={close}
    panelStyle={{ width: "min(640px, 96vw)" }} bodyClassName="captureDialog">
    <div className="captureDialogScroll">
      <button type="button" className="captureLarge" onClick={expand} aria-label={t("core.ui.captures.expand")}>
        <CaptureImage capture={item} original />
        <span className="captureExpand"><CaptureEventBadge capture={item} /><Icon name="expand" /></span>
      </button>
      <dl className="captureFacts">
        {facts.map(([key, value]) => value ? <div key={key}><dt>{t(`core.ui.captures.${key}`)}</dt><dd>{value}</dd></div> : null)}
      </dl>
    </div>
    <div className="captureActions">
      {item.group_id && <button type="button" className="pillButton" onClick={() => sequence(item.group_id!)}>
        <Icon name="images" />{t("core.ui.captures.viewSequence")}</button>}
      {item.notification_id && onOpenNotification && <button type="button" className="pillButton pillButtonPrimary"
        onClick={() => onOpenNotification(item.notification_id!)}>
        <Icon name="bell" />{t("core.ui.captures.open")}</button>}
    </div>
  </Modal>;
}

export function CaptureBrowser(props: CaptureBrowserProps) {
  const [linked, setLinked] = useState(props.readingState?.linked ?? false);
  const [source, setSource] = useState<SourceFilter>(props.readingState?.source ?? { includeInferred: false });
  useLayoutEffect(() => {
    const saved = props.readingState;
    if (!saved) return;
    if (props.activeNotificationId && props.activeNotificationId !== saved.returnTo?.notificationId) delete saved.returnTo;
    if (saved.linked !== linked || saved.source !== source) {
      delete saved.timeline;
      delete saved.captures;
      saved.linked = linked;
      saved.source = source;
    }
  }, [props.readingState, props.activeNotificationId, linked, source]);
  // An alert can include media captured outside the period in which it was created.
  // Only a nested gallery keeps its explicit sequence or metric bin boundaries.
  const notificationId = props.activeNotificationId ?? undefined;
  const mode = props.mode === "timeline" ? "groups" : "items";
  const query: CaptureQuery = notificationId != null ? {
    mode, notificationId,
    groupIds: props.embedded ? props.groupIds : undefined,
    includeInferred: props.embedded ? props.includeInferred : undefined,
    pipelineNames: props.embedded ? props.pipelineNames : undefined,
  } : {
    mode,
    groupIds: props.groupIds, pipelineNames: props.flows?.names ?? props.pipelineNames,
    cameraIds: source.cameraId ? [source.cameraId] : props.cameraIds,
    includeInferred: props.includeInferred || source.includeInferred,
    linkedOnly: linked && Boolean(props.onOpenNotification),
    notificationFilter: props.embedded || linked ? props.notificationFilter : undefined,
  };
  const timeRange = notificationId != null && !props.embedded ? undefined : props.timeRange;
  const key = JSON.stringify([query, timeRange, props.live]);
  return <CaptureResults key={key} queryKey={key} {...props} query={query} timeRange={timeRange}
    readingState={notificationId != null ? undefined : props.readingState}
    source={source} setSource={setSource} setLinked={setLinked} />;
}

function CaptureResults(props: CaptureBrowserProps & {
  queryKey: string; query: CaptureQuery; source: SourceFilter; setSource: (source: SourceFilter) => void; setLinked: (linked: boolean) => void;
}) {
  const { t } = i18n.useI18n();
  const labels = useLabels();
  // The enclosing key changes with query values, not with caller object identities.
  const [{ query, timeRange }] = useState(() => ({ query: props.query, timeRange: props.timeRange }));
  const { mode, embedded, readingState, queryKey, activeNotificationId, onOpenNotification, source, setSource, setLinked } = props;
  const timeline = mode === "timeline";
  const [filtersOpen, setFiltersOpen] = useState(false);
  const [detail, setDetail] = useState<number | null>(null);
  const [sequence, setSequence] = useState<string>();
  const [expanded, setExpanded] = useState(false);
  const viewer = expanded ? detail : null;
  const [revision, setRevision] = useState(0);
  const [saved] = useState(() => readingState?.[mode]?.key === queryKey ? readingState[mode] : undefined);
  const [origin] = useState(() => readingState?.returnTo?.key === queryKey
    ? { id: readingState.returnTo.itemId, fallback: document.activeElement } : undefined);
  useLayoutEffect(() => {
    if (readingState) delete readingState.returnTo;
  }, [readingState]);
  const position = useRef<CapturePosition>(saved?.position ?? { top: 0 });
  const { snapshot, pending, newer, more, busy, failure, retry, hold } = useCaptureHistory(query, timeRange, props.live, saved?.snapshot, props.refreshRevision);
  const page = snapshot?.page;
  // A metric bin starts at its newest image. Closing the viewer keeps the user's last choice.
  const reportedFocus = useRef(false);
  const focused = page?.markers[viewer ?? 0];
  useEffect(() => {
    if (!props.onCaptureFocus || !focused || (!expanded && reportedFocus.current)) return;
    reportedFocus.current = true;
    props.onCaptureFocus(focused, expanded);
  }, [props.onCaptureFocus, focused, expanded]);
  useLayoutEffect(() => {
    if (failure === "denied") position.current = { top: 0 };
    if (!readingState) return;
    if (failure === "denied") {
      delete readingState.captures;
      delete readingState.timeline;
      return;
    }
    if (!snapshot) return;
    // Remember one bounded metadata snapshot per main view, never the images themselves.
    return () => {
      const { markers, groups } = snapshot.page;
      if (position.current.top > 24 && markers.length + 4 * groups.length <= 4096) {
        readingState[mode] = { key: queryKey, snapshot, position: position.current };
      } else {
        delete readingState[mode];
      }
    };
  }, [readingState, mode, queryKey, snapshot, failure]);
  const byNotification = query.notificationId != null;
  const selectedFlows = byNotification ? 0 : props.flows?.names.length ?? 0;
  const hasFilters = !byNotification && Boolean(source.cameraId || source.includeInferred || query.linkedOnly || selectedFlows);
  const dialogOpen = detail !== null || Boolean(sequence) || filtersOpen;
  hold.current = dialogOpen || position.current.top > 24;
  useEffect(() => {
    if (!page) { setDetail(null); setSequence(undefined); setExpanded(false); }
  }, [page]);
  const expand = (index: number) => {
    setDetail(index);
    setExpanded(true);
    requestFullscreenImageViewer();
  };
  const viewerItems = useMemo(() => !page || viewer === null ? [] : page.markers.map(item => ({
    id: captureId(item),
    get url() { return captureFileUrl(item); },
    get label() { return labels.camera(item); },
    get meta() {
      return [labels.date(item), labels.time(item), labels.flow(item), captureEventCode(item), labels.size(item)].filter(Boolean).join(" · ");
    },
  })), [page, viewer === null, labels]);
  useEffect(() => {
    if (!busy && failure !== "more" && page?.next_cursor && viewer !== null && viewer >= page.markers.length - 4) more();
  }, [busy, failure, viewer, page, more]);
  const error = failure && <div role="alert" className="captureStatus">
    {t(failure === "denied" ? "core.ui.captures.denied" : "core.ui.captures.error")}
    <button className="pillButton" type="button" onClick={retry}>{t("core.actions.retry")}</button>
  </div>;
  const clear = () => { props.flows?.onChange([]); setLinked(false); setSource({ includeInferred: false }); };
  const openNotice = onOpenNotification && ((id: string, tileId?: string) => {
    const item = detail != null && page?.markers[detail];
    const itemId = tileId ?? (item ? captureId(item) : sequence);
    if (readingState && itemId) readingState.returnTo = { key: queryKey, itemId, notificationId: id };
    setSequence(undefined);
    setDetail(null);
    onOpenNotification(id);
  });
  const incomplete = byNotification && page?.partial && !page.total;
  const openAlert = activeNotificationId && openNotice && (incomplete || (!embedded && props.activeNotificationHasSequence))
    ? () => openNotice(activeNotificationId) : undefined;
  const count = [byNotification && t("core.ui.captures.selected"), page && !incomplete && labels.count(page.total),
    page && timeline && !incomplete && labels.groups(page.group_count),
    selectedFlows > 0 && t(selectedFlows === 1 ? "core.ui.captures.singleFlow" : "core.metrics.selected", { count: selectedFlows }),
    page && query.notificationFilter && t("core.ui.captures.noticeFilters")].filter(Boolean).join(" · ");
  return <section className={`captureBrowser${embedded ? " isEmbedded" : ""}`}>
    {!embedded && <div className="captureToolbar">
      <div><h1>{t(timeline ? "core.ui.captures.timeline" : "core.ui.captures.gallery")}</h1>
        <div className="captureTotals">{count}</div></div>
      {!byNotification && <div className="captureActions">
        {onOpenNotification && <div role="group" aria-label={t("core.ui.captures.gallery")}>
          <button type="button" aria-pressed={!query.linkedOnly} onClick={() => setLinked(false)}>{t("core.ui.captures.all")}</button>
          <button type="button" aria-pressed={query.linkedOnly} onClick={() => setLinked(true)}>
            <Icon name="bell" />{t("core.ui.captures.linked")}</button>
        </div>}
        <button type="button" className={`pillButton${source.cameraId || source.includeInferred || selectedFlows ? " isActive" : ""}`}
          aria-haspopup="dialog" onClick={() => setFiltersOpen(true)}>
          <Icon name="sliders" />{t("core.ui.captures.filters")}
        </button>
      </div>}
    </div>}
    {page?.partial && !incomplete && <div className="captureWarning" role="status"><Icon name="clock" /> {t(byNotification ? "core.ui.captures.partialNotice" : "core.ui.captures.partial")}</div>}
    {pending && !dialogOpen && <button type="button" className="pillButton captureNew" onClick={() => {
      position.current = { top: 0 }; newer(); setRevision(n => n + 1);
    }}><Icon name="arrow-up" />{t("core.ui.captures.newer")}</button>}
    {page && (timeline ? page.groups.length : page.markers.length) ?
      <CaptureShelf key={revision} timeline={timeline} page={page} busy={busy} onMore={more} error={error} preview={detail}
        position={position} origin={revision === 0 ? origin : undefined}
        onScrolled={value => { hold.current = value > 24 || dialogOpen; }}
        renderTile={(item, index, tabIndex, group) => (
          <CaptureTile item={item} labels={labels} group={group} tabIndex={tabIndex} position={index + 1}
            onClick={() => group ? setSequence(group.id) : embedded ? expand(index) : setDetail(index)}
            openNotice={item.notification_id && openNotice ? () => openNotice(item.notification_id!, group?.id ?? captureId(item)) : undefined} />
        )} />
      : error || <div className="captureStatus" role="status">
        {busy || !page ? t("core.ui.captures.loading") : <>
          {openAlert || incomplete ? <>
            <strong>{t(incomplete ? "core.ui.captures.partialNotice" : "core.ui.captures.noFlowCaptures")}</strong>
            {openAlert && <button type="button" className="pillButton" onClick={openAlert}>
              {props.activeNotificationHasSequence ? <><Icon name="images" />{t("core.ui.captures.openActivity")}</>
                : <><Icon name="bell" />{t("core.ui.captures.open")}</>}
            </button>}
          </> : <strong>{byNotification
            ? t(timeRange ? "core.ui.captures.emptyNoticeRange" : "core.ui.captures.emptyNotice")
            : t(hasFilters ? "core.ui.captures.emptyFilter" : "core.ui.captures.none")}</strong>}
          {hasFilters ? <button type="button" className="pillButton" onClick={clear}>{t("core.ui.captures.clear")}</button>
            : !byNotification && !embedded && <span>{t("core.ui.captures.emptyHint")}</span>}
        </>}
      </div>}
    {filtersOpen && <CaptureFilter flows={props.flows} query={{ ...query, cameraIds: props.cameraIds }} value={source} timeRange={snapshot?.range ?? timeRange}
      onChange={value => { setFiltersOpen(false); setSource(value); }} onClose={() => setFiltersOpen(false)} />}
    {!embedded && page && detail !== null && page.markers[detail] && <CaptureDetail item={page.markers[detail]}
      labels={labels} close={() => setDetail(null)} onOpenNotification={openNotice} expand={() => expand(detail)} sequence={setSequence} />}
    {sequence && page && <Modal open title={t("core.ui.captures.sequence")} onClose={() => setSequence(undefined)}
      panelStyle={{ width: "min(860px,96vw)" }} bodyStyle={{ height: "min(720px,70dvh)", overflow: "hidden" }}>
      <CaptureBrowser mode="captures" embedded live={false} timeRange={snapshot?.range} groupIds={[sequence]}
        cameraIds={query.cameraIds} pipelineNames={query.pipelineNames} includeInferred={query.includeInferred}
        onOpenNotification={openNotice} activeNotificationId={activeNotificationId} notificationFilter={query.notificationFilter} />
    </Modal>}
    {viewer !== null && page && <FullscreenImageViewer open swipe items={viewerItems} index={viewer}
      pagination={{ total: page.total, loading: busy, retry: failure === "more" ? retry : undefined }}
      onIndexChange={setDetail} onClose={() => {
        setExpanded(false);
        if (embedded) setDetail(null);
      }} />}
  </section>;
}
