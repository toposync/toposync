import { useCallback, useEffect, useRef, useState } from "react";

import { CameraPanoramaRequestError, applyCameraNavigationPointDraft, createCameraNavigationPointJob, fetchCameraNavigationPointJob, fetchCameraNavigationPoints, operateCameraNavigationPointJob, saveCameraNavigationPointDraft, stopCameraNavigationPointRequest, type CameraNavigationPointApplicationRequest, type CameraNavigationPointJobRequest, type CameraNavigationPointJobResponse } from "../api/camerasApi";
import { createUniqueId } from "../parsing";
import { deleteCameraNavigationPoints } from "../api/camerasApi";
import type { CameraNavigationPointInput, CameraNavigationPointJob, CameraNavigationPoints, CameraSourcePanoramaArtifact, CameraSourcePanoramaCrop } from "../types";
import { acceptNavigationPointJob, isNavigationPointJobRunning, latestNavigationPointJob, pointsToPrepare, pointsToRecognize } from "./navigationPoints";

export type PendingNavigationPointRequest = (
  { kind: "apply"; body: CameraNavigationPointApplicationRequest }
  | { kind: "job"; body: CameraNavigationPointJobRequest }
) & { stopRequested?: boolean };

function readPending(key: string, artifact: CameraSourcePanoramaArtifact | null): PendingNavigationPointRequest | null {
  try {
    const pending = JSON.parse(window.sessionStorage.getItem(key) ?? "null") as PendingNavigationPointRequest | null;
    const body = pending?.body;
    if (!artifact || !body || body.artifact_id !== artifact.id || body.revision !== artifact.revision
      || !Number.isInteger(body.expected_revision) || typeof body.idempotency_key !== "string" || !body.idempotency_key) return null;
    if (pending.kind === "apply" && Number.isInteger(pending.body.expected_crop_revision)) return pending;
    if (pending.kind === "job" && ["prepare", "recognize"].includes(pending.body.kind)
      && Array.isArray(pending.body.point_ids) && pending.body.point_ids.every((id) => typeof id === "string")) return pending;
  } catch { /* Storage can be disabled or contain an obsolete request. The server remains authoritative. */ }
  return null;
}

const inputsKey = (points: CameraNavigationPointInput[]) => JSON.stringify(points.map(({ id, name, u, v, persistence }) => ({ id, name, u, v, persistence })).sort((a, b) => a.id.localeCompare(b.id)));
const cropKey = (crop: CameraSourcePanoramaCrop | null) => crop && JSON.stringify([crop.u_start, crop.u_width, crop.v_start, crop.v_height]);
const cancelled = Symbol("superseded navigation point action");

