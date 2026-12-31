import React, { useEffect, useRef, useState } from "react";
import type { Notification } from "@toposync/plugin-api";
import { activityError, activityIdentifier, listActivity, listActivityNotices, matchesActivityNotice, matchesOccurrence, type ActivityNotice } from "../../util/activity";
import { fetchAutomatic, getNotification } from "../../util/api";
import type { AutomaticActivity, AutomaticIntent } from "../../util/automatic";
import { i18n } from "../../util/i18n";
import { ActivityView } from "./ActivityView";
import { activityDate, activityState } from "./activityLabels";

type Props = { intent: AutomaticIntent; activity?: AutomaticActivity; place: string; startedAt?: number | null; observing?: boolean };

// The server timestamp belongs to a single activation. Never infer one from the browser clock.
export function AutomaticNotice(props: Props) {
  return <NoticeSession key={`${props.intent.id}:${props.startedAt ?? ""}`} {...props} />;
}

function NoticeSession({ intent, activity, place, startedAt, observing }: Props) {
  const { t, locale } = i18n.useI18n();
  const [since, setSince] = useState(startedAt);
  const [first, setFirst] = useState<ActivityNotice | null>(null);
  const [history, setHistory] = useState(false);
  const [detail, setDetail] = useState<ActivityNotice | null>(null);
  const [status, setStatus] = useState("");
  const [attempt, setAttempt] = useState(0);
  const [checking, setChecking] = useState(false);
  const retry = useRef<AbortController | null>(null);
  const deadline = useRef<number | null>(null);
  const firstId = useRef<string | null>(null);
  const heading = useRef<HTMLButtonElement | null>(null);
  const previous = useRef<HTMLButtonElement | null>(null);
  const historySelection = useRef<HTMLButtonElement | null>(null);
  const active = intent.requested && (activity?.state === "active" || activity?.state === "waiting");
  const shown = Boolean(detail || history);
  useEffect(() => () => retry.current?.abort(), []);
  useEffect(() => {
    if (history && !detail && historySelection.current?.isConnected) historySelection.current.focus();
    else if (shown) heading.current?.focus();
    else previous.current?.focus();
  }, [detail, history]);

  useEffect(() => {
    if (!active || since == null || shown || first?.in_app_notification_id) return;
    const controller = new AbortController();
    const hintAt = deadline.current ??= performance.now() + 120_000;
    let timer: ReturnType<typeof setTimeout>;
    let delay = 800, loading = false, scheduled = false, pending = false, stopped = false;
    let failures = 0;
    const suspended = () => stopped || controller.signal.aborted || document.hidden || !navigator.onLine;
    const load = async () => {
      clearTimeout(timer);
      scheduled = false;
      if (suspended()) return;
      if (loading) { pending = true; return; }
      loading = true;
      pending = false;
      try {
        const { occurrences } = await listActivityNotices(intent.id, { since }, controller.signal);
        if (controller.signal.aborted) return;
        failures = 0;
        const item = occurrences[0];
        if (firstId.current && item?.id !== firstId.current) {
          stopped = true; setFirst(null); setStatus("unavailable"); return;
        }
        if (item && matchesActivityNotice(item, intent.id, since)) {
          firstId.current = item.id;
          setFirst(item);
          if (item.in_app_notification_id) { stopped = true; setStatus(""); return; }
        }
        setStatus(performance.now() >= hintAt ? (item ? "pending" : "noNotice") : "");
      } catch (error) {
        if (controller.signal.aborted) return;
        const reason = activityError(error);
        setStatus(reason);
        if (reason !== "failed" && reason !== "storageUnavailable") { stopped = true; return; }
        failures++;
      } finally { loading = false; }
      if (suspended()) return;
      // Two minutes changes the guidance, never the lifetime of the subscription.
      const interval = performance.now() < hintAt ? delay : 15000;
      const backoff = Math.min(30000, 1000 * 2 ** failures);
      timer = setTimeout(load, failures ? backoff : pending ? 250 : interval);
      delay = Math.min(delay * 1.5, 7500);
    };
    const wake = () => {
      if (suspended() || scheduled) return;
      if (loading) { pending = true; return; }
      scheduled = true;
      clearTimeout(timer);
      timer = setTimeout(load, 250);
    };
    void load();
    document.addEventListener("visibilitychange", load);
    window.addEventListener("online", load);
    window.addEventListener("offline", load);
    window.addEventListener("toposync:activity-update", wake);
    return () => {
      controller.abort(); clearTimeout(timer);
      document.removeEventListener("visibilitychange", load);
      window.removeEventListener("online", load);
      window.removeEventListener("offline", load);
      window.removeEventListener("toposync:activity-update", wake);
    };
  }, [intent.id, active, since, shown, attempt, first?.in_app_notification_id]);

  async function testAgain() {
    if (checking) return;
    const controller = new AbortController();
    retry.current = controller;
    setChecking(true);
    try {
      // A late notice may have arrived between the last check and the click.
      if (!first?.in_app_notification_id && since != null) {
        const [item] = (await listActivityNotices(intent.id, { since }, controller.signal)).occurrences;
        if (controller.signal.aborted) return;
        if (item && matchesActivityNotice(item, intent.id, since) && (!firstId.current || item.id === firstId.current)) {
          firstId.current = item.id;
          setFirst(item);
          setStatus(item.in_app_notification_id ? "" : "pending");
          return;
        }
      }
      const latest = await listActivityNotices(intent.id, {}, controller.signal);
      if (controller.signal.aborted) return;
      if (latest.occurrences.some(item => item.status !== "CLOSE")) {
        setStatus("leave"); return;
      }
      const { captured_at } = await fetchAutomatic(controller.signal);
      if (controller.signal.aborted) return;
      if (!captured_at) { setStatus("failed"); return; }
      deadline.current = null;
      firstId.current = null;
      setSince(captured_at); setFirst(null); setStatus(""); setAttempt(value => value + 1);
    } catch (error) {
      if (!controller.signal.aborted) setStatus(activityError(error));
    } finally { if (!controller.signal.aborted) setChecking(false); }
  }

  const received = !!first?.in_app_notification_id;
  const videoSources = activity?.diagnostics?.native_observation?.sources;
  const ready = observing || (Array.isArray(videoSources) && videoSources.some(source => source?.video === "healthy"));
  const hint = status === "noNotice" && !ready ? "waiting" : status || (received ? "received" : !active || since == null ? "" : first ? "pending" :
    ready ? "walk" : "waiting");
  const back = () => detail ? setDetail(null) : setHistory(false);
  return <section className="automaticNotice" lang={locale} aria-label={t("activity.selectedHistory", { place })}
    onKeyDown={event => {
      if (event.key === "Escape" && shown && !event.defaultPrevented && !event.currentTarget.querySelector('[role="alertdialog"]')) {
        event.stopPropagation(); back();
      }
    }}>
    <div hidden={shown}>
      {hint && <p role="status" aria-atomic="true">{t(`activity.${hint}`, { place })}</p>}
      <div className="activityActions">
        {first && received && <button className="primaryButton" type="button"
          data-occurrence-id={first.id} data-notification-id={first.in_app_notification_id}
          onClick={event => { previous.current = event.currentTarget; setDetail(first); }}>{t("activity.openNotice")}</button>}
        <button className="chipButton" type="button"
          onClick={event => { previous.current = event.currentTarget; setHistory(true); }}>{t("activity.history", { place })}</button>
        {active && (since == null || received || status) && <button className="chipButton" type="button" disabled={checking}
          onClick={() => void testAgain()}>{t("activity.test", { place })}</button>}
      </div>
    </div>
    {shown && <button ref={heading} className="chipButton" type="button"
      onClick={back}>{t("activity.back")}</button>}
    {history && <div hidden={!!detail}><ActivityHistory mode="notifications" objectiveId={intent.id} place={place}
      onOpen={(item, target) => { historySelection.current = target; setDetail(item); }} /></div>}
    {detail && <NoticeDetail item={detail} place={place} sources={activity?.sources}
      expectPhoto={detail === first ? intent.consequence.parameters.captures_enabled === true : undefined} />}
  </section>;
}

