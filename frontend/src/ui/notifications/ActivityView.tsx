import React, { createContext, useCallback, useContext, useEffect, useId, useRef, useState } from "react";
import type { Notification, NotificationDetailPanel } from "@toposync/plugin-api";
import { i18n } from "../../util/i18n";
import { isAbortError } from "../../util/api";
import { activityError, activityIdentifier, activityUrl, changeActivity, getActivity, participantEvidence, type ActivityDetail } from "../../util/activity";
import { Icon } from "../Icon";
import { ActivityEvidenceMap } from "./ActivityEvidenceMap";
import { ActivitySequence } from "./ActivitySequence";
import { activityDate, activityMeasure, activityNumber, activityOriginLabels, activitySourceLabel, activityState, type RecordedSource } from "./activityLabels";

// Keep the authorized reader and the playhead with the selection. Only the
// visible dock may fetch photos, mount extension panels or receive focus.
const DetailsOpen = createContext(true);

export function ActivitySelection({ open, onClose, title, outsidePeriod, children, extensions }: {
  open: boolean; onClose: () => void; title: React.ReactNode; outsidePeriod: React.ReactNode;
  children: React.ReactNode; extensions: React.ReactNode;
}) {
  const { t } = i18n.useI18n();
  return <DetailsOpen.Provider value={open}>
    <aside hidden={!open} className={open ? "activityPlaybackDock" : undefined}
      aria-label={t("core.ui.notifications.details.title", {}, "Notification details")}
      onKeyDown={event => { if (event.key === "Escape") onClose(); }}>
      {open && <div className="modalHeader"><strong>{title}</strong>
        <button className="iconButton" type="button" autoFocus onClick={onClose} aria-label={t("core.modal.aria.close")}><Icon name="xmark" /></button>
      </div>}
      <div className="modalBody">
        {open && outsidePeriod}
        {children}
        {open && extensions}
      </div>
    </aside>
  </DetailsOpen.Provider>;
}

type View = { key: string; data: ActivityDetail | null; error: string | null };
const pageSize = 30;

function sameVisit(view: View, identifier: string | null) {
  return view.data?.occurrence.id === identifier && view.data?.occurrence.visit_update_sequence !== undefined;
}

export function ActivitySummary({ notification }: { notification: Notification }) {
  const { t, locale } = i18n.useI18n();
  const payload = notification.payload as { data?: { occurrence?: ActivityDetail["occurrence"] } } | undefined;
  const document = payload?.data?.occurrence;
  const count = document?.participants && typeof document.participants === "object" ? Object.keys(document.participants).length : 0;
  const status = activityState(t, document);
  return <span className="notificationCardDesc">{count ? t(count === 1 ? "activity.one" : "activity.card", {
    count: activityNumber(locale, count), status,
  }) : status}</span>;
}

type ActivityViewProps =
  | { notification: Notification; expectPhoto?: boolean; sources?: RecordedSource[]; occurrenceId?: never; panels?: never }
  | { notification?: never; occurrenceId: string; panels: NotificationDetailPanel[]; expectPhoto?: never; sources?: never };

