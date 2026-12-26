import React, { useCallback, useEffect, useMemo, useRef, useState } from "react";
import type { HostI18n, HostUi } from "@toposync/plugin-api";
import { resolveToposyncUrl } from "@toposync/plugin-api";

import { MappingRecovery, type MappingRecoveryTarget } from "./MappingRecovery";
import { CameraPanoramaRequestError } from "../api/camerasApi";
import type { CameraSourcePanoramaArtifact, CameraSourcePanoramaCrop, CameraSourcePanoramaJob, CameraNavigationPoint, CameraNavigationPoints } from "../types";
import { exportPanoramaCrop, PanoramaCropEditor, PanoramaImage } from "./PanoramaCropEditor";
import { FULL_PANORAMA_CROP, panoramaPreviewCrop, samePanoramaCrop, validPanoramaCrop } from "./panoramaCrop";
import { isPanoramaJobRunning, useCameraSourcePanorama } from "./useCameraSourcePanorama";
import { cameraSourcePanoramaStyles } from "./cameraSourcePanoramaStyles";
import { CameraPanoramaTelemetry } from "./CameraPanoramaTelemetry";
import { CameraNavigationPointsPanel, CameraNavigationPointProgress } from "./CameraNavigationPointsPanel";
import { useCameraNavigationPoints } from "./useCameraNavigationPoints";
import { isNavigationPointJobRunning, latestNavigationPointJob, navigationPointInventory, navigationPointPersistenceOptions, navigationPointInputs } from "./navigationPoints";
import { loadPanoramaCoverage } from "../elements/panoramaCoverage";
import type { PanoramaCoverageMask } from "../elements/panoramaProjection";

function creationDate(value: string | number, locale: string): string {
  const date = new Date(typeof value === "number" && value < 1e12 ? value * 1000 : value);
  return Number.isFinite(date.getTime()) ? new Intl.DateTimeFormat(locale, { dateStyle: "medium", timeStyle: "short" }).format(date) : "";
}

function panoramaQualityApproved(artifact: CameraSourcePanoramaArtifact | null | undefined): boolean {
  const quality = artifact?.quality;
  return artifact?.quality_approved !== false
    && Boolean(quality && typeof quality === "object" && !Array.isArray(quality)
      && quality.status === "ready" && Array.isArray(quality.reasons) && quality.reasons.length === 0);
}

function panoramaReviewReason(artifact: CameraSourcePanoramaArtifact | null | undefined, candidate = false): "alignment" | "review" | null {
  const quality = artifact?.quality ?? {};
  const reasons = Array.isArray(quality.reasons) ? quality.reasons.filter((reason): reason is string => typeof reason === "string") : [];
  if (reasons.includes("independent_alignment_error")) return "alignment";
  return quality.status === "review" || reasons.length > 0 || (candidate && !panoramaQualityApproved(artifact)) ? "review" : null;
}

function captureResult(job: CameraSourcePanoramaJob, reference: CameraSourcePanoramaArtifact): string {
  if (job.result_kind !== "photo") {
    const partial = job.result_kind === "partial_panorama" || job.status === "partial" || reference.status === "partial"
      || reference.coverage?.acquisition_complete === false || job.outcomes?.acquisition === "incomplete";
    return partial ? "partial_view" : "panorama_updated";
  }
  if (!job.fallback_reason) return "saved_photo";
  if (job.fallback_reason === "stream_unavailable") return "photo_without_stream";
  return job.movement_attempted ? "photo_fallback" : "photo_no_turn";
}

function capturePhase(job: CameraSourcePanoramaJob): string {
  if (job.operation === "verify_control") return "verifying_control";
  const progress = job.coverage_progress;
  if (progress?.stage === "return_reference") return "recovering_reference";
  if (progress?.stage === "step") return "exploring_height";
  if (progress?.stage === "reference") return "finding_reference";
  if (job.capture_goal === "initial_region") return "capturing_region";
  if (progress?.stage === "pan") return progress.current_band === 0 ? "capturing_reference" : "capturing_horizontal";
  if (job.phase === "finding_reference") return "finding_reference";
  return ["settling", "stabilizing", "waiting_for_stability"].includes(job.phase) ? "stabilizing" : job.status;
}

function confirmedArtifactBands(artifact: CameraSourcePanoramaArtifact): number | null {
  const acquisition = artifact.coverage?.acquisition;
  const completed = acquisition?.progress?.bands_completed;
  if (typeof completed === "number" && Number.isInteger(completed) && completed >= 0) return completed;
  if (!acquisition?.bands || typeof acquisition.bands !== "object") return null;
  return Object.values(acquisition.bands).filter((band) => band?.complete === true).length;
}

function failureHelp(job: CameraSourcePanoramaJob): string {
  if (job.operation === "verify_control") return "control_unconfirmed_help";
  if (job.captures_accepted === 0) return job.status === "interrupted" ? "interrupted_help_empty" : "job_failed_empty";
  const singleImage = job.captures_accepted === 1;
  if (job.phase === "interrupted_processing") return singleImage ? "interrupted_processing_image" : "interrupted_processing_help";
  if (job.status === "interrupted") return singleImage ? "interrupted_image" : "interrupted_help";
  return singleImage ? "job_failed_image" : "job_failed";
}

