import { useEffect, useMemo, useState, type RefObject } from "react";
import type { RenderViewContext } from "@toposync/plugin-api";

import { fetchCameraPtzPresets, fetchCameraPtzStatus, fetchLiveViews } from "./api";
import { projectionOptions, selectProjectionCandidates } from "./candidates";
import { resolveActiveProjectionPose } from "./ptzProjection";
import type { ActiveProjectionPose, CameraLiveView, ProjectionCandidate, PtzPreset, PtzStatus } from "./types";

type Catalog = { compositionId: string; items: CameraLiveView[]; error?: string };
type Reading = { status: PtzStatus | null; presets: PtzPreset[] };
const EMPTY: CameraLiveView[] = [];

function poseKey(candidate: ProjectionCandidate): string {
  return JSON.stringify([candidate.cameraId, candidate.cameraSourceId]);
}

export function useProjectionSources(
  { compositionId, elements, elementTypesById, notificationCameraSources }: Pick<RenderViewContext,
    "compositionId" | "elements" | "elementTypesById" | "notificationCameraSources">,
  entries: RefObject<ReadonlyMap<string, { setId: string }>>,
) {
  const [catalog, setCatalog] = useState<Catalog>();
  const current = catalog?.compositionId === compositionId ? catalog : undefined;
  const items = current?.items ?? EMPTY;
  useEffect(() => {
    const controller = new AbortController();
    const { signal } = controller;
    setCatalog(undefined);
    void fetchLiveViews(signal).then((views) => {
      if (!signal.aborted) setCatalog({ compositionId, items: views });
    }).catch((error) => {
      if (!signal.aborted) setCatalog({ compositionId, items: EMPTY, error: error instanceof Error ? error.message : String(error) });
    });
    return () => controller.abort();
  }, [compositionId]);

  const groups = useMemo(() => projectionOptions(elements, elementTypesById, items, notificationCameraSources),
    [elements, elementTypesById, items, notificationCameraSources]);
  const sources = useMemo(() => {
    const unique = new Map<string, ProjectionCandidate>();
    for (const { options } of groups) {
      for (const candidate of options) {
        if (candidate.hasPtz !== false) unique.set(poseKey(candidate), candidate);
      }
    }
    return unique;
  }, [groups]);
  const [poll, setPoll] = useState<{ sources: typeof sources; readings: Map<string, Reading> }>();
  useEffect(() => {
    if (!sources.size) return;
    const controller = new AbortController();
    const { signal } = controller;
    let timer: number | undefined;
    const presets = new Map<string, PtzPreset[]>();
    const refresh = async () => {
      const readings = new Map<string, Reading>();
      await Promise.all([...sources].map(async ([key, { cameraId, cameraSourceId }]) => {
        const [status, positions] = await Promise.all([
          fetchCameraPtzStatus(cameraId, cameraSourceId, signal).catch(() => null),
          presets.get(key) ?? fetchCameraPtzPresets(cameraId, cameraSourceId, signal).catch(() => null),
        ]);
        if (signal.aborted) return;
        if (positions) presets.set(key, positions);
        readings.set(key, { status, presets: positions ?? [] });
      }));
      if (signal.aborted) return;
      setPoll({ sources, readings });
      const moving = [...readings.values()].some(({ status }) => status?.move_status?.toLowerCase() === "moving");
      timer = window.setTimeout(refresh, moving ? 300 : 1500);
    };
    void refresh();
    return () => { controller.abort(); window.clearTimeout(timer); };
  }, [sources]);

  return useMemo(() => {
    const activePoses = new Map<string, ActiveProjectionPose>();
    const candidates = selectProjectionCandidates(groups, (candidate) => {
      const reading = poll?.sources === sources && candidate.hasPtz !== false ? poll.readings.get(poseKey(candidate)) : undefined;
      const pose = resolveActiveProjectionPose({
        sets: candidate.controlPointSets, fallback: candidate.initialControlPointSet,
        previousSetId: entries.current?.get(candidate.id)?.setId,
        ptzStatus: reading?.status ?? null, presets: reading?.presets,
      });
      activePoses.set(candidate.id, pose);
      return pose.status === "matched";
    });
    const unavailable = groups.filter(({ options }) => !options.length).map(({ element }) => element);
    return { candidates, activePoses, unavailable, liveViewsLoading: !current, liveViewsError: current?.error ?? null };
  }, [groups, sources, current, poll, entries]);
}
