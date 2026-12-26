import { useEffect, useRef, useState } from "react";

import { approveAttentionRoute, CameraPanoramaRequestError, fetchAttentionRoutes, stopAttentionRouteTrial, testAttentionRoute } from "../api/camerasApi";
import { createUniqueId } from "../parsing";
import type { AttentionRoute, AttentionRouteCatalog, AttentionRouteDraft, AttentionRoutePoint, CameraPanoramaJob } from "../types";
import { insideSupport } from "./panoramaProjection";

const blankDraft: AttentionRouteDraft = { home: { id: "", revision: 0 }, sector: { id: "", revision: 0 }, region: [] };

function readPending(key: string): string {
  try { return sessionStorage.getItem(key) || ""; }
  catch { return ""; }
}

function errorCode(error: unknown): string {
  if (!(error instanceof CameraPanoramaRequestError)) return "connection_lost";
  return [401, 403].includes(error.status) ? "route_permission" : error.code;
}

const runningTrial = (route: AttentionRoute) => route.trials.find(trial => trial.status === "running");

export function useAttentionRouteTrial(job: CameraPanoramaJob | null) {
  const scope = job ? JSON.stringify([job.camera_id, job.source_id, job.id, job.revision]) : "";
  const storageKey = `toposync.attention-route:${scope}`;
  const [catalog, setCatalog] = useState<AttentionRouteCatalog | null>(null);
  const [selection, setSelection] = useState("");
  const [draft, setDraft] = useState(blankDraft);
  const [accepted, setAccepted] = useState("");
  const [gainAccepted, setGainAccepted] = useState("");
  const [reference, setReference] = useState<{ scope: string; trialId: string } | null>(null);
  const [missingPhotos, setMissingPhotos] = useState<Set<string>>(new Set());
  const [pending, setPending] = useState("");
  const [approving, setApproving] = useState(false);
  const [stopping, setStopping] = useState(false);
  const [problem, setProblem] = useState("");
  const [readError, setReadError] = useState("");
  const [revision, setRevision] = useState(0);
  const generation = useRef(0);
  const sending = useRef(false);
  const refresh = () => setRevision(value => value + 1);

  function clearReview() {
    setAccepted(""); setGainAccepted(""); setReference(null);
  }

  function remember(key: string): void {
    setPending(key);
    try {
      if (key) sessionStorage.setItem(storageKey, key);
      else sessionStorage.removeItem(storageKey);
    } catch { /* Reopening still discovers the current trial from the server. */ }
  }

  useEffect(() => {
    setCatalog(null); setSelection(""); setDraft(blankDraft); clearReview(); setMissingPhotos(new Set());
    setApproving(false); setStopping(false); setProblem(""); setReadError("");
    sending.current = false;
    setPending(scope ? readPending(storageKey) : "");
    return () => { generation.current += 1; };
  }, [scope, storageKey]);

  const active = catalog?.routes.find(runningTrial);
  const current = active ?? catalog?.routes.find(route => route.id === selection);
  const moving = Boolean(pending || catalog?.running || active);
  const running = active && runningTrial(active);
  const stopKey = running?.id || pending;

  // Only observations are repeated. A timed-out POST may already have moved the camera.
  useEffect(() => {
    if (!job) return;
    const controller = new AbortController();
    let timer: number;
    async function read(cameraId: string, jobId: string) {
      try {
        const next = await fetchAttentionRoutes(cameraId, jobId, controller.signal);
        if (controller.signal.aborted) return;
        setReadError(""); setCatalog(next);
        const observed = next.routes.find(route => route.trials.some(trial => trial.id === pending));
        if (observed) {
          setSelection(observed.id);
          if (runningTrial(observed)?.id !== pending) {
            // The server recorded a terminal result. Ignore any later response to that POST.
            generation.current += 1;
            sending.current = false;
            remember(""); setStopping(false); setDraft(blankDraft); setProblem("");
          } else {
            setProblem(value => value === "connection_lost" ? "" : value);
          }
        } else if (next.running) {
          setSelection(next.routes.find(runningTrial)?.id ?? "");
        }
      } catch (error) {
        if (controller.signal.aborted) return;
        const code = errorCode(error);
        setReadError(code);
        if (code === "route_permission") {
          // Keep the request key for reconciliation if access is restored.
          generation.current += 1;
          sending.current = false;
          setPending(""); setCatalog(null); clearReview(); setStopping(false); setApproving(false);
          return;
        }
      }
      if (moving) timer = window.setTimeout(() => void read(cameraId, jobId), 1000);
    }
    void read(job.camera_id, job.id);
    return () => { controller.abort(); window.clearTimeout(timer); };
  }, [scope, revision, pending, moving]);

  const points = catalog?.points ?? [];
  const point = (value: AttentionRoutePoint) => points.find(item => item.id === value.id && item.revision === value.revision);
  const route = current ?? draft;
  // The service restricts the catalog to enabled telephoto sources on this device.
  const zoomSources = (catalog?.zoom_sources ?? []).filter(source => source.id && source.id !== job?.source_id);
  const zoomSource = zoomSources.find(source => source.id === route.zoom_source_id);
  // An empty string is a local draft still awaiting an explicit choice.
  const compareZoom = route.zoom_source_id != null;
  function completeZoomCycle(trial: AttentionRoute["trials"][number]) {
    return Boolean(zoomSource && trial.status === "passed" && trial.mechanical_passed !== false
      && trial.stages.length === 3 && trial.stages.every(({ stage, image_url, zoom }, index) =>
        stage === ["home", "arrival", "return"][index] && image_url && !missingPhotos.has(image_url)
        && zoom?.source_id === zoomSource.id && zoom.status === "captured" && zoom.image_url && !missingPhotos.has(zoom.image_url)));
  }
  const locked = Boolean(moving || approving || stopping || readError || !catalog || catalog.recovery_required);
  const ready = current?.status === "passed" && current.consecutive_passes >= current.required_passes;
  const completeSeries = !ready || !compareZoom || current.trials.length === current.required_passes
    && current.trials.every(completeZoomCycle);
  const usable = !locked && Boolean(point(route.home) && point(route.sector)) && route.home.id !== route.sector.id
    && (!compareZoom || Boolean(zoomSource)) && completeSeries
    && route.region.length >= 3 && current?.status !== "approved" && current?.status !== "stale";
  const reviewScope = JSON.stringify([scope, current?.id, current?.revision, ready, route.home, route.sector, route.region, route.zoom_source_id]);
  const referenceId = reference?.scope === reviewScope && !ready && current?.trials.some(
    item => item.id === reference.trialId && completeZoomCycle(item)) ? reference.trialId : "";
  const confirmation = JSON.stringify([reviewScope, referenceId]);
  const confirmed = accepted === confirmation;
  const gainConfirmed = gainAccepted === confirmation;
  const canSubmit = usable && confirmed && (!ready || !compareZoom || gainConfirmed);

  function edit(next: AttentionRouteDraft) {
    if (locked || current) return;
    setDraft(next); clearReview(); setProblem("");
  }

  function addVertex({ x, z }: { x: number; z: number }) {
    if (locked || current) return;
    if (!insideSupport(x, z, job?.solution?.support_polygon ?? [])) { setProblem("route_region_invalid"); return; }
    setDraft(previous => previous.region.length >= 64 || previous.region.some(vertex => vertex.x === x && vertex.z === z)
      ? previous : { ...previous, region: [...previous.region, { x, z }] });
    setAccepted(""); setProblem("");
  }

  async function submit() {
    if (!job || !canSubmit || sending.current) return;
    sending.current = true;
    const token = ++generation.current;
    const key = ready ? "" : createUniqueId();
    clearReview(); setProblem("");
    if (ready) setApproving(true);
    else remember(key);
    try {
      const result = ready
        ? await approveAttentionRoute(job.camera_id, job.id, current, gainConfirmed)
        : await testAttentionRoute(job.camera_id, job.id, {
          revision: job.revision, home: route.home, sector: route.sector, region: route.region,
          ...(zoomSource ? { zoom_source_id: zoomSource.id } : {}),
          ...(current && referenceId ? { zoom_reference: { revision: current.revision, trial_id: referenceId } } : {}),
          idempotency_key: key, manual_check_confirmed: true,
        });
      if (token !== generation.current) return;
      setSelection(result.id); setDraft(blankDraft);
      setCatalog(previous => previous && { ...previous, running: result.status === "running",
        routes: [result, ...previous.routes.filter(item => item.id !== result.id)] });
      remember("");
    } catch (error) {
      if (token !== generation.current) return;
      setProblem(errorCode(error));
      if (error instanceof CameraPanoramaRequestError && error.status < 500) remember("");
    } finally {
      if (token === generation.current) { sending.current = false; setApproving(false); refresh(); }
    }
  }

  async function stop() {
    if (!stopKey || !job || stopping) return;
    const token = generation.current;
    setStopping(true);
    try {
      await stopAttentionRouteTrial(job.camera_id, job.id, job.revision, stopKey);
      if (token === generation.current && !sending.current && pending === stopKey) remember("");
    } catch (error) {
      if (token === generation.current) setProblem(errorCode(error));
    } finally {
      if (token === generation.current) { setStopping(false); refresh(); }
    }
  }

  return {
    catalog, current, point, route, moving, locked, ready, usable, stopping, stopKey, approving, confirmed, running,
    canSubmit, compareZoom, zoomSources, zoomSource, completeSeries, completeZoomCycle, gainConfirmed, referenceId,
    problem: readError || problem, refresh, submit, stop, addVertex, edit,
    reportPhoto(url: string, available: boolean) {
      if (!compareZoom || (available && !missingPhotos.has(url))) return;
      if (!available) clearReview();
      setMissingPhotos(previous => {
        const next = new Set(previous);
        if (available) next.delete(url);
        else next.add(url);
        return next;
      });
    },
    select(id: string) { setSelection(id); clearReview(); setProblem(""); },
    confirm(value: boolean) { setAccepted(value ? confirmation : ""); },
    confirmGain(value: boolean) { setGainAccepted(value ? confirmation : ""); },
    reviewReference(trialId: string) {
      setReference(trialId ? { scope: reviewScope, trialId } : null);
      setAccepted("");
    },
  };
}

export type RouteTrialState = ReturnType<typeof useAttentionRouteTrial>;
