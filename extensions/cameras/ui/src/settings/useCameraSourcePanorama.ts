import { useCallback, useEffect, useRef, useState } from "react";

import { CameraPanoramaRequestError, prepareCameraSourcePanorama, createCameraSourcePanorama, fetchCameraSourcePanorama, fetchCameraSourcePanoramaJob, finalizeCameraSourcePanoramaReplacement, operateCameraSourcePanorama, saveCameraSourcePanoramaCrop } from "../api/camerasApi";
import { createUniqueId } from "../parsing";
import type { PanoramaPreparation, CameraSourcePanorama, CameraSourcePanoramaArtifact, CameraSourcePanoramaCrop, CameraSourcePanoramaJob } from "../types";

export function isPanoramaJobRunning(job: CameraSourcePanoramaJob | null | undefined): boolean {
  return Boolean(job && ["queued", "preparing", "exploring", "capturing", "returning", "processing", "stopping"].includes(job.status));
}

export function useCameraSourcePanorama(cameraId: string, sourceId: string, enabled: boolean) {
  const [data, setData] = useState<CameraSourcePanorama | null>(null);
  const [loading, setLoading] = useState(enabled);
  const [connectionError, setConnectionError] = useState<unknown>(null);
  const [actionError, setActionError] = useState<unknown>(null);
  const [busy, setBusy] = useState<string | null>(null);
  const [refreshCount, setRefreshCount] = useState(0);
  const mutationGeneration = useRef(0);
  const operation = useRef<{ generation: number; name: string; jobId?: string } | null>(null);
  const mounted = useRef(true);
  const pendingCaptureMode = useRef<"capture" | "capture_static">("capture");
  const pendingRecognition = useRef(true);
  const pendingPlan = useRef<PanoramaPreparation | undefined>(undefined);
  const [plan, setPlan] = useState<PanoramaPreparation | null>(null);
  const [probe, setProbe] = useState(0);
  const checkCamera = useCallback(() => setProbe(value => value + 1), []);
  const shouldCheck = enabled && data?.preparation_version === 1 && !isPanoramaJobRunning(data.job)
    && data.camera_id === cameraId && data.source_id === sourceId && !data.candidate;
  useEffect(() => {
    setPlan(null);
    if (!shouldCheck) return;
    const controller = new AbortController();
    void prepareCameraSourcePanorama(cameraId, sourceId, controller.signal).then(result => {
      if (!controller.signal.aborted) setPlan(result);
    }).catch(() => {
      if (!controller.signal.aborted) setPlan({ decision: "photo", reason: "camera_discovery_failed" });
    });
    return () => controller.abort();
  }, [shouldCheck, cameraId, sourceId, probe, data?.job?.id]);
  const idempotencyKey = useRef<string | null>(null);
  const previousJobAtStart = useRef<string | null>(null);
  const latestJobId = useRef<string | null>(null);
  const latestJob = useRef<CameraSourcePanoramaJob | null>(null);
  const replacementAttempt = useRef<string | null>(null);

  useEffect(() => {
    mounted.current = true;
    return () => { mounted.current = false; };
  }, []);

  const refresh = useCallback(() => setRefreshCount((value) => value + 1), []);
  useEffect(() => {
    if (!enabled) { setLoading(false); return; }
    let cancelled = false;
    let timer: ReturnType<typeof setTimeout> | undefined;
    let controller: AbortController | undefined;
    let failures = 0;
    async function poll() {
      if (cancelled) return;
      controller = new AbortController();
      const currentController = controller;
      const timeout = setTimeout(() => currentController.abort(), 10_000);
      const generation = mutationGeneration.current;
      let delay = 10_000;
      try {
        // Keep observing a known job even when its source is disabled or changed.
        // Its own endpoint does not depend on the source configuration form.
        const pendingJobId = ["reconstruct", "resume", "return", "stop", "cleanup"].includes(operation.current?.name ?? "") ? operation.current?.jobId : undefined;
        const observedJobId = isPanoramaJobRunning(latestJob.current) ? latestJob.current!.id : pendingJobId;
        if (observedJobId) {
          const nextJob = await fetchCameraSourcePanoramaJob(observedJobId, controller.signal);
          if (cancelled) return;
          if (generation === mutationGeneration.current) {
            latestJob.current = nextJob;
            setData((previous) => previous ? { ...previous, job: nextJob } : previous);
          }
          if (isPanoramaJobRunning(nextJob)) {
            setConnectionError(null);
            failures = 0;
            delay = 1_500;
            // Recognition already has a saved image. Load it while the physical step continues.
            if (!["recognizing_presets", "stopping_recognition"].includes(nextJob.phase)) return;
          }
        }
        let next = await fetchCameraSourcePanorama(cameraId, sourceId, controller.signal);
        const pendingReplacement = next.replacement_pending ? next.candidate?.id : null;
        if (pendingReplacement && replacementAttempt.current !== pendingReplacement) {
          replacementAttempt.current = pendingReplacement;
          try {
            next = await finalizeCameraSourcePanoramaReplacement(cameraId, sourceId, controller.signal);
          } catch {
            // Read-only viewers still receive the current panorama. A writer
            // will finish the one-time transition on a later visit.
          }
        }
        if (cancelled) return;
        if (generation === mutationGeneration.current) {
          setData(next);
          latestJobId.current = next.job?.id ?? null;
          latestJob.current = next.job;
          if (next.job && idempotencyKey.current && next.job.id !== previousJobAtStart.current) idempotencyKey.current = null;
        }
        setConnectionError(null);
        failures = 0;
        delay = isPanoramaJobRunning(next.job) || operation.current ? 1_500 : 10_000;
      } catch (error) {
        if (cancelled) return;
        setConnectionError(error);
        delay = Math.min(15_000, 1_500 * 2 ** Math.min(++failures, 4));
      } finally {
        clearTimeout(timeout);
        if (!cancelled) {
          setLoading(false);
          timer = setTimeout(() => void poll(), delay);
        }
      }
    }
    void poll();
    const onFocus = () => { if (!cancelled) refresh(); };
    window.addEventListener("focus", onFocus);
    return () => {
      cancelled = true;
      clearTimeout(timer);
      controller?.abort();
      window.removeEventListener("focus", onFocus);
    };
  }, [cameraId, sourceId, enabled, refreshCount, refresh]);

  const perform = useCallback(async <T,>(name: string, action: () => Promise<T>, accept: (result: T) => void, jobId?: string): Promise<T | null> => {
    if (operation.current && (name !== "stop" || operation.current.name === "stop")) return null;
    const generation = ++mutationGeneration.current;
    operation.current = { generation, name, jobId };
    setBusy(name);
    setActionError(null);
    refresh();
    try {
      const result = await action();
      if (generation !== mutationGeneration.current) return null;
      if (mounted.current) accept(result);
      return result;
    } catch (error) {
      if (mounted.current && generation === mutationGeneration.current) setActionError(error);
      return null;
    } finally {
      if (generation === mutationGeneration.current) {
        operation.current = null;
        mutationGeneration.current += 1;
        if (mounted.current) { setBusy(null); refresh(); }
      }
    }
  }, [enabled, refresh]);

  const acceptJob = useCallback((job: CameraSourcePanoramaJob) => {
    const time = (value: string | number) => typeof value === "number" ? value < 1e12 ? value * 1000 : value : Date.parse(value);
    if (latestJob.current?.id === job.id && time(latestJob.current.updated_at) > time(job.updated_at)) return;
    latestJobId.current = job.id;
    latestJob.current = job;
    setData((previous) => ({ ...previous, camera_id: cameraId, source_id: sourceId, active: previous?.active ?? null, previous: previous?.previous ?? null, candidate: previous?.candidate ?? null, job }));
  }, [cameraId, sourceId]);

  const start = useCallback((captureMode: "capture" | "capture_static" = "capture", recognizePresets = true) => {
    // An uncertain create must reuse its key, even if the user clicks Retry.
    if (operation.current || (idempotencyKey.current && pendingCaptureMode.current !== captureMode)) return;
    if (!idempotencyKey.current) {
      pendingPlan.current = captureMode === "capture" && data?.preparation_version === 1 ? plan ?? undefined : undefined;
      if (captureMode === "capture" && data?.preparation_version === 1 && !pendingPlan.current?.revision) return;
      pendingCaptureMode.current = captureMode;
      pendingRecognition.current = recognizePresets;
      idempotencyKey.current = createUniqueId();
      previousJobAtStart.current = latestJobId.current;
    }
    return perform("start", async () => {
      const send = () => createCameraSourcePanorama(cameraId, sourceId, idempotencyKey.current!, captureMode, pendingRecognition.current, pendingPlan.current);
      try {
        return await send();
      } catch (error) {
        if (!(error instanceof CameraPanoramaRequestError) || error.status >= 500) throw error;
        const previous = pendingPlan.current;
        idempotencyKey.current = null;
        if (previous && error.code === "preparation_expired") {
          const next = await prepareCameraSourcePanorama(cameraId, sourceId);
          if (!mounted.current) throw error;
          setPlan(next);
          if (next.decision === previous.decision && next.binding === previous.binding
              && next.temporary_return_needed === previous.temporary_return_needed
              && JSON.stringify(next.unknown_fields) === JSON.stringify(previous.unknown_fields)) {
            pendingPlan.current = next;
            idempotencyKey.current = createUniqueId();
            try {
              return await send();
            } catch (retryError) {
              if (retryError instanceof CameraPanoramaRequestError && retryError.status < 500) idempotencyKey.current = null;
              throw retryError;
            }
          }
        } else checkCamera();
        throw error;
      }
    }, (job) => {
      idempotencyKey.current = null;
      acceptJob(job);
    });
  }, [cameraId, sourceId, perform, acceptJob, plan, data?.preparation_version, checkCamera]);

  const operate = useCallback((jobId: string, action: "stop" | "resume" | "return" | "reconstruct" | "cleanup" | "save-initial") =>
    perform(action, () => operateCameraSourcePanorama(jobId, action), acceptJob, jobId), [perform, acceptJob]);

  const saveCrop = useCallback((artifact: CameraSourcePanoramaArtifact, crop: CameraSourcePanoramaCrop) =>
    perform("crop", () => saveCameraSourcePanoramaCrop(cameraId, sourceId, artifact.id, artifact.crop_revision, crop), (next) => {
      setData((previous) => previous ? previous.active?.id === next.id ? { ...previous, active: next } : { ...previous, candidate: next } : previous);
    }), [cameraId, sourceId, perform]);

  const selectCandidate = useCallback((keepCurrent = false) => {
    if (!data?.candidate || data.revision === undefined) return Promise.resolve(null);
    return perform("select", () => finalizeCameraSourcePanoramaReplacement(cameraId, sourceId, undefined,
      { artifact_id: keepCurrent ? data.active!.id : data.candidate!.id, expected_revision: data.revision! }), setData);
  }, [cameraId, sourceId, data, perform]);

  const acceptArtifact = useCallback((next: CameraSourcePanoramaArtifact) => {
    mutationGeneration.current += 1;
    setData((previous) => previous ? previous.active?.id === next.id ? { ...previous, active: next } : { ...previous, candidate: next } : previous);
    refresh();
  }, [refresh]);

  return { plan, checkCamera, data, loading, connectionError, actionError, busy, refresh, start, operate, saveCrop, selectCandidate, acceptArtifact, clearActionError: () => setActionError(null) };
}
