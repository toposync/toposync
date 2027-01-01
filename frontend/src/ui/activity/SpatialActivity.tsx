import React, { createContext, useEffect, useLayoutEffect, useMemo, useRef, useState } from "react";
import type { CompositionElement, ElementType } from "@toposync/plugin-api";
import { getGeographicCompositions, type Composition } from "../../util/api";
import type { CaptureGroup, CaptureQuery } from "../../util/captures";
import { i18n } from "../../util/i18n";
import type { NotificationTimeRange } from "../../util/notificationPeriod";
import { Icon } from "../Icon";
import { Modal } from "../Modal";
import { FlowFilter, type FlowSelection } from "./FlowFilter";
import { CaptureBrowser } from "./CaptureBrowser";
import { resolveSpatialCaptures, type SpatialSource } from "./SpatialLayout";
import { useCaptureHistory, type CaptureSnapshot } from "./useCaptureHistory";
import "./spatialActivity.css";

type LocationSet = ReturnType<typeof resolveSpatialCaptures>;
type Section = keyof LocationSet["sections"];
type Layer = {
  points: SpatialSource[];
  show: (section: Section, groups: CaptureGroup[]) => void;
  settings: () => void;
  visible: boolean;
  status?: string;
  selectedCount?: number;
  filteredBy?: string;
};
export const SpatialContext = createContext<Layer | null>(null);

export function SpatialActivityButton() {
  const { t, locale } = i18n.useI18n();
  const layer = React.useContext(SpatialContext);
  if (!layer) return null;
  // The layer menu remains a reachable path to photos when no label fits beside a route.
  const count = layer.selectedCount;
  const description = count ? t(count === 1 ? "spatial.one" : "spatial.count", { count: count.toLocaleString(locale) }) : undefined;
  const label = [t("spatial.captures"), layer.filteredBy, description, layer.status].filter(Boolean).join(" · ");
  return <button type="button" className="iconButton spatialActivityButton" aria-label={label}
    aria-haspopup="dialog" data-visible={layer.visible} title={label} onClick={event => {
        event.currentTarget.focus({ preventScroll: true });
        layer.settings();
      }}>
    <Icon name="layer-group" />
    {layer.filteredBy && !layer.status && <span aria-hidden="true"><Icon name="filter" /></span>}
    {layer.status ? <span aria-hidden="true">!</span> :
      count ? <span aria-hidden="true">{count > 99 ? "99+" : count}</span> : null}
  </button>;
}

type Captures = { scope: string } & Pick<ReturnType<typeof useCaptureHistory>, "snapshot" | "more" | "busy" | "failure" | "retry" | "pending" | "newer">;
// Reset just the request/cursor when filters change. Remounting the scene would discard the user's framing.
function SpatialQuery({ scope, pipelineNames, notificationId, notificationFilter, timeRange, live, inferred, restore, onChange }: {
  notificationFilter?: CaptureQuery["notificationFilter"];
  pipelineNames?: string[];
  scope: string; notificationId?: string; restore?: CaptureSnapshot;
  timeRange?: NotificationTimeRange; live: boolean; inferred: boolean;
  onChange: (value: Captures | undefined) => void;
}) {
  const query = useMemo(() => ({ mode: "spatial" as const, pipelineNames, notificationId, notificationFilter, includeInferred: inferred, limit: 200 }), [inferred, pipelineNames, notificationId, notificationFilter]);
  const { snapshot, busy, failure, more, retry, pending, newer, hold } = useCaptureHistory(query, timeRange, live, restore);
  const pages = (snapshot?.page.groups.length ?? 0) > 200;
  hold.current = pages;
  useLayoutEffect(() => {
    onChange({ scope, snapshot, busy, failure, more, retry, pending, newer });
    return () => onChange(undefined);
  }, [scope, snapshot, busy, failure, pending, onChange]);
  return null;
}

const count = (groups: CaptureGroup[]) => groups.reduce((sum, item) => sum + item.count, 0);
type Selection = { section: Section; groups: CaptureGroup[]; range?: NotificationTimeRange; scope: string };
type Props = {
  enabled: boolean;
  flows: FlowSelection;
  activeNotificationId?: string | null;
  activeNotificationHasSequence?: boolean;
  notificationFilter?: CaptureQuery["notificationFilter"];
  timeRange?: NotificationTimeRange;
  live: boolean;
  geographic?: boolean;
  compositionId: string;
  elements: CompositionElement[];
  elementTypesById: Record<string, ElementType>;
  onOpenNotification?: (id: string) => void;
  children: React.ReactNode;
};

