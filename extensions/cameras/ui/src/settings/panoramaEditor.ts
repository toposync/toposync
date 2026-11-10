import type { CameraSourcePanoramaCrop, CameraNavigationPoint } from "../types";
import type { PanoramaCoverageMask } from "../elements/panoramaProjection";
import { samePanoramaCrop, wrapPanoramaCoordinate } from "./panoramaCrop";

export type PanoramaEditorPoint = CameraNavigationPoint;

export type PanoramaEditorDraft = { crop: CameraSourcePanoramaCrop; points: PanoramaEditorPoint[] };
export type PanoramaEditorHistory = { past: PanoramaEditorDraft[]; present: PanoramaEditorDraft; future: PanoramaEditorDraft[] };

export function samePanoramaDraft(left: PanoramaEditorDraft, right: PanoramaEditorDraft): boolean {
  return samePanoramaCrop(left.crop, right.crop) && left.points.length === right.points.length
    && left.points.every((point, index) => {
      const other = right.points[index];
      return point.id === other.id && point.name === other.name && point.u === other.u && point.v === other.v && point.persistence === other.persistence;
    });
}

export function changePanoramaDraft(history: PanoramaEditorHistory, next: PanoramaEditorDraft, remember = true): PanoramaEditorHistory {
  if (samePanoramaDraft(history.present, next)) return history;
  return { past: remember ? [...history.past.slice(-29), history.present] : history.past, present: next, future: remember ? [] : history.future };
}

export function rememberPanoramaGesture(history: PanoramaEditorHistory, original: PanoramaEditorDraft): PanoramaEditorHistory {
  return samePanoramaDraft(history.present, original) ? history
    : { past: [...history.past.slice(-29), original], present: history.present, future: [] };
}

export function travelPanoramaHistory(history: PanoramaEditorHistory, direction: "undo" | "redo"): PanoramaEditorHistory {
  const source = direction === "undo" ? history.past : history.future;
  const next = source.at(-1);
  if (!next) return history;
  return direction === "undo"
    ? { past: source.slice(0, -1), present: next, future: [...history.future, history.present] }
    : { past: [...history.past, history.present], present: next, future: source.slice(0, -1) };
}

export function refreshPanoramaEditorPoints(history: PanoramaEditorHistory, saved: PanoramaEditorDraft, incoming: PanoramaEditorPoint[]): { history: PanoramaEditorHistory; saved: PanoramaEditorDraft } {
  const merge = (snapshot: PanoramaEditorDraft): PanoramaEditorDraft => ({
    ...snapshot,
    points: [
      ...snapshot.points.filter((local) => incoming.some((point) => point.id === local.id) || !saved.points.some((point) => point.id === local.id)).map((local) => {
        const current = incoming.find((point) => point.id === local.id);
        if (!current) return local;
        const previous = saved.points.find((point) => point.id === local.id);
        const localPositionChanged = !previous || local.u !== previous.u || local.v !== previous.v;
        const conflictingPosition = localPositionChanged && (local.u !== current.u || local.v !== current.v) && current.status !== "draft";
        return {
          ...current,
          ...(conflictingPosition ? { status: "needs_revalidation" as const, estimated: false, reason: "point_revision_conflict" } : {}),
          name: previous && local.name === previous.name ? current.name : local.name,
          u: previous && local.u === previous.u ? current.u : local.u,
          v: previous && local.v === previous.v ? current.v : local.v,
          persistence: previous && local.persistence === previous.persistence ? current.persistence : local.persistence,
        };
      }),
      ...incoming.filter((point) => !snapshot.points.some((local) => local.id === point.id)
        && (point.status !== "draft" || !saved.points.some((previous) => previous.id === point.id))),
    ],
  });
  return {
    history: { past: history.past.map(merge), present: merge(history.present), future: history.future.map(merge) },
    saved: { ...saved, points: incoming },
  };
}

export function canonicalPanoramaPoint(x: number, y: number, seam: number, periodic: boolean): { u: number; v: number } {
  return { u: periodic ? wrapPanoramaCoordinate(x + seam) : Math.max(0, Math.min(1 - Number.EPSILON, x)), v: Math.max(0, Math.min(1, y)) };
}

export function pointInsidePanoramaCrop(point: Pick<PanoramaEditorPoint, "u" | "v">, crop: CameraSourcePanoramaCrop, periodic = true): boolean {
  if (point.u === null || point.v === null || !Number.isFinite(point.u) || !Number.isFinite(point.v)
    || point.u < 0 || point.u >= 1 || point.v < 0 || point.v > 1) return false;
  const horizontal = periodic ? wrapPanoramaCoordinate(point.u - crop.u_start) : point.u - crop.u_start;
  return horizontal >= -1e-9 && horizontal <= crop.u_width + 1e-9
    && point.v >= crop.v_start - 1e-9 && point.v <= crop.v_start + crop.v_height + 1e-9;
}

export function pointHasPanoramaCoverage(point: Pick<PanoramaEditorPoint, "u" | "v">, coverage: PanoramaCoverageMask | null | undefined): boolean {
  if (point.u === null || point.v === null || !Number.isFinite(point.u) || !Number.isFinite(point.v)
    || point.u < 0 || point.u >= 1 || point.v < 0 || point.v > 1 || !coverage
    || !Number.isSafeInteger(coverage.width) || !Number.isSafeInteger(coverage.height)
    || coverage.width < 1 || coverage.height < 1 || coverage.width * coverage.height > 64_000_000
    || !(coverage.data instanceof Uint8Array || coverage.data instanceof Uint8ClampedArray)
    || coverage.data.length !== coverage.width * coverage.height) return false;
  return coverage.data[Math.min(coverage.height - 1, Math.floor(point.v * coverage.height)) * coverage.width + Math.floor(point.u * coverage.width)] > 0;
}

export function nearbyPanoramaPoint(points: PanoramaEditorPoint[], point: { u: number; v: number }, width: number, height: number, periodic: boolean, radius = 14): PanoramaEditorPoint | undefined {
  return points.find((candidate) => {
    if (candidate.u === null || candidate.v === null) return false;
    const horizontal = Math.abs(candidate.u - point.u);
    return Math.hypot((periodic ? Math.min(horizontal, 1 - horizontal) : horizontal) * width, (candidate.v - point.v) * height) <= radius;
  });
}