export function CameraSourcePanoramaSection({ ui, cameraId, sourceId, cameraName, sourceName, enabled, persisted, i18n, onOpenLive, onContinueMapping, mappingRecovery }: {
  ui: HostUi; cameraId: string; sourceId: string; cameraName: string; sourceName: string; enabled: boolean; persisted: boolean; i18n: HostI18n;
  onOpenLive?: (artifact: CameraSourcePanoramaArtifact) => void;
  onContinueMapping?: () => void;
  mappingRecovery?: MappingRecoveryTarget;
}): React.ReactElement {
  const { t, locale } = i18n.useI18n();
  const text = useCallback((key: string, parameters?: Record<string, unknown>) => t(`ext.cameras.source_panorama.${key}`, parameters), [t]);
  const diagnostic = useCallback((code: string) => t(`ext.cameras.source_panorama.diagnostic_${code}`, {}, t(`ext.cameras.panorama.error_${code}`, {}, text("diagnostic_unknown"))), [t, text]);
  const number = new Intl.NumberFormat(locale).format;
  const { data, loading, connectionError, actionError, busy: actionBusy, refresh, start, operate, saveCrop, selectCandidate,
    plan, checkCamera, acceptArtifact, clearActionError } = useCameraSourcePanorama(cameraId, sourceId, persisted);
  const [recognizePresets, setRecognizePresets] = useState(false);
  const [cropOnly, setCropOnly] = useState(false);
  const [editingDraftRevision, setEditingDraftRevision] = useState<number | null>(null);
  const [editorSession, setEditorSession] = useState(0);
  const [coverage, setCoverage] = useState<PanoramaCoverageMask | null>(null);
  const [coverageLoading, setCoverageLoading] = useState(false);
  const [coverageFailed, setCoverageFailed] = useState(false);
  const [editingArtifact, setEditingArtifact] = useState<CameraSourcePanoramaArtifact | null>(null);
  const [showWhole, setShowWhole] = useState(false);
  const [showCandidate, setShowCandidate] = useState(false);
  const [notice, setNotice] = useState("");
  const [exporting, setExporting] = useState(false);
  const [exportError, setExportError] = useState(false);
  const [restoreEditorFocus, setRestoreEditorFocus] = useState(false);
  const editButton = useRef<HTMLButtonElement>(null);
  const editorContainer = useRef<HTMLDivElement>(null);
  const detailsSummary = useRef<HTMLElement>(null);
  const job = data?.job;
  const running = isPanoramaJobRunning(job);
  const missingReference = data?.active_reference_reason === "unknown_artifact" && !data.active
    && data.camera_id === cameraId && data.source_id === sourceId;
  const artifact = (showCandidate ? data?.candidate : data?.active) ?? data?.active ?? data?.candidate ?? null;
  const staticImage = artifact?.projection === "image_plane";
  const canScan = data?.capture_modes?.scan === true;
  const jobArtifact = [data?.active, data?.candidate].find((item) => item && item.id === job?.artifact_id);
  const isCandidate = (item: CameraSourcePanoramaArtifact | null | undefined) => Boolean(item && data?.candidate?.id === item.id && data?.active?.id !== item.id);
  const jobReview = panoramaReviewReason(jobArtifact, isCandidate(jobArtifact));
  const imageReview = panoramaReviewReason(artifact, isCandidate(artifact));
  const editingReview = panoramaReviewReason(editingArtifact, isCandidate(editingArtifact));
  const savedCrop = validPanoramaCrop(artifact?.crop) ? artifact.crop : FULL_PANORAMA_CROP;
  const cropped = !samePanoramaCrop(savedCrop, FULL_PANORAMA_CROP);
  const fittedCrop = artifact ? panoramaPreviewCrop(artifact) : FULL_PANORAMA_CROP;
  const fitted = !samePanoramaCrop(fittedCrop, FULL_PANORAMA_CROP);
  const physicalUnconfirmed = job?.physical_state === "stop_unconfirmed"
    || (job?.status === "interrupted" && job.physical_state === "unknown" && job.operation !== "capture_static" && job.movement_attempted !== false);
  const ownershipLost = job?.physical_state === "ownership_lost";
  const motionBlocked = physicalUnconfirmed || ownershipLost
    || plan?.reason === "external_automation_active" || plan?.reason === "motion_automation_unqualified";
  const processingOnly = job?.status === "processing" || ["queued_processing", "reconstructing", "stopping_processing", "interrupted_processing"].includes(job?.phase ?? "");
  const recognizing = ["recognizing_presets", "stopping_recognition"].includes(job?.phase ?? "");
  const canStop = job && running && (processingOnly ? job.status !== "stopping" : (job.status !== "stopping" || physicalUnconfirmed) && !ownershipLost);
  const canReconstruct = job && !running && job.can_reconstruct === true && ["failed", "interrupted", "partial"].includes(job.status);
  const canReturn = job && !running && job.can_return === true && !motionBlocked;
  const canCleanup = job && !running && job.can_cleanup === true;
  const cleanupNotice = notice === "cleanup_completed" || notice === "cleanup_pending";
  const currentEditingArtifact = editingArtifact
    ? [data?.active, data?.candidate].find((item) => item?.id === editingArtifact.id) ?? null
    : null;
  const editingStale = Boolean(editingArtifact && (!currentEditingArtifact || currentEditingArtifact.stale || currentEditingArtifact.revision !== editingArtifact.revision || currentEditingArtifact.crop_revision !== editingArtifact.crop_revision));
  const capturing = job?.status === "exploring" || job?.status === "capturing";
  const initialRegion = job?.capture_goal === "initial_region";
  const viewCount = job?.coverage_progress?.qualified_views ?? 0;
  const regionalViews = job?.coverage_progress?.policy_version === 4
    ? text(viewCount === 1 ? "region_coverage_view" : "region_coverage_views", { count: number(viewCount) })
    : [2, 3].includes(job?.coverage_progress?.policy_version ?? 0)
    ? text(viewCount === 1 ? "region_view_adaptive" : "region_views_adaptive", { count: number(viewCount), rows: number(job?.coverage_progress?.region_rows_completed ?? 0) })
    : text("region_views", { count: number(viewCount), total: number(job?.coverage_progress?.required_views ?? 6) });
  const regionReady = jobArtifact?.region_status === "ready" && !jobReview;
  const phaseKey = job?.phase === "preparing_reference" ? "preparing_reference" : job?.operation === "verify_control" && job.status === "failed" ? "control_unconfirmed" : jobReview && ["ready", "partial"].includes(job?.status ?? "") ? "review" : regionReady && job?.status === "partial" ? "region_ready" : ["queued_processing", "stopping_processing", "interrupted_processing"].includes(job?.phase ?? "") ? job?.phase : capturing && job ? capturePhase(job) : job?.status;
  const continuingAroundPendingRegion = capturing && (job?.coverage_progress?.regions_pending ?? 0) > 0
    && job?.coverage_progress?.continued_after_recovery === true && ["pan", "step"].includes(job?.coverage_progress?.stage ?? "");
  const cameraFact = job?.operation === "capture_static" || job?.physical_state === "not_applicable" ? "movement_not_applicable" : physicalUnconfirmed || ownershipLost ? "camera_stop_unconfirmed"
    : running && !processingOnly ? job?.status === "returning" ? "camera_returning" : "camera_capture_active"
      : job?.physical_state === "restored" ? "returned" : job?.physical_state === "stopped" ? "camera_stopped" : "camera_stop_unconfirmed";
  const completedArtifactBands = artifact && artifact.capture_goal !== "initial_region" ? confirmedArtifactBands(artifact) : null;
  const coverageFact = staticImage ? "coverage_current_frame" : artifact?.capture_goal === "initial_region" ? "coverage_initial_region" : artifact?.coverage?.acquisition_complete === true ? "coverage_confirmed"
    : artifact?.coverage?.acquisition_complete === false ? "coverage_pending" : "coverage_unknown";
  const presentationFact = staticImage ? "static_image" : artifact?.presentation?.status === "verified" ? "presentation_verified"
    : artifact?.presentation?.status === "unverified" ? "presentation_unverified" : "presentation_unknown";
  const duration = job?.estimated_remaining_seconds;
  const minutes = duration != null && Number.isFinite(duration) && duration > 0 ? Math.max(1, Math.ceil(duration / 60)) : null;
  const requestError = actionError instanceof CameraPanoramaRequestError ? actionError : null;
  const actionErrorKey = requestError?.code === "panorama_revision_conflict" ? "crop_conflict" : requestError?.code === "source_changed" ? "source_changed" : "action_failed";
  const actionErrorMessage = actionErrorKey !== "action_failed" || !requestError ? text(actionErrorKey) : diagnostic(requestError.code);
  const issueCodes = job?.issue_codes?.filter((code) => typeof code === "string") ?? [];
  const resumeUnavailableCode = job && job.outcomes?.acquisition !== "completed" && !job.coverage_progress?.region_complete && job.operation !== "verify_control" && !running && !job.can_resume && ["failed", "interrupted", "partial"].includes(job.status)
    ? job.resume_unavailable_code : null;
  const previewUrl = job?.preview_url ? `${job.preview_url}${job.preview_url.includes("?") ? "&" : "?"}version=${encodeURIComponent(String(job.updated_at))}` : null;
  const showJob = Boolean(job && (
    !artifact || running || physicalUnconfirmed || ownershipLost || job.error || jobReview || job.can_resume || canReturn
  ));
  const updated = Boolean(job && !showJob && data?.active && data.active.id === job.artifact_id && ["ready", "partial"].includes(job.status));
  const photoCount = job ? text(job.captures_accepted === 1 ? "accepted_image" : "accepted_images", { count: number(job.captures_accepted) }) : "";
  const captureSummary = photoCount + (initialRegion ? ` · ${regionalViews}` : job?.coverage_progress ? ` · ${text(job.coverage_progress.bands_completed === 1 ? "completed_band" : "completed_bands", { count: number(job.coverage_progress.bands_completed) })}` : "");
  const pointArtifact = editingArtifact ?? artifact;
  const pointsAvailable = Boolean(!cropOnly && pointArtifact && pointArtifact.projection !== "image_plane" && !pointArtifact.stale && panoramaQualityApproved(pointArtifact));
  const onPointArtifactApplied = useCallback((next: CameraSourcePanoramaArtifact, catalog: CameraNavigationPoints) => {
    acceptArtifact(next);
    setEditingArtifact((previous) => previous?.id === next.id ? { ...next, crop: catalog.draft?.crop ?? next.crop } : previous);
    setEditingDraftRevision(catalog.draft?.revision ?? null);
    setNotice("points_configuration_applied");
  }, [acceptArtifact]);
  const onPointDraftSaved = useCallback((catalog: CameraNavigationPoints) => setEditingDraftRevision(catalog.draft?.revision ?? null), []);
  const pointActions = useCameraNavigationPoints(cameraId, sourceId, pointsAvailable ? pointArtifact : null, persisted, onPointArtifactApplied, onPointDraftSaved);
  const pointCatalog = pointActions.catalog;
  const pointRunning = isNavigationPointJobRunning(pointActions.latestJob);
  const preparingPoints = pointRunning || ["prepare", "recognize", "resume", "stop"].includes(pointActions.busy ?? "") || pointActions.pendingRequest?.kind === "job";
  const [recovering, setRecovering] = useState(false);
  const busy = actionBusy ?? pointActions.busy ?? (pointRunning ? "points_running" : recovering ? "returning" : null);
  const canStart = enabled && data?.capture_modes?.single_frame === true && !running && !pointRunning && !editingArtifact && !busy && !pointActions.pendingRequest && pointActions.latestJob?.status !== "recovery_required";
  const pointDraftConflict = Boolean(editingArtifact && pointCatalog && editingDraftRevision !== (pointCatalog.draft?.revision ?? null));
  const editorPoints = useMemo(() => pointCatalog?.points.map((point) => ({ ...point, reason: point.reason ? diagnostic(point.reason) : null })), [pointCatalog?.points, diagnostic, locale]);
  const pointOptions = navigationPointPersistenceOptions(pointCatalog);
  const pointInventory = navigationPointInventory(pointCatalog);
  const pointPreparationReason = !enabled ? text("points_source_unavailable") : running ? text("points_pending_edits_locked")
    : pointActions.latestJob?.status === "recovery_required" ? diagnostic("point_recovery_pending")
    : pointInventory?.available_count === 0 && pointOptions.length === 1 && pointOptions[0] === "preset" ? text("points_capacity_full") : undefined;
  const guided = data?.preparation_version === 1;
  const offerScan = canScan && !motionBlocked
    && (plan?.decision === "confirm" || plan?.decision === "scan");
  const photoHint = plan?.reason === "external_automation_active" ? "active_motion"
    : plan?.reason === "ptz_profile_required" ? "diagnostic_ptz_profile_required"
    : plan?.reason === "preset_inventory_unavailable" ? "diagnostic_preset_inventory_unavailable"
    : plan?.reason === "return_capacity_unavailable" ? "no_return_slot"
    : plan?.reason === "return_pending" ? "return_pending"
    : plan?.reason === "motion_automation_unqualified" ? "diagnostic_motion_automation_unqualified"
    : plan?.reason === "control_forbidden" ? "diagnostic_control_forbidden"
    : plan?.reason === "automation_read_failed" ? "diagnostic_automation_read_failed"
    : plan?.reason === "camera_discovery_failed" ? "diagnostic_camera_discovery_failed"
    : plan?.reason === "movement_not_available" ? "photo_only" : "no_motion";
  const waitHint = plan?.reason === "replacement_pending" ? "diagnostic_replacement_pending"
    : plan?.reason === "video_source_required" ? "diagnostic_video_source_required" : "camera_wait";
  const motionInstructions = <p><strong>{text("motion_prepare")}</strong> {text("motion_prepare_help")}</p>;
  const guidedActions = !running && !editingArtifact && !data?.candidate && enabled && !pointRunning ?
    <div className="sourcePanoramaFooter">
      {!plan ? <p role="status">{text("check_camera")}</p> : <>
        <div className="sourcePanoramaPreparation">
          {offerScan ? <div className="sourcePanoramaGuidance">
            <strong>{text("motion_prepare")}</strong>
            {plan.decision === "confirm" && !(plan.unknown_fields?.length === 1 && plan.unknown_fields[0] === "patrol")
              ? <p>{text("confirm_motion")}</p>
              : <p>{text("motion_prepare_help")}{plan.decision === "confirm" && plan.unknown_fields?.[0] === "patrol" ? " " + text("confirm_patrol") : ""}</p>}
          </div> : null}
          {canScan || plan.decision === "wait" || photoHint !== "photo_only" ? <p>{text(offerScan ? "scan_intro" : plan.decision === "wait" ? waitHint : photoHint)}</p> : null}
          {!canScan && plan.decision === "photo" && photoHint === "photo_only" ? <p>{text("static_help")}</p> : null}
          {plan.temporary_return_needed ? <p>{text("temporary_position")}</p> : null}
        </div>
        {offerScan ? <button data-testid="panorama-generate" data-requires-confirmation={plan.decision === "confirm"} className={artifact ? "chipButton" : "primaryButton"} type="button" disabled={!canStart} onClick={() => { setNotice(""); void start("capture", false); }}>{text(actionBusy === "start" ? "starting" : plan.decision === "confirm" ? "confirm_capture" : "generate")}</button> : null}
        {plan.decision !== "wait" ? <button data-testid="panorama-photo" className={offerScan || artifact ? "chipButton" : "primaryButton"} type="button" disabled={!canStart} onClick={() => { setNotice(""); void start("capture_static", false); }}>{text("capture_static")}</button> : null}
        {!offerScan && photoHint !== "photo_only" && plan.reason !== "control_forbidden" ? <button type="button" className="chipButton" disabled={Boolean(busy)} onClick={checkCamera}>{text("check_again")}</button> : null}
      </>}
    </div> : null;
  const simpleJob = guided && job && (job.result_kind != null || job.operation === "capture_static");
  const motionDiagnostic = [job?.error?.code, job?.fallback_reason, ...issueCodes]
    .find(code => code === "external_automation_active" || code === "motion_automation_unqualified");
  const movementCapture = job && job.operation !== "capture_static" && job.physical_state !== "not_applicable" && !processingOnly;
  const stopRequested = movementCapture && running && (actionBusy === "stop" || job.status === "stopping");
  const stopButton = job && canStop && (!physicalUnconfirmed || processingOnly) ? (
    <button type="button" className="dangerButton" disabled={actionBusy === "stop"} onClick={() => void operate(job.id, "stop")}>
      {text(processingOnly ? "stop_processing" : movementCapture && guided ? "motion_stop_review" : "stop")}
    </button>
  ) : null;
  const activePhase = job?.operation === "capture_static" ? "saving_initial" : job?.status === "stopping" ? "status_stopping"
    : processingOnly ? "assembling" : job?.status === "returning" ? "camera_returning"
    : job?.phase === "saving_photo" || job?.status === "queued" ? "saving_initial" : "safe_scan";
  const jobHeading = job ? <>
    <div className="sourcePanoramaJobHeading" style={stopButton ? {
      position: "sticky", top: 0, zIndex: 2, background: "var(--color-application-background-secondary)", alignItems: "flex-start",
    } : undefined}>
      <strong role="status" style={{ flex: "1 1 160px" }}>{simpleJob ? text(activePhase)
        : recognizing ? text(job?.phase === "stopping_recognition" ? "points_job_status_stopping" : "points_job_status_running")
        : t(`ext.cameras.source_panorama.status_${phaseKey}`, {}, text("status_unknown"))}</strong>
      {stopButton}
    </div>
    {movementCapture && running && !physicalUnconfirmed && !ownershipLost
      ? stopRequested ? <p role="status">{text("motion_stop_requested")}</p>
        : <p className="sourcePanoramaGuidance" data-testid="panorama-motion-guidance">{text("motion_unexpected")}</p>
      : null}
  </> : null;
  const updateActions = <details className="sourcePanoramaDetails" open={!artifact ? true : undefined}><summary>{text(canScan ? "panorama_capture_review" : "static_update")}</summary>
      {!running && !editingArtifact && canScan && !motionBlocked ? <>
        {motionInstructions}
        <label className="sourcePanoramaRecognitionOption"><input type="checkbox" checked={recognizePresets} disabled={!canStart} onChange={(event) => setRecognizePresets(event.target.checked)} /> {text("points_recognition_option")}</label>
      </> : null}
      {!running && !editingArtifact && busy !== "reconstruct" ? <div className="sourcePanoramaFooter">
        {!staticImage && !motionBlocked ? <p className="cardMeta">{text(canScan ? "movement_notice" : "static_help")}</p> : null}
        {canScan && !motionBlocked ? <button type="button" className={artifact ? "chipButton" : "primaryButton"} disabled={!canStart} onClick={() => { setNotice(""); void start("capture", recognizePresets); }}>{text(busy === "start" ? "starting" : artifact ? "update_panorama" : "generate")}</button> : null}
        <button type="button" className={canScan || artifact ? "chipButton" : "primaryButton"} disabled={!canStart} onClick={() => { setNotice(""); void start("capture_static", false); }}>{text(!canScan && busy === "start" ? "starting" : "capture_static")}</button>
        {motionBlocked ? <button type="button" className="chipButton" disabled={Boolean(busy)} onClick={refresh}>{text("check_again")}</button> : null}
      </div> : null}
  </details>;
  const pointsNeedAttention = Boolean(pointRunning || pointActions.pendingRequest || pointActions.actionError
    || pointActions.connectionError || (pointActions.latestJob && pointActions.latestJob.status !== "completed"));
  const collapsePoints = guided && !editingArtifact && !pointsNeedAttention;
  const pointsPanel = <CameraNavigationPointsPanel catalog={pointCatalog} loading={pointActions.loading} connectionError={pointActions.connectionError}
    actionError={pointActions.actionError} busy={pointActions.busy} job={pointActions.latestJob} text={text} diagnostic={diagnostic} locale={locale}
    disabled={!enabled || running || recovering || !pointsAvailable} editing={Boolean(editingArtifact)} pendingKind={pointActions.pendingRequest?.kind} pendingStopped={pointActions.pendingRequest?.stopRequested}
    withinDisclosure={collapsePoints} updateActions={guided ? null : updateActions} onRefresh={() => void pointActions.refreshInventory()} onRecognize={() => void pointActions.recognize()} onStop={() => void pointActions.stop()}
    onResume={() => void pointActions.resume()} onRetryPending={() => void pointActions.retryPending()} />;
  const editorPointInfo = pointsAvailable && !pointsNeedAttention ? <>
    {pointsPanel}
    <p className="cardMeta">{text(pointCatalog?.capabilities.status !== "announced" ? "points_capability_refresh" : pointOptions[0] === "visual" ? "points_no_fast_movement" : "points_capability_unverified")}</p>
  </> : null;
  const physicalPointJob = pointRunning ? pointActions.latestJob : job?.preset_recognition?.progress;
  const cameraStatusText = physicalPointJob && isNavigationPointJobRunning(physicalPointJob) ? text(`points_job_physical_${physicalPointJob.physical_state}`) : text(cameraFact);
  const recognitionProgress = job?.preset_recognition?.progress;
  const separateRecognitionProgress = recognitionProgress && recognitionProgress.id !== pointActions.latestJob?.id
    && (recognitionProgress.status === "recovery_required" || latestNavigationPointJob([
      recognitionProgress, ...(pointActions.latestJob ? [pointActions.latestJob] : []),
    ])?.id === recognitionProgress.id) ? recognitionProgress : null;


  const compactLimitations = Boolean(artifact && !artifact.stale && panoramaQualityApproved(artifact) && !showJob
    && (artifact.coverage?.acquisition_complete === false || artifact.presentation?.status === "unverified"
      || (job?.physical_state === "stopped" && canReturn) || job?.quick_approach?.status === "unavailable"));

  useEffect(() => { setShowWhole(false); }, [artifact?.id]);
  useEffect(() => {
    if (!restoreEditorFocus || editingArtifact) return;
    const frame = window.requestAnimationFrame(() => {
      editButton.current?.focus();
      setRestoreEditorFocus(false);
    });
    return () => window.cancelAnimationFrame(frame);
  }, [editingArtifact, restoreEditorFocus]);

  useEffect(() => {
    setCoverage(null); setCoverageFailed(false);
    if (!editingArtifact?.coverage_url || !pointsAvailable) { setCoverageLoading(false); return; }
    const controller = new AbortController();
    setCoverageLoading(true);
    void loadPanoramaCoverage(editingArtifact.coverage_url, controller.signal).then((mask) => {
      if (!controller.signal.aborted) { setCoverage(mask); setCoverageLoading(false); }
    }).catch(() => { if (!controller.signal.aborted) { setCoverageFailed(true); setCoverageLoading(false); } });
    return () => controller.abort();
  }, [editingArtifact?.coverage_url, pointsAvailable]);

  function closeEditor() {
    setCropOnly(false);
    setEditingArtifact(null);
    setEditingDraftRevision(null);
    clearActionError();
    setRestoreEditorFocus(true);
  }

  function openEditor(next: CameraSourcePanoramaArtifact, areaOnly = false) {
    setCropOnly(areaOnly);
    const draft = !areaOnly && pointCatalog?.artifact_id === next.id && pointCatalog.draft?.binding_compatible ? pointCatalog.draft : null;
    setEditingArtifact(structuredClone({ ...next, crop: draft?.crop ?? next.crop }));
    setEditingDraftRevision(pointCatalog?.artifact_id === next.id ? pointCatalog.draft?.revision ?? null : null);
    setEditorSession((value) => value + 1);
    setNotice("");
    clearActionError();
    pointActions.clearActionError();
    window.requestAnimationFrame(() => editorContainer.current?.querySelector<HTMLButtonElement>("button")?.focus());
  }

  async function saveSelection(crop: CameraSourcePanoramaCrop, points: CameraNavigationPoint[] = []): Promise<boolean> {
    if (!editingArtifact || pointDraftConflict) return false;
    if (pointsAvailable) {
      const result = await pointActions.saveDraft(crop, navigationPointInputs(points), pointCatalog?.revision);
      if (!result) return false;
      setEditingDraftRevision(result.draft?.revision ?? null);
      setNotice("points_draft_saved");
      return true;
    }
    const result = await saveCrop(editingArtifact, crop);
    if (!result) return false;
    closeEditor();
    setShowWhole(false);
    setNotice("crop_saved");
    return true;
  }

  async function applySelection(crop: CameraSourcePanoramaCrop, points: CameraNavigationPoint[], prepare: boolean): Promise<boolean> {
    if (!editingArtifact || pointDraftConflict || !pointCatalog || !enabled) return false;
    const result = prepare ? await pointActions.prepare(crop, navigationPointInputs(points), pointCatalog.revision)
      : await pointActions.apply(crop, navigationPointInputs(points), pointCatalog.revision);
    if (!result) return false;
    return true;
  }

  async function downloadCrop() {
    if (!artifact || exporting) return;
    setExporting(true);
    setExportError(false);
    try {
      const blob = await exportPanoramaCrop(artifact, savedCrop);
      const objectUrl = URL.createObjectURL(blob);
      const link = document.createElement("a");
      link.href = objectUrl;
      link.download = `${cameraName.replace(/[^\p{L}\p{N}_-]+/gu, "-") || "panorama"}-${text("download_crop_suffix")}.png`;
      link.click();
      setTimeout(() => URL.revokeObjectURL(objectUrl), 1_000);
    } catch { setExportError(true); }
    finally { setExporting(false); }
  }

  async function cleanupTemporaryPositions() {
    if (!job) return;
    setNotice("");
    const result = await operate(job.id, "cleanup");
    if (!result) return;
    setNotice(result.can_cleanup ? "cleanup_pending" : "cleanup_completed");
    window.requestAnimationFrame(() => detailsSummary.current?.focus());
  }

  return <section className="card sourcePanorama" data-testid="camera-source-panorama" aria-label={text("title")}>
    <style>{cameraSourcePanoramaStyles}</style>
    <div className="cardBody">
      <div className="sourcePanoramaHeading">
        <div>
          <h3>{text(!artifact ? "reference_image" : isCandidate(artifact) ? "reference_candidate"
            : staticImage ? "reference_photo" : "reference_panorama")}</h3>
          <p>{cameraName} · {sourceName}</p>
        </div>
        {artifact ? <span className="cardMeta">{creationDate(artifact.created_at, locale)}</span> : null}
      </div>
      {mappingRecovery && plan?.reason === "control_forbidden" ? <p className="sourcePanoramaNotice" role="status">{diagnostic(plan.reason)}</p>
        : mappingRecovery && <MappingRecovery key={mappingRecovery.jobId} target={mappingRecovery}
        cameraId={cameraId} sourceId={sourceId} i18n={i18n} onBusy={setRecovering}
        disabled={!enabled || !data || loading || Boolean(connectionError || busy || running || editingArtifact || pointActions.pendingRequest)
          || motionBlocked || pointActions.latestJob?.status === "recovery_required"} />}
      {!enabled ? <p className="sourcePanoramaNotice">{text("source_unavailable")}</p> : null}
      {missingReference ? <div className="sourcePanoramaNotice" role="status">
        <p>{text("active_reference_missing")}</p>
        {!connectionError && !actionError ? <button className="chipButton" type="button" disabled={Boolean(loading || busy || running)} onClick={refresh}>{text("refresh")}</button> : null}
      </div> : null}
      {!running && movementCapture && job.status === "interrupted" && job.physical_state === "stopped"
        ? <p role="status" className="sourcePanoramaSuccess">{text("motion_stop_confirmed")}</p> : null}
      {loading ? <p role="status">{text("loading")}</p> : null}
      {connectionError ? <div className="sourcePanoramaNotice" role="status"><p>{text(data ? running ? "connection_lost" : "source_refresh_failed" : "load_failed")}</p><button className="chipButton" type="button" onClick={refresh}>{text("retry")}</button></div> : null}
      {physicalUnconfirmed || ownershipLost ? <div className="sourcePanoramaError" role="alert"><p>{text(ownershipLost ? "ownership_lost" : "stop_unconfirmed")}</p>{physicalUnconfirmed && canStop && !processingOnly ? <button className="dangerButton" type="button" disabled={busy === "stop"} onClick={() => void operate(job!.id, "stop")}>{text("retry_stop")}</button> : null}</div> : null}
      {actionError ? <div className="sourcePanoramaError" role="alert"><p>{actionErrorMessage}</p>{requestError?.message ? <details><summary>{text("original_diagnostic")}</summary><p>{requestError.message}</p></details> : null}<button type="button" className="chipButton" onClick={refresh}>{text("refresh")}</button></div> : null}
      {motionDiagnostic && (simpleJob || !job?.error || physicalUnconfirmed) && (artifact || motionDiagnostic !== plan?.reason)
        ? <p className="sourcePanoramaNotice" role="alert">{diagnostic(motionDiagnostic)}</p> : null}
      {simpleJob && job ? <>
        {running ? <div className="sourcePanoramaJob">
          {jobHeading}
          {movementCapture && !stopRequested ? <p>{photoCount} · {text("motion_leaving")}</p> : null}
          {previewUrl ? <figure className="sourcePanoramaPreview"><img src={resolveToposyncUrl(previewUrl)} alt={text("preview_alt")} /></figure> : null}
        </div> : job.can_save_initial ? <div className="sourcePanoramaNotice">
          <p role="status">{text("interrupted_photo")}</p>
          <button type="button" className="primaryButton" disabled={Boolean(busy)} onClick={() => void operate(job.id, "save-initial")}>{text("recover_photo")}</button>
        </div> : job.error ? motionDiagnostic ? null : <p className="sourcePanoramaNotice" role="alert">{job.movement_attempted ? text(failureHelp(job)) : text("photo_failed")}</p>
          : job.status === "interrupted" ? <p role="status">{text("status_interrupted")}</p>
          : jobArtifact ? <p role="status">{text(captureResult(job, jobArtifact))}</p> : null}
        {["panorama_storage_full", "insufficient_disk_space"].includes(job.fallback_reason ?? "") ? <p>{text("limited_storage")}</p> : null}
        {!running && job.movement_attempted && job.physical_state !== "restored" && !ownershipLost && !physicalUnconfirmed ?
          <p role="alert" className="sourcePanoramaGuidance">{text(job.physical_state === "stopped" && job.outcomes?.return === "pending" && issueCodes.includes("motion_not_observed")
            ? "stopped_away" : "check_position")}</p> : null}
        {canReturn && !compactLimitations ? <button className="chipButton" type="button" disabled={Boolean(busy)} onClick={() => void operate(job.id, "return")}>{text("return_camera")}</button> : null}
      </> : showJob && job ? <div className="sourcePanoramaJob" data-state={job.status}>
        {job.operation !== "verify_control" ? <ol className="sourcePanoramaMilestones" aria-label={text("milestones")} style={{ gridTemplateColumns: `repeat(${job.recognize_presets && job.operation !== "capture_static" ? 4 : 3}, minmax(0, 1fr))` }}>
          {(job.recognize_presets && job.operation !== "capture_static" ? ["capture", "assemble", "presets", "result"] : ["capture", "assemble", "result"]).map((step, index, steps) => {
            const current = recognizing ? 2 : processingOnly ? 1 : ["ready", "partial"].includes(job.status) ? steps.length - 1 : 0;
            const complete = (job.status === "ready" || regionReady || recognizing) && !jobReview && index < current
              && (step !== "capture" || !job.outcomes || ["completed", "sufficient"].includes(job.outcomes.acquisition))
              && (step !== "presets" || job.preset_recognition?.status === "completed");
            return <li key={step} aria-current={index === current ? "step" : undefined} data-complete={complete ? "true" : undefined}><span aria-hidden="true">{complete ? "✓" : index + 1}</span>{text(`milestone_${step}`)}</li>;
          })}
        </ol> : null}
        {jobHeading}
        {job.operation === "verify_control" ? <p>{text(job.control_checks_passed === 1 ? "control_check_passed" : "control_checks_passed", { count: number(job.control_checks_passed ?? 0) })}</p> : <p>{captureSummary}{running && !processingOnly && minutes ? ` · ${text(minutes === 1 ? "remaining_one" : "remaining", { count: number(minutes) })}` : ""}</p>}
        {job.outcomes ? <div data-testid="panorama-independent-outcomes">{(["acquisition", "reconstruction", "return"] as const).map((stage) => <p key={stage}><strong>{text(`outcome_${stage}`)}: </strong>{text(`outcome_${job.outcomes![stage]}`)}</p>)}</div> : null}
        {job.coverage_progress?.primary_complete === true ? <p className="sourcePanoramaSuccess" role="status">{text("reference_captured")}</p> : null}
        {continuingAroundPendingRegion ? <p className="sourcePanoramaNotice" role="status" data-testid="panorama-continuing-with-gaps">{text("continuing_with_gaps")}</p> : null}
        {running ? <>
          <p className="cardMeta">{text(recognizing ? "recognition_background" : processingOnly ? "processing_background" : movementCapture ? "motion_leaving" : "capture_background")}</p>
          {previewUrl ? <figure className="sourcePanoramaPreview"><img src={resolveToposyncUrl(previewUrl)} alt={text("preview_alt")} /><figcaption>{text("preview_label")}</figcaption></figure> : null}
        </> : null}
        {job.error && !physicalUnconfirmed ? <div className="sourcePanoramaNotice"><p>{text(failureHelp(job))}</p>{job.error.code !== resumeUnavailableCode ? <p>{diagnostic(job.error.code)}</p> : null}{job.error.message ? <details><summary>{text("original_diagnostic")}</summary><p>{job.error.message}</p></details> : null}</div> : null}
        {jobReview && ["ready", "partial"].includes(job.status) ? <p className="sourcePanoramaNotice" data-testid="panorama-job-quality-warning">{text(`quality_${jobReview}_job`)}</p> : job.status === "partial" ? <p className={regionReady ? "sourcePanoramaSuccess" : "sourcePanoramaNotice"}>{text(regionReady ? "region_ready_help" : "partial_help")}</p> : null}
        {!artifact ? <p className="cardMeta" data-testid="panorama-camera-state"><strong>{text("fact_camera")}: </strong><span>{cameraStatusText}</span></p> : null}
        {resumeUnavailableCode ? <p className="sourcePanoramaNotice" role="status" data-testid="panorama-resume-unavailable">{diagnostic(resumeUnavailableCode)}</p> : null}
        <div className="sourcePanoramaActions">
          {canReconstruct ? <div className="sourcePanoramaReconstruct"><button className={job.status === "failed" ? "primaryButton" : "chipButton"} type="button" disabled={Boolean(busy || editingArtifact)} aria-describedby={`panorama-reconstruct-${job.id}`} onClick={() => void operate(job.id, "reconstruct")}>{text(busy === "reconstruct" ? "reconstruct_starting" : "reconstruct")}</button><p className="cardMeta" id={`panorama-reconstruct-${job.id}`}>{text("reconstruct_hint")}</p></div> : null}
          {!running && job.can_resume && !motionBlocked ? <button className={canReconstruct && job.status === "failed" ? "chipButton" : "primaryButton"} type="button" disabled={Boolean(busy || editingArtifact)} onClick={() => void operate(job.id, "resume")}>{text(job.status === "partial" ? "complete_capture" : "resume")}</button> : null}
          {canReturn ? <button className="chipButton" type="button" disabled={Boolean(busy)} onClick={() => void operate(job.id, "return")}>{text("return_camera")}</button> : null}
        </div>
      </div> : null}
      {separateRecognitionProgress ? <CameraNavigationPointProgress job={separateRecognitionProgress} catalog={pointCatalog} text={text} diagnostic={diagnostic} locale={locale} connectionError={connectionError} busy={actionBusy} onStop={running && job ? () => void operate(job.id, "stop") : undefined} /> : null}
      {!simpleJob && job?.preset_recognition && !job.preset_recognition.progress && ["deferred", "unavailable", "skipped"].includes(job.preset_recognition.status) ? <p className="cardMeta" role="status">{text(job.preset_recognition.status === "deferred" ? "points_recognition_deferred" : job.preset_recognition.reason === "no_presets" ? "points_recognition_empty" : "points_recognition_unavailable")}</p> : null}
      {!simpleJob && job?.preset_recognition && !job.preset_recognition.progress && ["failed", "interrupted"].includes(job.preset_recognition.status) ? <p className="sourcePanoramaNotice" role="status">{text(`points_recognition_${job.preset_recognition.status}`)}</p> : null}
      {!simpleJob && updated && !compactLimitations ? <p className={artifact?.coverage?.acquisition_complete === false ? "sourcePanoramaNotice" : "sourcePanoramaSuccess"} role="status">{text(artifact?.coverage?.acquisition_complete === false ? "panorama_updated_partial" : "panorama_updated")}</p> : null}
      {!simpleJob && !showJob && canReturn && !compactLimitations ? <div className="sourcePanoramaNotice"><p>{cameraStatusText}</p><button className="chipButton" type="button" disabled={Boolean(busy)} onClick={() => void operate(job!.id, "return")}>{text("return_camera")}</button></div> : null}
      {notice && !cleanupNotice ? <p className="sourcePanoramaSuccess" role="status">{text(notice)}</p> : null}
      {data?.active && data.candidate && !editingArtifact ? <div className="sourcePanoramaActions" role="group" aria-label={text("compare_versions")}>
        {guided ? <><p>{text("kept_current")}</p><button type="button" className="chipButton" disabled={Boolean(busy) || running} onClick={() => void selectCandidate(true).then(result => { if (result) setShowCandidate(false); })}>{text("keep_current")}</button></> : null}
        <button type="button" className="chipButton" aria-pressed={!showCandidate} onClick={() => setShowCandidate(false)}>{text(guided ? "view_current" : "current_panorama")}</button>
        <button type="button" className="chipButton" aria-pressed={showCandidate} onClick={() => setShowCandidate(true)}>{text(guided ? "view_new" : "new_panorama")}</button>
      </div> : null}
      {editingArtifact ? <div ref={editorContainer}>
        <PanoramaCropEditor ui={ui} key={`${editingArtifact.id}:${editingArtifact.crop_revision}:${editorSession}`} artifact={editingArtifact} busy={Boolean(busy)} saveDisabled={editingStale || pointDraftConflict || Boolean(pointActions.pendingRequest) || (pointsAvailable && !pointCatalog)} editingLocked={editingStale || pointDraftConflict || Boolean(pointActions.pendingRequest)} contextLabel={`${cameraName} · ${sourceName}`} points={pointsAvailable ? editorPoints : undefined} coverage={coverage} persistenceOptions={pointOptions} presetCapacity={pointInventory && !pointInventory.stale ? pointInventory.available_count : null} preparing={preparingPoints} prepareDisabledReason={pointPreparationReason}
          onApply={pointsAvailable ? (crop, points) => applySelection(crop, points, false) : undefined}
          onDeletePoints={pointsAvailable ? pointActions.deletePoints : undefined}
          catalogRevision={pointCatalog?.revision}
          onPrepare={pointsAvailable ? (crop, points) => applySelection(crop, points, true) : undefined}
          onStopPreparation={() => void pointActions.stop()} pointInfo={editorPointInfo} feedback={<>
          {pointsAvailable ? pointsNeedAttention && pointsPanel : !cropOnly && !staticImage ? <p className="sourcePanoramaNotice">{text("points_geometry_required")}</p> : null}
          {notice && pointsAvailable ? <p className="sourcePanoramaSuccess" role="status">{text(notice)}</p> : null}
          {pointsAvailable && coverageLoading ? <p role="status">{text("points_coverage_loading")}</p> : null}
          {pointsAvailable && (coverageFailed || !editingArtifact.coverage_url) ? <p className="sourcePanoramaNotice" role="status">{text("points_coverage_failed")}</p> : null}
          {editingReview ? <p className="sourcePanoramaNotice" role="status" data-testid="panorama-crop-quality-warning">{text(`quality_${editingReview}_warning`)}</p> : null}
          {actionError ? <div className="sourcePanoramaError" role="alert"><p>{actionErrorMessage}</p>{requestError?.message ? <details><summary>{text("original_diagnostic")}</summary><p>{requestError.message}</p></details> : null}</div> : null}
          {editingStale || pointDraftConflict ? <div className="sourcePanoramaNotice" role="status"><p>{text(pointDraftConflict ? "points_draft_conflict" : "crop_changed")}</p><button type="button" className="chipButton" onClick={() => artifact ? openEditor(artifact) : closeEditor()}>{text("reload_selection")}</button></div> : null}
        </>} text={text} locale={locale} onSave={saveSelection} onClose={closeEditor} />
      </div> : artifact ? <>
        {artifact.stale ? <p className="sourcePanoramaNotice" role="status">{text(artifact.stale_reason === "source_unavailable" ? "source_missing" : "source_changed")}</p> : null}
        {!compactLimitations && artifact.presentation?.status === "unverified" ? <p className="sourcePanoramaNotice" role="status">{text("presentation_warning")}</p> : null}
        {imageReview ? <p className="sourcePanoramaNotice" role="status" data-testid="panorama-quality-warning">{text(`quality_${imageReview}_warning`)}</p> : !compactLimitations && !updated && artifact.coverage?.acquisition_complete === false ? <p className="sourcePanoramaNotice">{text(artifact.capture_goal === "initial_region" ? "region_scope" : "partial_artifact")}</p> : null}
        {compactLimitations ? <details className="sourcePanoramaDetails sourcePanoramaLimitations" data-testid="panorama-limitations">
          <summary>{text("limitations_summary")}</summary>
          {artifact.coverage?.acquisition_complete === false ? <p>{text(artifact.capture_goal === "initial_region" ? "region_scope" : "limitations_coverage")}</p> : null}
          {artifact.presentation?.status === "unverified" ? <p>{text("presentation_warning")}</p> : null}
          {job?.physical_state === "stopped" && canReturn ? <><p>{text("limitations_return")}</p><button className="chipButton" type="button" disabled={Boolean(busy)} onClick={() => void operate(job.id, "return")}>{text("return_camera")}</button></> : null}

        </details> : null}
        {fitted ? <div className="sourcePanoramaActions" role="group" aria-label={text("image_view")}><button type="button" className="chipButton" aria-pressed={!showWhole} onClick={() => setShowWhole(false)}>{text(cropped ? "useful_area" : "photographed_area")}</button><button type="button" className="chipButton" aria-pressed={showWhole} onClick={() => setShowWhole(true)}>{text("full_panorama")}</button></div> : null}
        <PanoramaImage ui={ui} text={text} key={artifact.id} artifact={artifact} locale={locale}
          showEventFocus={enabled && !connectionError && artifact === data?.active && artifact.camera_id === cameraId && artifact.source_id === sourceId}
          points={pointsAvailable && pointCatalog?.artifact_id === artifact.id && pointCatalog.artifact_revision === artifact.revision ? editorPoints : undefined}
          crop={showWhole ? FULL_PANORAMA_CROP : fittedCrop} label={text(showWhole || !fitted ? "panorama_alt" : cropped ? "crop_alt" : "photographed_alt")} errorLabel={text("image_failed")} />
        {isCandidate(artifact) ? <p className="sourcePanoramaNotice">{text(missingReference ? "selection_without_reference" : "selection_help")}</p> : null}
        {staticImage && !running ? <p className="cardMeta">{text(canScan ? "static_movable_help" : "static_help")}</p> : null}
        {!running ? <p className="cardMeta">{text("static_crop_help")}</p> : null}
        <div className="sourcePanoramaActions">
          {isCandidate(artifact) && data?.candidate_selectable ? <button className="primaryButton" type="button" disabled={Boolean(busy) || running} onClick={() => void selectCandidate().then((result) => { if (result) setShowCandidate(false); })}>{text(guided ? "use_new" : "use_panorama")}</button> : null}
          {guided && pointsAvailable ? <button type="button" className="primaryButton" disabled={Boolean(busy) || running} onClick={() => openEditor(artifact, true)}>{text(cropped ? "edit_crop" : "select_crop")}</button> : null}
          <button className={isCandidate(artifact) || (guided && pointsAvailable) ? "chipButton" : "primaryButton"} type="button" ref={editButton} disabled={Boolean(actionBusy) || running || (pointsAvailable && !pointCatalog)} onClick={() => openEditor(artifact)}>{text(pointsAvailable ? guided ? "manage_points" : "points_edit_configuration" : cropped ? "edit_crop" : "select_crop")}</button>
          {!staticImage && !isCandidate(artifact) && onOpenLive ? <button className="chipButton" type="button" onClick={() => onOpenLive(artifact)}>{t("ext.cameras.recipe.panorama_live")}</button> : null}
        </div>
      </> : !guided && !missingReference && canScan && !running && !loading ? <div className="sourcePanoramaEmpty"><i className="fa-solid fa-panorama" aria-hidden="true" /><h3>{text("empty_title")}</h3><p>{text("empty_help")}</p></div> : null}
      {!editingArtifact && (pointsAvailable || pointActions.latestJob || pointActions.pendingRequest) ? collapsePoints
        ? <details className="sourcePanoramaDetails"><summary>{text("points_catalog_title")}</summary>{pointsPanel}</details> : pointsPanel : null}
      {!guided && artifact && !staticImage ? <p role="status" className="cardMeta" data-testid="panorama-approach-status">{text(artifact.approach?.status === "qualified" ? "approach_qualified" : artifact.approach?.status === "candidate" ? "approach_candidate" : "approach_unavailable")}</p> : null}
      {artifact || job?.telemetry || issueCodes.length || job?.issues?.length || canCleanup || busy === "cleanup" || cleanupNotice ? <details className="sourcePanoramaDetails" data-testid="panorama-diagnostics"><summary ref={detailsSummary}>{text("details")}</summary>
        {!showJob && job && job.operation !== "verify_control" ? <p>{captureSummary}</p> : null}
        {(!showJob || simpleJob) && job?.outcomes ? <div data-testid="panorama-independent-outcomes">{(["acquisition", "reconstruction", "return"] as const).map((stage) => <p key={stage}><strong>{text(`outcome_${stage}`)}: </strong>{text(`outcome_${job.outcomes![stage]}`)}</p>)}</div> : null}
        {!showJob && resumeUnavailableCode ? <p>{diagnostic(resumeUnavailableCode)}</p> : null}
        {!showJob && canReconstruct ? <div className="sourcePanoramaReconstruct"><button className="chipButton" type="button" disabled={Boolean(busy || editingArtifact)} onClick={() => void operate(job!.id, "reconstruct")}>{text(busy === "reconstruct" ? "reconstruct_starting" : "reconstruct")}</button><p className="cardMeta">{text("reconstruct_hint")}</p></div> : null}
        {artifact ? <dl className="sourcePanoramaFacts" aria-label={text("result_facts")} data-testid="panorama-result-facts">
          <div><dt>{text("fact_image")}</dt><dd data-testid="panorama-image-state">{text(imageReview ? "image_needs_review" : "image_available")}</dd></div>
          <div><dt>{text("fact_coverage")}</dt><dd data-testid="panorama-coverage-state">{completedArtifactBands != null ? `${text(completedArtifactBands === 1 ? "confirmed_band" : "confirmed_bands", { count: number(completedArtifactBands) })} · ` : ""}{text(coverageFact)}</dd></div>
          <div><dt>{text("fact_presentation")}</dt><dd data-testid="panorama-presentation-state">{text(presentationFact)}</dd></div>
          <div><dt>{text("fact_camera")}</dt><dd data-testid="panorama-camera-state">{cameraStatusText}</dd></div>
        </dl> : null}
        {job?.telemetry ? <CameraPanoramaTelemetry telemetry={job.telemetry} text={text} locale={locale} /> : null}
        {artifact ? staticImage ? <p>{text("static_help")}</p> : <><p>{text("complete_definition")}</p><p>{text("positioning_not_validated")}</p></> : null}
        {artifact ? <div className="sourcePanoramaActions"><a className="chipButton" href={resolveToposyncUrl(artifact.image_url)} download>{text("download_full")}</a>{cropped ? <button type="button" className="chipButton" disabled={exporting} onClick={() => void downloadCrop()}>{text(exporting ? "exporting" : "download_crop")}</button> : null}</div> : null}
        {exportError ? <p className="sourcePanoramaError" role="alert">{text("export_failed")}</p> : null}
        {issueCodes.length ? <ul>{issueCodes.map((code, index) => <li key={index}>{diagnostic(code)}</li>)}</ul> : job?.issues?.length ? <p>{text("diagnostic_unknown")}</p> : null}
        {job?.issues?.length ? <details><summary>{text("original_diagnostic")}</summary><ul>{job.issues.filter((issue) => typeof issue === "string").map((issue, index) => <li key={index}>{issue}</li>)}</ul></details> : null}
        {canCleanup || busy === "cleanup" ? <div className="sourcePanoramaActions"><button className="chipButton" type="button" disabled={Boolean(busy || editingArtifact)} aria-describedby={`panorama-cleanup-${job!.id}`} onClick={() => void cleanupTemporaryPositions()}>{text(busy === "cleanup" ? "cleanup_running" : "cleanup")}</button><p className="cardMeta" id={`panorama-cleanup-${job!.id}`}>{text("cleanup_hint")}</p></div> : null}
        {cleanupNotice ? <p className={notice === "cleanup_completed" ? "sourcePanoramaSuccess" : "sourcePanoramaNotice"} role="status">{text(notice)}</p> : null}
        {artifact ? <a className="chipButton" href={resolveToposyncUrl(`/api/cameras/panorama-artifacts/${encodeURIComponent(artifact.id)}`)} target="_blank" rel="noreferrer">{text("open_report")}</a> : null}
      </details> : null}
      {onContinueMapping && data?.active && !data.active.stale && data.camera_id === cameraId && data.source_id === sourceId
        && !data.candidate && !running && !editingArtifact && !pointRunning
        && !physicalUnconfirmed && !ownershipLost && !connectionError && enabled && (
        <div className="sourcePanoramaActions">
          <button type="button" className="primaryButton" disabled={Boolean(busy || loading)} onClick={onContinueMapping}>
            {t("ext.cameras.video.continueMapping")}
          </button>
        </div>
      )}
      {guided ? artifact && guidedActions ? <details className="sourcePanoramaDetails"><summary>{text(canScan ? "panorama_capture_review" : "static_update")}</summary>{guidedActions}</details> : guidedActions : null}
      {!guided && !editingArtifact && !(pointsAvailable || pointActions.latestJob || pointActions.pendingRequest) ? updateActions : null}
    </div>
  </section>;
}