export function ActivityHistory({ mode, objectiveId, place, onOpen }: {
  mode: "notifications" | "occurrences";
  objectiveId: string;
  place: string;
  onOpen: (item: ActivityNotice, target: HTMLButtonElement) => void;
}) {
  const notifications = mode === "notifications";
  const { t, locale } = i18n.useI18n();
  const [items, setItems] = useState<ActivityNotice[]>([]);
  const [changed, setChanged] = useState(false);
  useEffect(() => {
    const update = () => setChanged(true);
    window.addEventListener("toposync:activity-update", update);
    return () => window.removeEventListener("toposync:activity-update", update);
  }, []);
  const [before, setBefore] = useState<string>();
  const [next, setNext] = useState<string | null>(null);
  const [loading, setLoading] = useState(true);
  const [error, setError] = useState("");
  const [refresh, setRefresh] = useState(0);
  useEffect(() => {
    const controller = new AbortController();
    setLoading(true); setError("");
    void listActivity(objectiveId, { before }, controller.signal, mode).then(page => {
      if (controller.signal.aborted) return;
      const results = page.occurrences.filter(item => notifications ? matchesActivityNotice(item, objectiveId) : matchesOccurrence(item, objectiveId));
      setItems(previous => before ? [...previous, ...results] : results);
      setNext(page.next_cursor);
    }).catch(error => {
      if (!controller.signal.aborted) setError(activityError(error));
    }).finally(() => { if (!controller.signal.aborted) setLoading(false); });
    return () => controller.abort();
  }, [objectiveId, before, refresh, mode, notifications]);
  return <div className="automaticNoticeHistory">
    <h4>{t(notifications ? "activity.selectedHistory" : "activity.occurrences.selectedHistory", { place })}</h4>
    {changed && <p role="status">{t(notifications ? "activity.historyChanged" : "activity.occurrences.historyChanged")}</p>}
    {items.map(item => <div className="activityActions" key={item.id} data-occurrence-id={item.id}
      data-notification-id={item.in_app_notification_id}>
      <span id={`notice-time-${item.id}`}>{activityDate(locale, item.created_at)} · {activityState(t, item)}</span>
      {!notifications || item.in_app_notification_id ? <button className="chipButton" type="button" aria-describedby={`notice-time-${item.id}`}
        onClick={event => onOpen(item, event.currentTarget)}>{t(notifications ? "activity.openNotice" : "activity.occurrences.openNotice")}</button>
        : <span>{t("activity.pending")}</span>}
    </div>)}
    {loading ? <p role="status">{t("activity.loading")}</p> : error ? <p role="alert">{t(`activity.${error}`)}</p> :
      !items.length && <p role="status">{t(notifications ? "activity.noHistory" : "activity.occurrences.noHistory")}</p>}
    <div className="activityActions">
      {next && !error && <button className="chipButton" type="button" disabled={loading} onClick={() => setBefore(next)}>{t(notifications ? "activity.more" : "activity.occurrences.more")}</button>}
      <button className="chipButton" type="button" disabled={loading} onClick={() => { setChanged(false); setBefore(undefined); setRefresh(value => value + 1); }}>{t("activity.refresh")}</button>
    </div>
  </div>;
}