export function ActivityView({ notification, occurrenceId, panels, expectPhoto, sources }: ActivityViewProps) {
  const { t, locale } = i18n.useI18n();
  const detailsOpen = useContext(DetailsOpen);
  const identifier = notification ? activityIdentifier(notification) : occurrenceId;
  const revision = (notification?.payload as { occurrence_revision?: number } | undefined)?.occurrence_revision;
  const [refresh, setRefresh] = useState(0);
  const key = `${identifier}:${notification?.updatedAt}:${revision}:${refresh}`;
  const [view, setView] = useState<View>({ key, data: null, error: null });
  const onAccessLost = useCallback((failure: ReturnType<typeof activityError>) => {
    setView(previous => ({ ...previous, data: null, error: failure }));
  }, []);
  const [selected, setSelected] = useState("");
  const [mapSample, setMapSample] = useState<string | null>(null);
  const [page, setPage] = useState(0);
  const [confirmation, setConfirmation] = useState<"delete" | "revoke" | null>(null);
  const [busy, setBusy] = useState(false);
  const [mutationError, setMutationError] = useState<string | null>(null);
  const mutation = useRef<AbortController | null>(null);
  const confirmButton = useRef<HTMLButtonElement>(null);
  const confirmationId = useId();
  const trigger = useRef<HTMLButtonElement | null>(null);
  // A revision within the same visit must not remount the player or reset focus.
  const previousVisit = view.key !== key && sameVisit(view, identifier);
  const data = view.key === key || previousVisit ? view.data : null;
  const error = view.key === key || previousVisit ? view.error : null;
  useEffect(() => { if (!detailsOpen) setConfirmation(null); }, [detailsOpen]);
  const reload = () => setRefresh(value => value + 1);

  useEffect(() => {
    // The old request's expiry timer is cancelled as soon as the revision changes.
    if (!previousVisit || !data) return;
    const expires = Math.min(data.occurrence.expires_at, ...data.occurrence.artifacts.map(item => item.expires_at));
    const timer = setTimeout(() => setView(previous => previous.data === data
      ? { key, data: null, error: data.occurrence.expires_at * 1000 <= Date.now() ? "expired" : "changed" }
      : previous), Math.max(0, Math.min(expires * 1000 - Date.now(), 2147483647)));
    return () => clearTimeout(timer);
  }, [previousVisit, data, key]);

  useEffect(() => {
    const controller = new AbortController();
    let expiry: ReturnType<typeof setTimeout> | undefined;
    setView(previous => sameVisit(previous, identifier)
      ? { ...previous, error: null } : { key, data: null, error: null });
    setConfirmation(null); setMutationError(null);
    const invalidate = () => {
      controller.abort();
      setView({ key, data: null, error: null });
      if (document.visibilityState !== "hidden") setRefresh(value => value + 1);
    };
    if (identifier && document.visibilityState !== "hidden") {
      void getActivity(identifier, controller.signal).then(value => {
        if (controller.signal.aborted) return;
        const eventExpiry = value.occurrence.expires_at * 1000;
        const nextExpiry = Math.min(eventExpiry, ...value.occurrence.artifacts.map(item => item.expires_at * 1000));
        const remaining = nextExpiry - Date.now();
        if (remaining <= 0) { setView({ key, data: null, error: eventExpiry <= Date.now() ? "expired" : "changed" }); return; }
        setView({ key, data: value, error: null });
        expiry = setTimeout(() => {
          const ended = eventExpiry <= Date.now();
          setView({ key, data: null, error: ended ? "expired" : null });
          if (!ended) setRefresh(value => value + 1);
        }, Math.min(remaining, 2147483647));
      }).catch(error => {
        if (controller.signal.aborted || isAbortError(error)) return;
        const failure = activityError(error);
        setView(previous => sameVisit(previous, identifier) && (failure === "failed" || failure === "storageUnavailable")
          ? { ...previous, error: failure } : { key, data: null, error: failure });
      });
    } else if (!identifier) setView({ key, data: null, error: "unavailable" });
    window.addEventListener("focus", invalidate);
    window.addEventListener("toposync:activity-changed", invalidate);
    window.addEventListener("toposync:identity-gallery-changed", invalidate);
    document.addEventListener("visibilitychange", invalidate);
    return () => {
      controller.abort(); if (expiry !== undefined) clearTimeout(expiry);
      window.removeEventListener("focus", invalidate);
      window.removeEventListener("toposync:activity-changed", invalidate);
      window.removeEventListener("toposync:identity-gallery-changed", invalidate);
      document.removeEventListener("visibilitychange", invalidate);
    };
  }, [key, identifier]);
  useEffect(() => () => mutation.current?.abort(), [identifier]);
  useEffect(() => { if (confirmation) confirmButton.current?.focus(); }, [confirmation]);
  useEffect(() => { setPage(0); }, [selected, identifier]);
  useEffect(() => { setMapSample(null); }, [selected, identifier, page]);

  const apply = async () => {
    if (!data || !identifier || !confirmation || busy) return;
    const controller = new AbortController();
    mutation.current = controller; setBusy(true); setMutationError(null);
    try {
      await changeActivity(identifier, data.occurrence.revision, confirmation, controller.signal);
      if (controller.signal.aborted) return;
      setView({ key, data: null, error: null });
      window.dispatchEvent(new Event("toposync:activity-changed"));
    } catch (error) {
      if (!controller.signal.aborted && !isAbortError(error)) {
        setView({ key, data: null, error: activityError(error) });
        setMutationError(activityError(error));
      }
    } finally { if (!controller.signal.aborted) { setBusy(false); setConfirmation(null); } }
  };
  const date = (value: number) => activityDate(locale, value);
  const number = (value: number) => activityNumber(locale, value);
  const seconds = (value: number) => activityMeasure(t, locale, value, "second");
  const days = (value: number) => activityMeasure(t, locale, value, "day");
  if (!detailsOpen && !data) return null;
  if (error && !data) return <section className="activityView" aria-label={t("activity.title")}><p role="alert">{t(`activity.${error}`)}</p><button className="chipButton" type="button" onClick={reload}>{t("activity.refresh")}</button></section>;
  if (!data) return <p role="status">{t("activity.loading")}</p>;
  const occurrence = data.occurrence;
  const participants = Object.values(occurrence.participants);
  const participant = selected === "__group__" ? undefined : participants.find(item => item.id === selected) || participants[0];
  const sequence = identifier && <ActivitySequence key={`${identifier}:${participant?.id || "group"}`} identifier={identifier} participant={participant?.id || ""}
      observedEnd={occurrence.last_observed_at} clockDomain={occurrence.clock_domain} expectPhoto={expectPhoto}
      evidence={occurrence.evidence} expiresAt={occurrence.expires_at} sources={sources} detailsOpen={detailsOpen}
      onAccessLost={onAccessLost} />;
  if (!detailsOpen) return <section>{sequence}</section>;
  const samples = participant ? participantEvidence(occurrence, participant.id) : [];
  const start = Math.min(page, Math.max(0, Math.ceil(samples.length / pageSize) - 1)) * pageSize;
  const name = (item: (typeof participants)[number], index: number) => item.identification.status === "recognized" && item.identification.name
    ? item.identification.name : t("activity.anonymous", { number: index + 1 });
  const cameras = [...new Set(Object.values(occurrence.evidence).map(sample =>
    sample.camera_name || sources?.find(source => source.camera_id === sample.camera_id)?.camera_name).filter(Boolean))];
  const origins = activityOriginLabels(t, occurrence, sources);
  const visit = occurrence.visit_update_sequence !== undefined;
  const offset = occurrence.last_observed_at - occurrence.started_at;
  return <section className="activityView" lang={locale} aria-busy={previousVisit && !error} aria-label={t("activity.title")} data-occurrence-id={identifier} data-notification-id={notification?.id}>
    <h3>{t("activity.title")} · {activityState(t, occurrence)}</h3>
    {origins.all.length > 0
      ? <p>{t("activity.visitOrigins", { names: origins.all.join(", ") })}
          {origins.active.length > 0 && <><br />{t("activity.activeOrigins", { names: origins.active.join(", ") })}</>}</p>
      : cameras.length > 0 && <p>{t(cameras.length > 1 ? "activity.camerasList" : "activity.cameraList", {names: cameras.join(", ")})}</p>}
    {occurrence.continuity_uncertain ? <p>{t("activity.continuityUncertain")}</p>
      : occurrence.initial_inventory && <p>{t("activity.initialInventory")}</p>}
    {Number.isFinite(occurrence.created_at) && <p>{t("activity.when", { date: date(occurrence.created_at) })}</p>}
    {visit && Number.isFinite(offset) && offset >= 0 && occurrence.duration_status !== "incomparable_clocks"
      && <p>{t("activity.lastConfirmation", { offset: seconds(offset) })}</p>}
    {visit && occurrence.close_reason && <p>{t(`activity.reason_${occurrence.close_reason}`, {}, t("activity.reason_other"))}</p>}
    {data.maintenance_error && <p role="alert">{t("activity.maintenance_error")}</p>}
    {sequence}
    {occurrenceId && occurrenceId === occurrence.id && panels?.map(panel =>
      <React.Fragment key={panel.id}>{panel.renderOccurrence?.(occurrenceId)}</React.Fragment>)}
    {occurrence.coverage.samples_truncated && <p role="status">{t("activity.sampleLimit")}</p>}
    {occurrence.coverage.gaps && (!occurrence.coverage.samples_truncated || occurrence.duration_status === "interrupted")
      && <p>{t("activity.gap")}</p>}
    {!occurrence.enrichment_allowed && <p>{t("activity.revoked")}</p>}
    <details open={participants.length > 1 || undefined} onToggle={event => {
      if (!event.currentTarget.open) setMapSample(null);
    }}><summary>{t("activity.moreDetails")}</summary>
    <p className="muted">{t("activity.coverage")}</p>
    <div className="notificationDetailsGrid">
      {occurrence.duration_status !== "partial" && <div className="notificationDetailField">{occurrence.duration_seconds === null ? t(occurrence.duration_status === "interrupted" ? "activity.duration_interrupted" : "activity.incomparable")
        : occurrence.duration_seconds === 0 ? t("activity.singleObservation") : t("activity.duration", { seconds: seconds(occurrence.duration_seconds) })}</div>}
      <div className="notificationDetailField">{t("activity.expires", { date: date(occurrence.expires_at) })}</div>
      <div className="notificationDetailField">{t("activity.revision", { number: number(occurrence.revision) })}</div>
    </div>
    <h4>{t("activity.participants")}</h4>
    {!participants.length && <p>{t("activity.empty")}</p>}
    <div className="activityParticipants">{participants.length > 1 && <button type="button" className="notificationDetailField" aria-pressed={selected === "__group__"} onClick={() => setSelected("__group__")}>{t("activity.group")}</button>}{participants.map((item, index) => <button key={item.id} type="button" className="notificationDetailField" aria-pressed={participant?.id === item.id} onClick={() => setSelected(item.id)}>
      <strong>{name(item, index)}</strong>{item.category && <span>{item.category}</span>}<span>{t(`activity.${item.identification.status === "recognized" ? item.identification.provenance === "human" ? "human" : "automatic" : item.identification.status === "unavailable" ? "identity_unavailable" : item.identification.status}`, {}, t("activity.unknown"))}</span>
    </button>)}</div>
    <h4>{t("activity.trajectory")}{participant ? ` · ${name(participant, participants.indexOf(participant))}` : ""}</h4>
    {!samples.length ? <p>{t("activity.no_evidence")}</p> : <>
      <ol className="activityObservations" start={start + 1}>{samples.slice(start, start + pageSize).map(([identifier, sample]) => <li key={identifier}>
        <strong>{activitySourceLabel(t, sample, sources)}</strong>
        {sample.gap && <span>{t("activity.gap")}</span>}
        <span>{sample.position ? t("activity.position", { x: number(sample.position[0]), z: number(sample.position[1]) }) : t("activity.no_position")}</span>
        {sample.image_box ? <span>{t("activity.imageBox", {
          width: sample.image_box.width, height: sample.image_box.height, left: sample.image_box.box[0],
          top: sample.image_box.box[1], right: sample.image_box.box[2], bottom: sample.image_box.box[3],
        })}</span> : sample.image_box_reason && <span>{t(`activity.${sample.image_box_reason}`)}</span>}
        {sample.position && <span>{sample.position_error_metres === null ? t("activity.unknown_uncertainty") : t("activity.uncertainty", { metres: activityMeasure(t, locale, sample.position_error_metres, "metre") })}</span>}
        {sample.position && sample.coordinate_reference && sample.mapping_revision && <ActivityEvidenceMap
          key={JSON.stringify([occurrence.id, identifier, sample.mapping_revision, sample.coordinate_reference, sample.position])}
          occurrenceId={occurrence.id} evidenceId={identifier} sample={sample}
          open={mapSample === identifier} onToggle={() => setMapSample(current => current === identifier ? null : identifier)} />}
        {occurrence.artifacts.filter(item => item.evidence_id === identifier && item.image_href).map(item => <a key={item.id} href={item.image_href!} download>{t("activity.retained_image", { name: item.name })} · {t("activity.expires", { date: date(item.expires_at) })}</a>)}
        <details><summary>{t("activity.details")}</summary><small>{identifier}<br />{sample.camera_id} · {sample.source_id}<br />{t("activity.observed", { seconds: seconds(sample.observed_at) })} · {t("activity.clock", { clock: sample.clock_domain })}<br />{t("activity.coordinates", { reference: sample.coordinate_reference || "—", revision: sample.mapping_revision || "—" })}</small></details>
      </li>)}</ol>
      <div className="activityActions"><button className="chipButton" type="button" disabled={!start} onClick={() => setPage(value => value - 1)}>{t("activity.previous")}</button><span role="status">{samples.length === 1 ? t("activity.pageOne") : t("activity.page", { start: number(start + 1), end: number(Math.min(start + pageSize, samples.length)), total: number(samples.length) })}</span><button className="chipButton" type="button" disabled={start + pageSize >= samples.length} onClick={() => setPage(value => value + 1)}>{t("activity.next")}</button></div>
    </>}
    <details><summary>{t("activity.retention")}</summary>
      <ul>{(["event_text", "images", "private_identity", "diagnostics", "video"] as const).map(kind => <li key={kind}>{t(`activity.class_${kind}`)} · {t(`activity.retention_${occurrence.retention[kind].state}`, {}, t("activity.unknownState"))}</li>)}</ul>
      <p>{t("activity.diagnostic_retention", { sample: seconds(occurrence.retention.diagnostics.sample_maximum_age_seconds), session: seconds(occurrence.retention.diagnostics.session_lease_seconds) })}</p>
      {occurrence.retention.private_identity.gallery_retention && <p>{occurrence.retention.private_identity.gallery_retention.enabled
        ? t("activity.gallery_retention", { transient: days(occurrence.retention.private_identity.gallery_retention.transient_days), references: days(occurrence.retention.private_identity.gallery_retention.reference_days), history: days(occurrence.retention.private_identity.gallery_retention.curation_history_days) })
        : t("activity.gallery_retention_disabled")}</p>}
      <p>{t("activity.shared_retention")}</p>
      {occurrence.retention.private_identity.maintenance_error && <p role="alert">{t("activity.maintenance_error")}</p>}
    </details>
    <details><summary>{t("activity.context")}</summary>
      {occurrence.enrichments.filter(item => item.kind === "context" && item.participant_id === participant?.id).map((item, index) => <p key={index}>
        <strong>{t(`activity.context_${item.status}`, {}, t("activity.context_unknown"))}</strong><br />{item.text}<br />
        <small>{t("activity.observed", { seconds: seconds(item.observed_at) })} · {t("activity.recorded", { date: date(item.recorded_at) })}</small>
      </p>)}
      {!occurrence.enrichments.some(item => item.kind === "context" && item.participant_id === participant?.id) && <p>{t("activity.no_context")}</p>}
    </details>
    <details><summary>{t("activity.revisions")}</summary>
      <ol>{data.revisions.map(item => {
        const revision = item.kind === "OPEN" ? "newObservation" : item.kind === "UPDATE" ? "nextObservation"
          : item.kind === "CLOSE" ? "lastObservation" : item.kind;
        return <li key={item.revision}>{t("activity.revision", { number: number(item.revision) })} · {t(`activity.${revision}`, {}, t("activity.unknownRevision"))} · {t("activity.recorded", { date: date(item.recorded_at) })}</li>;
      })}</ol>
      {!visit && occurrence.close_reason && <p>{t("activity.reason")} · {t(`activity.reason_${occurrence.close_reason}`, {}, t("activity.reason_other"))}</p>}
    </details>
    {!!data.deliveries.length && <details><summary>{t("activity.receipts")}</summary><ul>{data.deliveries.map(item => <li key={item.id}>{t(`activity.${item.status === "failed" ? "failed_receipt" : item.status === "unknown" ? "unknown_receipt" : item.status}`, {}, t("activity.unknown_receipt"))} · {t("activity.simulated")}</li>)}</ul></details>}
    </details>
    <div className="activityActions"><button className="chipButton" type="button" disabled={busy} onClick={reload}>{t("activity.refresh")}</button><a className="chipButton" href={activityUrl(occurrence.id, "/manifest")} download>{t("activity.export")}</a>
      {data.permissions.manage ? (["revoke", "delete"] as const).map(action => <button key={action} className="chipButton" type="button" disabled={busy || previousVisit || action === "revoke" && !occurrence.enrichment_allowed} onClick={event => { trigger.current = event.currentTarget; setConfirmation(action); }}>{t(`activity.${action}`)}</button>) : <span>{t("activity.read_only")}</span>}
    </div>
    {error && <p role="alert">{t(`activity.${error}`)}</p>}
    {mutationError && <p role="alert">{t(`activity.${mutationError}`)}</p>}
    {confirmation && <div className="notificationDetailField" role="alertdialog" aria-label={t(`activity.${confirmation}`)} aria-describedby={confirmationId}><p id={confirmationId}>{t(`activity.confirm_${confirmation}`)}</p><div className="activityActions"><button ref={confirmButton} type="button" className="chipButton" disabled={busy} onClick={() => void apply()}>{t(busy ? "activity.saving" : "activity.confirm")}</button><button type="button" className="chipButton" disabled={busy} onClick={() => { setConfirmation(null); trigger.current?.focus(); }}>{t("activity.cancel")}</button></div></div>}
  </section>;
}