export function SpatialActivityProvider({ enabled, flows, activeNotificationId, activeNotificationHasSequence, notificationFilter, timeRange, live, geographic = false, compositionId, elements, elementTypesById, onOpenNotification, children }: Props) {
  const { t, locale } = i18n.useI18n();
  const [visible, setVisible] = useState(true);
  const [inferred, setInferred] = useState(false);
  const [matchNotifications, setMatchNotifications] = useState(false);
  useEffect(() => {
    if (!notificationFilter) setMatchNotifications(false);
  }, [notificationFilter]);
  const [options, setOptions] = useState(false);
  const [selected, setSelected] = useState<Selection>();
  const [batch, setBatch] = useState(0);
  const [loadedHistory, setHistory] = useState<Captures>();
  const savedPeriod = useRef<{ scope: string; snapshot: CaptureSnapshot }>();
  const [locations, setLocations] = useState<Composition[]>();
  const [failed, setFailed] = useState(false);
  const [retry, setRetry] = useState(0);
  const notificationId = activeNotificationId || undefined;
  const range = notificationId ? undefined : timeRange;
  const effectiveFilter = matchNotifications && !notificationId ? notificationFilter : undefined;
  const pipelineNames = notificationId ? undefined : flows.names;
  const scope = JSON.stringify([notificationId, pipelineNames, range, inferred, compositionId, geographic, effectiveFilter]);
  const stableFilter = useMemo(() => effectiveFilter, [scope]);
  const stableRange = useMemo(() => range, [range?.createdAfter, range?.createdBefore, range?.rollingSeconds, range?.timezone]);
  // Do not render the prior selection while the new request is starting, even at the same coordinates.
  const history = loadedHistory?.scope === scope ? loadedHistory : undefined;
  const page = history?.snapshot?.page;
  const active = enabled && visible;
  const needsIndex = active && !!page?.groups.some(g => geographic || (!g.markers[0]?.world && !!g.markers[0]?.camera_id));

  useLayoutEffect(() => {
    if (!active || history?.failure === "denied") savedPeriod.current = undefined;
    else if (!notificationId && history?.snapshot) {
      const { snapshot } = history;
      // Only paged windows need restoring. The hook revalidates access and the loaded pages.
      savedPeriod.current = snapshot.page.groups.length > snapshot.first.groups.length ? { scope, snapshot } : undefined;
    }
  }, [active, history, scope, notificationId]);

  useEffect(() => {
    setLocations(undefined);
    setFailed(false);
    if (!needsIndex) return;
    const controller = new AbortController();
    getGeographicCompositions(controller.signal).then(result => {
      if (!Array.isArray(result) || result.some(item => !Array.isArray(item.elements))) throw new Error("Invalid composition list");
      if (!controller.signal.aborted) setLocations(result);
    }).catch(() => { if (!controller.signal.aborted) setFailed(true); });
    return () => controller.abort();
  }, [needsIndex, compositionId, retry]);
  useEffect(() => { setSelected(undefined); }, [scope, active]);
  useEffect(() => { if (!enabled) setOptions(false); }, [enabled]);

  const resolved = useMemo(() => {
    // Camera inference requires a complete placement index, not just the floor on screen.
    const compositions = locations?.map(item => item.id === compositionId ? { ...item, elements } : item) ?? [];
    return resolveSpatialCaptures(page?.groups ?? [], compositions, elementTypesById, compositionId, geographic, inferred);
  }, [page, locations, elements, elementTypesById, compositionId, geographic, inferred]);
  const show = (section: Section, groups: CaptureGroup[]) => {
    const range = history?.snapshot?.range;
    setBatch(0);
    setOptions(false);
    setSelected({ section, groups, scope, range: range && { ...range, rollingSeconds: undefined } });
  };
  const loaded = page ? count(page.groups) : 0;
  const layer: Layer | null = enabled ? {
    visible, points: visible ? resolved.points : [], settings: () => setOptions(true),
    show: (section, groups) => {
      // A badge for a single associated photo opens the notification in one step.
      // Once focused, the same badge still opens its photo gallery.
      const linked = groups.length === 1 && groups[0].count === 1 && groups[0].markers[0]?.notification_id;
      if (linked && !notificationId && onOpenNotification) onOpenNotification(linked);
      else show(section, groups);
    },
    selectedCount: visible && notificationId ? page?.total : undefined,
    filteredBy: visible && pipelineNames?.length
      ? t(pipelineNames.length === 1 ? "core.ui.captures.singleFlow" : "core.metrics.selected", { count: pipelineNames.length }) : undefined,
    status: !visible ? undefined : history?.failure ? t("spatial.failed") : failed ? t("spatial.placement_failed") :
      history?.pending ? t("spatial.newer") : page?.partial ? t(notificationId ? "core.ui.captures.partialNotice" : "spatial.partial") :
        page?.next_cursor ? t("spatial.incomplete", { loaded, total: page.total }) : undefined,
  } : null;
  const selection = active && scope === selected?.scope && history?.failure !== "denied" ? selected : undefined;
  const ids = useMemo(() => selection?.groups.slice(batch, batch + 64).map(g => g.id), [selection, batch]);
  return <SpatialContext.Provider value={layer}>
    {active && <SpatialQuery key={scope} scope={scope} pipelineNames={pipelineNames} notificationId={notificationId} notificationFilter={stableFilter} timeRange={stableRange}
      restore={savedPeriod.current?.scope === scope ? savedPeriod.current.snapshot : undefined}
      live={live} inferred={inferred} onChange={setHistory} />}
    {children}
    <Modal open={enabled && options} onClose={() => setOptions(false)} title={t("spatial.captures")} panelClassName="spatialOptions">
      <label><input type="checkbox" checked={visible} onChange={event => setVisible(event.target.checked)} />{t(notificationId ? "spatial.displayFocused" : "spatial.display")}</label>
      {visible && <>
        {!notificationId && <>
          <FlowFilter {...flows} />
          <label><input type="checkbox" checked={Boolean(effectiveFilter)} disabled={!notificationFilter}
            aria-describedby={!notificationFilter ? "spatialFilterUnavailable" : undefined}
            onChange={event => setMatchNotifications(event.target.checked)} />{t("spatial.match")}</label>
          {!notificationFilter && <p id="spatialFilterUnavailable" className="muted">{t("spatial.unsupported")}</p>}
        </>}
        <label><input type="checkbox" checked={inferred} onChange={event => setInferred(event.target.checked)} />{t("spatial.infer")}</label>
        <p className="muted">{t("spatial.infer_help")}</p>
        {(history?.busy || needsIndex && !locations && !failed) && <p role="status">{t("core.ui.loading")}</p>}
        {(history?.failure || failed) && <p role="alert">{t(history?.failure ? "spatial.failed" : "spatial.placement_failed")}{" "}
          <button className="chipButton" type="button" onClick={() => {
            if (failed) setRetry(value => value + 1);
            if (history?.failure) history.retry();
          }}>{t("core.actions.retry")}</button></p>}
        {page && <>
          {history?.pending && <button type="button" className="chipButton" onClick={history.newer}>{t("spatial.newer")}</button>}
          {page.partial && <p role="status">{t(notificationId ? "core.ui.captures.partialNotice" : "spatial.partial")}</p>}
          {page.total === 0 ? notificationId && (activeNotificationHasSequence || page.partial) && onOpenNotification ? <>
            {!page.partial && <p>{t("core.ui.captures.noFlowCaptures")}</p>}
            <button type="button" className="chipButton" onClick={() => {
              setOptions(false);
              onOpenNotification(notificationId);
            }}>
              {activeNotificationHasSequence ? <><Icon name="images" />{t("core.ui.captures.openActivity")}</>
                : <><Icon name="bell" />{t("core.ui.captures.open")}</>}
            </button>
          </> : notificationId && page.partial ? null : <p>{t(notificationId ? "spatial.emptyFocused" : effectiveFilter ? "spatial.filteredEmpty" : "spatial.empty")}</p> : <>
            <p className="muted">{t(!page.next_cursor && page.groups.every(group => !group.markers[0]?.world) &&
              resolved.sections.camera.length ? "spatial.cameraOnly" : "spatial.info")}</p>
            <div className="spatialSections">
              {(Object.keys(resolved.sections) as Section[]).map(section => {
                const groups = resolved.sections[section];
                return groups.length > 0 && <button key={section} className="chipButton" type="button"
                  onClick={() => show(section, groups)}>
                  <Icon name={section === "position" ? "location-dot" : section === "other" ? "layer-group" :
                    section === "unplaced" ? "circle-question" : "video"} />
                  {t("spatial." + section)} <strong>{count(groups).toLocaleString(locale)}</strong>
                  <Icon name="chevron-right" />
                </button>;
              })}
            </div>
            {page.next_cursor && <p role="status">{t("spatial.incomplete", { loaded, total: page.total })}{" "}
              <button type="button" className="chipButton" disabled={history?.busy} onClick={history?.more}>{t("spatial.more")}</button></p>}
          </>}
        </>}
      </>}
    </Modal>
    <Modal open={Boolean(selection)} title={selection ? t("spatial." + selection.section) : ""}
      panelClassName="spatialDetail" onClose={() => setSelected(undefined)}>
      {selection && ids && <>
        {selection.groups.length > 64 && <div className="spatialBatch">
          <button type="button" className="iconButton" disabled={!batch} onClick={() => setBatch(batch - 64)}
            aria-label={t("spatial.previous")}><Icon name="chevron-left" /></button>
          {t("spatial.batch", { first: batch + 1, last: batch + ids.length })}
          <button type="button" className="iconButton" disabled={batch + ids.length >= selection.groups.length}
            onClick={() => setBatch(batch + 64)} aria-label={t("spatial.next")}><Icon name="chevron-right" /></button>
        </div>}
        <div className="spatialDetailContent">
          <CaptureBrowser key={batch} mode="captures" live={false} activeNotificationId={notificationId}
            pipelineNames={pipelineNames} notificationFilter={stableFilter} timeRange={notificationId ? undefined : selection.range} groupIds={ids}
            embedded includeInferred={inferred} onOpenNotification={onOpenNotification && (id => {
              setSelected(undefined);
              onOpenNotification(id);
            })} />
        </div>
      </>}
    </Modal>
  </SpatialContext.Provider>;
}
