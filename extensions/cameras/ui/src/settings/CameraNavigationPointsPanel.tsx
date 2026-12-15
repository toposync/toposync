import React, { useEffect, useState } from "react";

import type { CameraNavigationPointJob, CameraNavigationPoints } from "../types";
import type { PanoramaTranslate } from "./PanoramaCropEditor";
import { panoramaPointLabel } from "./PanoramaPointList";
import { isNavigationPointJobRunning, navigationPointInventory, pointsToRecognize } from "./navigationPoints";

export function CameraNavigationPointProgress({ job, catalog, text, diagnostic, locale, busy, connectionError, onStop, onResume }: {
  job: CameraNavigationPointJob; catalog: CameraNavigationPoints | null; text: PanoramaTranslate;
  diagnostic: (code: string) => string; locale: string; busy?: string | null; connectionError?: unknown;
  onStop?: () => void; onResume?: () => void;
}): React.ReactElement {
  const running = isNavigationPointJobRunning(job);
  const samePanorama = Boolean(catalog && job.artifact_id === catalog.artifact_id && job.artifact_revision === catalog.artifact_revision);
  const physicalState = text(`points_job_physical_${job.physical_state}`);
  const stopVerification = job.status === "recovery_required" && !job.recovery;
  const resumeAction = job.status === "recovery_required" ? stopVerification ? "points_job_verify_stop" : "points_job_recover_only" : "points_job_resume";
  const [now, setNow] = useState(Date.now());
  useEffect(() => {
    if (!running) return;
    const timer = window.setInterval(() => setNow(Date.now()), 1_000);
    return () => window.clearInterval(timer);
  }, [running]);
  const seconds = Math.max(0, Math.floor((running ? now / 1000 : job.updated_at) - (job.resumed_at ?? job.created_at)));
  const elapsed = `${Math.floor(seconds / 60)}:${String(seconds % 60).padStart(2, "0")}`;
  const current = catalog?.points.find((point) => point.id === job.current_point_id);
  const phase = job.status === "recovery_required" && !running ? "recovery_required" : job.phase;
  const knownPhase = ["starting", "preparing", "locating", "saving_original", "visiting", "centralizing", "saving_point", "validating_return", "returning_original", "reconciling", "recovering", "recovery_required"].includes(phase);
  const lastObservation = job.last_observation_at ? new Intl.DateTimeFormat(locale, { hour: "2-digit", minute: "2-digit", second: "2-digit" }).format(new Date(job.last_observation_at * 1000)) : null;
  return <div className="sourcePanoramaJob" data-testid="panorama-point-job" data-state={job.status}>
    <div className="sourcePanoramaJobHeading"><strong role="status" aria-live="polite">{text(stopVerification ? "points_job_stop_verification_required" : `points_job_status_${job.status}`)}</strong>
      {onStop && (job.can_stop || running) ? <button type="button" className="dangerButton" disabled={busy === "stop"} onClick={onStop}>{text("points_job_stop")}</button> : null}
    </div>
    {catalog && !samePanorama ? <p className="sourcePanoramaNotice" role="status">{text("points_job_other_panorama")}</p> : null}
    <p role="status">{text("points_job_progress", { ready: job.counts.ready, total: job.items.length })}{current ? ` · ${text("points_job_current", { name: panoramaPointLabel(current, catalog!.points.indexOf(current), text) })}` : ""}</p>
    {running || job.status === "recovery_required" && !stopVerification ? <p role="status">{text(knownPhase ? `points_job_phase_${phase}` : "points_job_phase_unknown")}</p> : null}
    <p className="cardMeta">{text("points_job_elapsed", { time: elapsed })}</p>
    <p className={job.physical_state === "stop_unconfirmed" ? "sourcePanoramaError" : "cardMeta"} role="status">{!running && job.status !== "recovery_required" ? text("points_job_final_physical", { state: physicalState }) : physicalState}</p>
    {lastObservation ? <p className="cardMeta">{text("points_job_last_observation", { time: lastObservation })}</p> : null}
    {running ? <p className="cardMeta">{text("points_job_background")}</p> : null}
    {connectionError ? <p className="sourcePanoramaNotice" role="status">{text("points_job_refresh_failed")}</p> : null}
    {job.error ? <p className="sourcePanoramaNotice" role="status">{diagnostic(job.error)}</p> : null}
    {job.status === "recovery_required" && job.recovery?.error && job.recovery.error !== job.error ? <p className="sourcePanoramaNotice" role="status">{diagnostic(job.recovery.error)}</p> : null}
    {job.items.length ? <details open={job.status === "partial" || job.status === "failed" || job.status === "recovery_required"}><summary>{text("points_job_results")}</summary><ul>{job.items.map((item, index) => {
      const point = catalog?.points.find((candidate) => candidate.id === item.point_id);
      return <li key={item.point_id}>{point ? panoramaPointLabel(point, catalog!.points.indexOf(point), text) : text("point_unnamed", { count: index + 1 })}: {text(item.status === "running" ? "point_preparing" : `point_${item.status}`)}{item.error ? ` · ${diagnostic(item.error)}` : ""}</li>;
    })}</ul></details> : null}
    {onResume && job.can_resume && !running && (samePanorama || job.status === "recovery_required") ? <>{job.status === "recovery_required" ? <p className="cardMeta">{text(`${resumeAction}_hint`)}</p> : null}<button type="button" className="chipButton" disabled={Boolean(busy)} onClick={onResume}>{text(resumeAction)}</button></> : null}
  </div>;
}