export function useCameraNavigationPoints(cameraId: string, sourceId: string, artifact: CameraSourcePanoramaArtifact | null, enabled: boolean, onArtifactApplied?: (artifact: CameraSourcePanoramaArtifact, catalog: CameraNavigationPoints) => void, onDraftSaved?: (catalog: CameraNavigationPoints) => void) {
  const [catalog, setCatalog] = useState<CameraNavigationPoints | null>(null);
  const [jobs, setJobs] = useState<CameraNavigationPointJob[]>([]);
  const [loading, setLoading] = useState(enabled);
  const [connectionError, setConnectionError] = useState<unknown>(null);
  const [actionError, setActionError] = useState<unknown>(null);
  const [busy, setBusy] = useState<string | null>(null);
  const [pendingRequest, setPendingRequest] = useState<PendingNavigationPointRequest | null>(null);
  const [refreshCount, setRefreshCount] = useState(0);
  const sourceKey = JSON.stringify([cameraId, sourceId]);
  const scope = JSON.stringify([cameraId, sourceId, artifact?.id, artifact?.revision]);
  const storageKey = `toposync.navigation-points:${scope}`;
  const currentScope = useRef(scope);
  currentScope.current = scope;
  const artifactRef = useRef(artifact);
  artifactRef.current = artifact;
  const appliedCallback = useRef(onArtifactApplied);
  appliedCallback.current = onArtifactApplied;
  const savedCallback = useRef(onDraftSaved);
  savedCallback.current = onDraftSaved;
  const catalogRef = useRef<CameraNavigationPoints | null>(null);
  const jobsRef = useRef<CameraNavigationPointJob[]>([]);
  const pendingRef = useRef<PendingNavigationPointRequest | null>(null);
  const revisionFloor = useRef(-1);
  const generation = useRef(0);
  const operation = useRef<string | null>(null);
  const mounted = useRef(false);
  const stopping = useRef(new Map<string, Promise<CameraNavigationPointJob | null>>());
  const cancelledResumes = useRef(new Map<string, number>());
  const refresh = useCallback(() => setRefreshCount((value) => value + 1), []);

  useEffect(() => { mounted.current = true; return () => { mounted.current = false; generation.current += 1; }; }, []);
  useEffect(() => { jobsRef.current = []; setJobs([]); stopping.current.clear(); }, [sourceKey]);
  useEffect(() => {
    generation.current += 1;
    operation.current = null;
    catalogRef.current = null;
    revisionFloor.current = -1;
    setCatalog(null); setBusy(null); setActionError(null); setConnectionError(null); setLoading(enabled);
    pendingRef.current = readPending(storageKey, artifactRef.current);
    setPendingRequest(pendingRef.current);
  }, [scope, storageKey]);

  const valid = useCallback(() => mounted.current && currentScope.current === scope, [scope]);
  const remember = useCallback((request: PendingNavigationPointRequest | null) => {
    if (!valid()) return;
    pendingRef.current = request;
    setPendingRequest(request);
    try {
      if (request) window.sessionStorage.setItem(storageKey, JSON.stringify(request));
      else window.sessionStorage.removeItem(storageKey);
    } catch { /* Readback also recovers server-persisted application intents. */ }
  }, [storageKey, valid]);
  const acceptJob = useCallback(({ job, revision }: CameraNavigationPointJobResponse) => {
    if (!valid()) return;
    revisionFloor.current = Math.max(revisionFloor.current, revision);
    jobsRef.current = acceptNavigationPointJob(jobsRef.current, job);
    setJobs(jobsRef.current);
  }, [valid]);
  const stopKnown = useCallback((job: CameraNavigationPointJob): Promise<CameraNavigationPointJob | null> => {
    const previous = stopping.current.get(job.id);
    if (previous) return previous;
    const request = (async () => {
      try {
        const result = await operateCameraNavigationPointJob(cameraId, sourceId, job.id, "stop");
        if (!valid()) return null;
        acceptJob(result);
        const pending = pendingRef.current;
        if (pending?.kind === "job" && pending.body.idempotency_key === job.idempotency_key) remember(null);
        return result.job;
      } finally { stopping.current.delete(job.id); }
    })();
    stopping.current.set(job.id, request);
    return request;
  }, [cameraId, sourceId, valid, acceptJob, remember]);

  const acceptCatalog = useCallback((next: CameraNavigationPoints) => {
    if (!valid() || next.artifact_id !== artifactRef.current?.id || next.artifact_revision !== artifactRef.current?.revision || next.revision < revisionFloor.current) return false;
    revisionFloor.current = next.revision;
    catalogRef.current = next;
    setCatalog(next);
    jobsRef.current = next.jobs.reduce(acceptNavigationPointJob, jobsRef.current);
    setJobs(jobsRef.current);
    const pending = pendingRef.current;
    const recovered = next.application?.retry_request;
    if (!pending && recovered && ["applying", "uncertain"].includes(next.application!.status)) remember({ kind: "apply", body: recovered });
    if (pending?.kind === "job") {
      const ownJob = jobsRef.current.find((job) => job.idempotency_key === pending.body.idempotency_key);
      if (ownJob && !pending.stopRequested) remember(null);
      if (ownJob && pending.stopRequested) void stopKnown(ownJob).catch((error) => { if (valid()) setActionError(error); });
    }
    return true;
  }, [valid, remember, stopKnown]);

  useEffect(() => {
    if (!enabled) { setLoading(false); return; }
    let disposed = false;
    let timer: ReturnType<typeof setTimeout> | undefined;
    let controller: AbortController | undefined;
    let failures = 0;
    async function poll() {
      controller = new AbortController();
      let delay = 10_000;
      try {
        // Job observation and Stop remain available if the artifact or source subsequently disappears.
        const known = latestNavigationPointJob(jobsRef.current);
        if (known && (isNavigationPointJobRunning(known) || pendingRef.current?.stopRequested)) {
          const result = await fetchCameraNavigationPointJob(cameraId, sourceId, known.id, controller.signal);
          if (disposed) return;
          acceptJob(result);
        }
        if (artifact) {
          const next = await fetchCameraNavigationPoints(cameraId, sourceId, artifact.id, artifact.revision, false, controller.signal);
          if (disposed) return;
          acceptCatalog(next);
        }
        if (!disposed) { setConnectionError(null); failures = 0; }
        delay = isNavigationPointJobRunning(latestNavigationPointJob(jobsRef.current)) || operation.current || pendingRef.current ? 1_500 : 10_000;
      } catch (error) {
        if (disposed) return;
        setConnectionError(error);
        delay = Math.min(15_000, 1_500 * 2 ** Math.min(++failures, 4));
      } finally {
        if (!disposed) { setLoading(false); timer = setTimeout(() => void poll(), delay); }
      }
    }
    void poll();
    window.addEventListener("focus", refresh);
    return () => { disposed = true; clearTimeout(timer); controller?.abort(); window.removeEventListener("focus", refresh); };
  }, [cameraId, sourceId, scope, enabled, refreshCount, refresh, acceptCatalog, acceptJob]);

  const perform = useCallback(async <T,>(name: string, action: (epoch: number) => Promise<T>): Promise<T | null> => {
    if (operation.current && name !== "stop") return null;
    const epoch = ++generation.current;
    operation.current = name;
    setBusy(name); setActionError(null);
    try { return await action(epoch); }
    catch (error) {
      if (error !== cancelled && valid() && generation.current === epoch) setActionError(error);
      return null;
    } finally {
      if (valid() && generation.current === epoch) { operation.current = null; setBusy(null); refresh(); }
    }
  }, [valid, refresh]);
  const assertCurrent = (epoch: number) => { if (!valid() || generation.current !== epoch) throw cancelled; };
  const requireCatalog = () => {
    if (!artifactRef.current || !catalogRef.current) throw new CameraPanoramaRequestError("point_unavailable", "Carregue os pontos desta panorâmica antes de continuar.", 409);
    return catalogRef.current;
  };
  const requireNoPending = () => {
    if (pendingRef.current) throw new CameraPanoramaRequestError("point_request_pending", "Confirme a solicitação pendente antes de iniciar outra.", 409);
  };
  const requireMotionAvailable = () => {
    if (jobsRef.current.some((job) => job.status === "recovery_required")) throw new CameraPanoramaRequestError("point_recovery_pending", "Confira a recuperação pendente antes de iniciar outra preparação.", 409);
    if (jobsRef.current.some(isNavigationPointJobRunning)) throw new CameraPanoramaRequestError("point_preparation_busy", "Já existe uma preparação em andamento.", 409);
  };
  const save = async (crop: CameraSourcePanoramaCrop, points: CameraNavigationPointInput[], epoch: number, expectedRevision?: number) => {
    requireNoPending();
    const current = requireCatalog();
    const selected = artifactRef.current!;
    if (expectedRevision !== undefined && expectedRevision !== current.revision) throw new CameraPanoramaRequestError("point_revision_conflict", "Os pontos mudaram. Recarregue antes de salvar.", 409);
    if (current.draft?.binding_compatible && cropKey(current.draft.crop) === cropKey(crop) && inputsKey(current.draft.points) === inputsKey(points)) return current;
    const next = await saveCameraNavigationPointDraft(cameraId, sourceId, { artifact_id: selected.id, revision: selected.revision, expected_revision: expectedRevision ?? current.revision, crop, points });
    if (!valid()) throw cancelled;
    if (acceptCatalog(next)) savedCallback.current?.(next);
    assertCurrent(epoch);
    return next;
  };
  const sendPending = async (request: PendingNavigationPointRequest) => {
    remember(request);
    try {
      if (request.kind === "apply") {
        const result = await applyCameraNavigationPointDraft(cameraId, sourceId, request.body);
        if (!valid()) throw cancelled;
        acceptCatalog(result.catalog);
        if (result.application.status !== "applied") throw new CameraPanoramaRequestError("point_configuration_uncertain", "A aplicação precisa ser confirmada antes de preparar os pontos.", 503);
        remember(null);
        artifactRef.current = result.artifact;
        appliedCallback.current?.(result.artifact, result.catalog);
        return result;
      }
      const result = await createCameraNavigationPointJob(cameraId, sourceId, request.body);
      if (!valid()) throw cancelled;
      acceptJob(result);
      if (pendingRef.current?.stopRequested) await stopKnown(result.job);
      else remember(null);
      return result.job;
    } catch (error) {
      if (valid() && error instanceof CameraPanoramaRequestError && [400, 401, 403, 404, 409, 422].includes(error.status)) remember(null);
      throw error;
    }
  };
  const applySaved = async (saved: CameraNavigationPoints) => sendPending({ kind: "apply", body: {
    artifact_id: saved.artifact_id, revision: saved.artifact_revision, expected_revision: saved.revision,
    expected_crop_revision: artifactRef.current!.crop_revision, idempotency_key: createUniqueId(),
  } });
  const saveDraft = (crop: CameraSourcePanoramaCrop, points: CameraNavigationPointInput[], expectedRevision?: number) => perform("save", (epoch) => save(crop, points, epoch, expectedRevision));
  const deletePoints = (pointIds: string[], expectedRevision?: number) => perform("delete", async (epoch) => {
    requireNoPending();
    requireMotionAvailable();
    const current = requireCatalog();
    if (expectedRevision !== undefined && current.revision !== expectedRevision) throw new CameraPanoramaRequestError("point_revision_conflict", "", 409);
    const result = await deleteCameraNavigationPoints(cameraId, sourceId, {
      artifact_id: current.artifact_id, revision: current.artifact_revision, expected_revision: current.revision,
      point_ids: pointIds, delete_camera_presets: true,
    });
    assertCurrent(epoch);
    if (acceptCatalog(result.catalog)) savedCallback.current?.(result.catalog);
    if (result.failures.length) setActionError(new CameraPanoramaRequestError("point_deletion_partial", "", 409));
    return result.removed_ids;
  });
  const apply = (crop: CameraSourcePanoramaCrop, points: CameraNavigationPointInput[], expectedRevision?: number) => perform("apply", async (epoch) => {
    const saved = await save(crop, points, epoch, expectedRevision);
    assertCurrent(epoch);
    const result = await applySaved(saved);
    return result && "catalog" in result ? result : null;
  });
  const prepare = (crop: CameraSourcePanoramaCrop, points: CameraNavigationPointInput[], expectedRevision?: number) => perform("prepare", async (epoch) => {
    requireMotionAvailable();
    const saved = await save(crop, points, epoch, expectedRevision);
    assertCurrent(epoch);
    const applied = await applySaved(saved);
    assertCurrent(epoch);
    if (!applied || !("catalog" in applied)) return null;
    const identifiers = pointsToPrepare(applied.catalog.points);
    if (!identifiers.length) return null;
    const result = await sendPending({ kind: "job", body: { artifact_id: applied.catalog.artifact_id, revision: applied.catalog.artifact_revision, expected_revision: applied.catalog.revision, idempotency_key: createUniqueId(), kind: "prepare", point_ids: identifiers } });
    return result && "id" in result ? result : null;
  });
  const recognize = (pointIds?: string[]) => perform("recognize", async () => {
    requireMotionAvailable();
    requireNoPending();
    const current = requireCatalog();
    const identifiers = pointsToRecognize(current.points).filter((id) => !pointIds || pointIds.includes(id));
    if (!identifiers.length) return null;
    const result = await sendPending({ kind: "job", body: { artifact_id: current.artifact_id, revision: current.artifact_revision, expected_revision: current.revision, idempotency_key: createUniqueId(), kind: "recognize", point_ids: identifiers } });
    return result && "id" in result ? result : null;
  });
  const stopPendingJob = async (request: Extract<PendingNavigationPointRequest, { kind: "job" }>) => {
    const result = await stopCameraNavigationPointRequest(cameraId, sourceId, request.body.idempotency_key);
    if (!valid()) throw cancelled;
    if (result.job) acceptJob({ job: result.job, revision: result.revision });
    if (result.cancelled && pendingRef.current?.body.idempotency_key === request.body.idempotency_key) remember(null);
    refresh();
    return result.job;
  };
  const stop = () => {
    const resuming = operation.current === "resume" ? latestNavigationPointJob(jobsRef.current) : null;
    if (resuming) cancelledResumes.current.set(resuming.id, generation.current + 1);
    return perform("stop", async () => {
      if (pendingRef.current) remember({ ...pendingRef.current, stopRequested: true });
      const pending = pendingRef.current;
      const job = pending?.kind === "job" ? jobsRef.current.find((item) => item.idempotency_key === pending.body.idempotency_key) : latestNavigationPointJob(jobsRef.current);
      if (pending?.kind === "job" && !job) return stopPendingJob(pending);
      return job && (resuming || job.can_stop || isNavigationPointJobRunning(job)) ? stopKnown(job) : null;
    });
  };
  const resume = () => perform("resume", async () => {
    requireNoPending();
    const job = latestNavigationPointJob(jobsRef.current);
    if (!job?.can_resume) return null;
    const result = await operateCameraNavigationPointJob(cameraId, sourceId, job.id, "resume", job.revision,
      job.status === "recovery_required" ? [] : undefined);
    if (!valid()) throw cancelled;
    acceptJob(result);
    const stopEpoch = cancelledResumes.current.get(job.id);
    cancelledResumes.current.delete(job.id);
    if (stopEpoch === generation.current) {
      // The first Stop may have arrived before Resume was accepted. Stop the resumed revision too.
      await stopping.current.get(job.id)?.catch(() => null);
      return stopKnown(result.job);
    }
    return result.job;
  });
  const retryPending = () => perform("retry", async () => {
    const pending = pendingRef.current;
    if (!pending) return null;
    // A requested Stop must never turn a lost create response into a new physical job.
    if (pending.kind === "job" && pending.stopRequested) return stopPendingJob(pending);
    return sendPending(pending);
  });
  const refreshInventory = () => perform("inventory", async () => {
    const selected = artifactRef.current;
    if (!selected) return null;
    const next = await fetchCameraNavigationPoints(cameraId, sourceId, selected.id, selected.revision, true);
    acceptCatalog(next);
    return next;
  });

  return { catalog, loading, connectionError, actionError, busy, latestJob: latestNavigationPointJob(jobs), pendingRequest,
    refresh, refreshInventory, saveDraft, deletePoints, apply, prepare, recognize, stop, resume, retryPending, clearActionError: () => setActionError(null) };
}