function NoticeDetail({ item, place, sources, expectPhoto }: { item: ActivityNotice; place: string; sources?: AutomaticActivity["sources"]; expectPhoto?: boolean }) {
  const { t } = i18n.useI18n();
  const [notification, setNotification] = useState<Notification | null>(null);
  const [error, setError] = useState("");
  const [refresh, setRefresh] = useState(0);
  useEffect(() => {
    const controller = new AbortController();
    setError("");
    void getNotification(item.in_app_notification_id!, { signal: controller.signal }).then(notification => {
      if (controller.signal.aborted) return;
      if (notification.id !== item.in_app_notification_id || activityIdentifier(notification) !== item.id) {
        setError("unavailable"); return;
      }
      setNotification(notification);
    }).catch(error => { if (!controller.signal.aborted) setError(activityError(error)); });
    return () => controller.abort();
  }, [item, refresh]);
  if (error) return <p role="alert">{t(`activity.${error}`)} <button type="button" className="chipButton" onClick={() => setRefresh(value => value + 1)}>{t("activity.refresh")}</button></p>;
  if (!notification) return <p role="status">{t("activity.loading")}</p>;
  return <>
    <strong><bdi>{place}</bdi></strong>
    <ActivityView notification={notification} expectPhoto={expectPhoto} sources={sources} />
  </>;
}