export function CameraNavigationPointsPanel({ catalog, loading, connectionError, actionError, busy, job, text, diagnostic, locale,
  disabled, editing, pendingKind, pendingStopped, withinDisclosure, updateActions, onRefresh, onRecognize, onStop, onResume, onRetryPending }: {
  catalog: CameraNavigationPoints | null; loading: boolean; connectionError: unknown; actionError: unknown; busy: string | null;
  job: CameraNavigationPointJob | null; text: PanoramaTranslate; diagnostic: (code: string) => string; locale: string;
  disabled?: boolean; editing?: boolean; pendingKind?: "apply" | "job"; pendingStopped?: boolean;
  withinDisclosure?: boolean; updateActions?: React.ReactNode;
  onRefresh: () => void; onRecognize: () => void; onStop: () => void; onResume: () => void; onRetryPending: () => void;
}): React.ReactElement {
  const inventory = navigationPointInventory(catalog);
  const inventoryCurrent = catalog?.inventory.status === "current" && !inventory?.stale;
  const recognize = pointsToRecognize(catalog?.points ?? []);
  const running = isNavigationPointJobRunning(job);
  const errorCode = actionError && typeof actionError === "object" && "code" in actionError ? String(actionError.code) : "panorama_request_failed";
  const catalogError = connectionError && typeof connectionError === "object" && "code" in connectionError
    && connectionError.code !== "panorama_request_failed" ? diagnostic(String(connectionError.code)) : text("points_catalog_error");
  const Inventory = withinDisclosure ? "div" : "details";
  const refreshButton = <button className="chipButton" type="button" disabled={Boolean(busy) || running || disabled} onClick={onRefresh}>{text(busy === "inventory" ? "points_inventory_loading" : "points_inventory_refresh")}</button>;
  return <section className="sourcePanoramaPointCatalog" aria-label={text("points_catalog_title")} data-testid="panorama-point-catalog">
    <div className="sourcePanoramaHeading">{editing ? <p className="cardMeta">{inventoryCurrent && inventory?.used_count != null && inventory.maximum_count != null ? text("points_inventory_capacity", { used: inventory.used_count, total: inventory.maximum_count }) : text("points_catalog_title")}</p> : <div>{!withinDisclosure && <h3>{text("points_catalog_title")}</h3>}<p>{text("points_catalog_help")}</p></div>}
      {editing ? refreshButton : null}
    </div>
    {loading && !catalog ? <p role="status">{text("points_catalog_loading")}</p> : null}
    {connectionError && !running ? <p className="sourcePanoramaNotice" role="status">{catalogError}</p> : null}
    {catalog ? <>
      {catalog.inventory.status !== "current" ? <p className="cardMeta">{text(catalog.inventory.status === "not_queried" || catalog.inventory.status === "unknown" ? "points_inventory_unknown" : "points_inventory_stale")}</p> : null}
      {!editing && inventoryCurrent && inventory?.used_count != null && inventory.maximum_count != null ? <p className="cardMeta">{text("points_inventory_capacity", { used: inventory.used_count, total: inventory.maximum_count })}</p> : null}
      {catalog.points.length ? <p className="cardMeta">{text("points_job_progress", { ready: catalog.points.filter((point) => point.status === "ready" && !point.estimated).length, total: catalog.points.length })}</p> : !editing ? <p className="cardMeta">{text("points_catalog_empty")}</p> : null}
    </> : null}
    {!editing ? <Inventory className="sourcePanoramaDetails">
      {!withinDisclosure ? <summary>{text("preparation_update")}</summary> : null}
      <p className="cardMeta">{text("points_inventory_readonly")}</p>{refreshButton}
      {recognize.length ? <details className="sourcePanoramaDetails"><summary>{text("points_mapping_review", { count: recognize.length })}</summary><p>{text("points_recognize_hint")}</p><button className="chipButton" type="button" disabled={Boolean(disabled || busy || running || pendingKind || job?.status === "recovery_required")} onClick={onRecognize}>{text("points_recognize", { count: recognize.length })}</button></details> : null}
      {updateActions}
    </Inventory> : null}
    {actionError ? <p className="sourcePanoramaError" role="alert">{diagnostic(errorCode)}</p> : null}
    {pendingKind ? <div className="sourcePanoramaNotice" role="status"><p>{text(pendingKind === "apply" ? "points_apply_pending" : "points_job_pending")}</p><button type="button" className="chipButton" disabled={Boolean(busy)} onClick={onRetryPending}>{text(pendingKind === "apply" ? "points_apply_retry" : pendingStopped ? "points_job_stop" : "points_job_retry")}</button>{pendingKind === "job" && !editing ? <button type="button" className="dangerButton" disabled={busy === "stop" || pendingStopped} onClick={onStop}>{text("points_job_stop")}</button> : null}</div> : null}
    {job && editing && job.status === "completed" && !running ? <details><summary>{text("points_job_status_completed")} · {text("points_job_progress", { ready: job.counts.ready, total: job.items.length })}</summary>
      <CameraNavigationPointProgress job={job} catalog={catalog} text={text} diagnostic={diagnostic} locale={locale} />
    </details> : job ? <CameraNavigationPointProgress job={job} catalog={catalog} text={text} diagnostic={diagnostic} locale={locale} busy={busy} connectionError={connectionError} onStop={editing ? undefined : onStop} onResume={disabled || editing ? undefined : onResume} /> : null}
  </section>;
}
