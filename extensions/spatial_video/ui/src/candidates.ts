import type { CompositionElement, ElementType, RenderViewContext } from "@toposync/plugin-api";

import { resolveAreaClipForElement } from "./areaClip";
import type { CameraControlPointSet, CameraLiveView, CameraProjectionBoundaryEdge, ProjectionCandidate } from "./types";

const BOUNDARY_EDGES: CameraProjectionBoundaryEdge[] = ["top", "right", "bottom", "left"];
const MAX_BOUNDARY_POINTS = 32;
const MAX_BOUNDARY_POINTS_PER_EDGE = 8;

function readRecord(value: unknown): Record<string, unknown> {
  return value && typeof value === "object" && !Array.isArray(value) ? (value as Record<string, unknown>) : {};
}

function readString(value: unknown): string {
  return typeof value === "string" ? value.trim() : "";
}

function readStringArray(value: unknown): string[] {
  if (!Array.isArray(value)) return [];
  const out: string[] = [];
  for (const item of value) {
    const normalized = readString(item);
    if (normalized && !out.includes(normalized)) out.push(normalized);
  }
  return out;
}

function hasNumberPair(value: unknown, keys: readonly string[]): boolean {
  const rec = readRecord(value);
  return keys.every((key) => typeof rec[key] === "number" && Number.isFinite(rec[key]));
}

function readRefinementPoints(value: unknown): CameraControlPointSet["refinement_points"] {
  const rec = readRecord(value);
  if (readString(rec.model || "local_rbf_v1") !== "local_rbf_v1") return [];
  const rawPoints = Array.isArray(rec.points) ? rec.points : [];
  const out: NonNullable<CameraControlPointSet["refinement_points"]> = [];
  for (const item of rawPoints.slice(0, 24)) {
    const point = readRecord(item);
    const image = readRecord(point.image);
    const world = readRecord(point.world);
    if (!hasNumberPair(image, ["x", "y"]) || !hasNumberPair(world, ["x", "z"])) continue;
    out.push({
      id: readString(point.id) || `refinement-${out.length + 1}`,
      image: { x: Number(image.x), y: Number(image.y) },
      world: { x: Number(world.x), z: Number(world.z) },
    });
  }
  return out;
}

function boundaryImageForEdge(edge: CameraProjectionBoundaryEdge, t: number): { x: number; y: number } {
  const normalizedT = Math.max(0, Math.min(1, t));
  switch (edge) {
    case "top":
      return { x: normalizedT, y: 0 };
    case "right":
      return { x: 1, y: normalizedT };
    case "bottom":
      return { x: 1 - normalizedT, y: 1 };
    case "left":
      return { x: 0, y: 1 - normalizedT };
  }
}

function readBoundaryRefinementPoints(value: unknown): CameraControlPointSet["boundary_refinement_points"] {
  const rec = readRecord(value);
  if (readString(rec.model || "edge_handles_v1") !== "edge_handles_v1") return [];
  const rawPoints = Array.isArray(rec.points) ? rec.points : [];
  const out: NonNullable<CameraControlPointSet["boundary_refinement_points"]> = [];
  const perEdge = new Map<CameraProjectionBoundaryEdge, number>();
  for (const item of rawPoints) {
    if (out.length >= MAX_BOUNDARY_POINTS) break;
    const point = readRecord(item);
    const edge = readString(point.edge) as CameraProjectionBoundaryEdge;
    if (!BOUNDARY_EDGES.includes(edge)) continue;
    const t = Number(point.t);
    const world = readRecord(point.world);
    if (!Number.isFinite(t) || t < 0 || t > 1 || !hasNumberPair(world, ["x", "z"])) continue;
    const edgeCount = perEdge.get(edge) ?? 0;
    if (edgeCount >= MAX_BOUNDARY_POINTS_PER_EDGE) continue;
    perEdge.set(edge, edgeCount + 1);
    out.push({
      id: readString(point.id) || `boundary-${out.length + 1}`,
      edge,
      t,
      image: boundaryImageForEdge(edge, t),
      world: { x: Number(world.x), z: Number(world.z) },
    });
  }
  return out;
}

export function completeControlPointCount(set: CameraControlPointSet): number {
  return (set.control_points ?? []).filter((point) => hasNumberPair(point.image, ["x", "y"]) && hasNumberPair(point.world, ["x", "z"])).length;
}

export function mappedControlPointSets(element: CompositionElement): CameraControlPointSet[] {
  const props = readRecord(element.props);
  // A selected panorama owns projection; an invalid reference must not revive old geometry.
  if (Object.prototype.hasOwnProperty.call(props, "panorama_mapping")) return [];
  const calibratedViews = Array.isArray(props.calibrated_views) ? props.calibrated_views : [];
  const mappedViews = calibratedViews
    .map((item, index): CameraControlPointSet | null => {
      const rec = readRecord(item);
      const id = readString(rec.id) || `${element.id}:calibrated-view:${index}`;
      const label = readString(rec.label) || `Vista ${index + 1}`;
      const projection = readRecord(rec.projection_model);
      const imageRegion = readRecord(projection.image_region);
      const worldQuad = readRecord(projection.world_quad);
      const topLeftImage = readRecord(imageRegion.top_left);
      const bottomRightImage = readRecord(imageRegion.bottom_right);
      const corners = {
        top_left: readRecord(worldQuad.top_left),
        top_right: readRecord(worldQuad.top_right),
        bottom_right: readRecord(worldQuad.bottom_right),
        bottom_left: readRecord(worldQuad.bottom_left),
      };
      if (
        !hasNumberPair(topLeftImage, ["x", "y"]) ||
        !hasNumberPair(bottomRightImage, ["x", "y"]) ||
        !hasNumberPair(corners.top_left, ["x", "z"]) ||
        !hasNumberPair(corners.top_right, ["x", "z"]) ||
        !hasNumberPair(corners.bottom_right, ["x", "z"]) ||
        !hasNumberPair(corners.bottom_left, ["x", "z"])
      ) {
        return null;
      }
      const streamScope = readRecord(rec.stream_scope);
      return {
        id,
        label,
        pose_reference: readRecord(rec.pose_reference),
        stream_scope: {
          compatible_roles: readStringArray(streamScope.compatible_roles),
          compatible_source_ids: readStringArray(streamScope.compatible_source_ids),
        },
        control_points: [
          { id: "top_left", image: topLeftImage as { x: number; y: number }, world: corners.top_left as { x: number; z: number } },
          {
            id: "top_right",
            image: { x: Number(bottomRightImage.x), y: Number(topLeftImage.y) },
            world: corners.top_right as { x: number; z: number },
          },
          { id: "bottom_right", image: bottomRightImage as { x: number; y: number }, world: corners.bottom_right as { x: number; z: number } },
          {
            id: "bottom_left",
            image: { x: Number(topLeftImage.x), y: Number(bottomRightImage.y) },
            world: corners.bottom_left as { x: number; z: number },
          },
        ],
        refinement_points: readRefinementPoints(projection.refinement),
        boundary_refinement_points: readBoundaryRefinementPoints(projection.boundary_refinement),
      };
    })
    .filter((item): item is CameraControlPointSet => Boolean(item));
  if (mappedViews.length > 0) return mappedViews;

  const raw = Array.isArray(props.control_point_sets) ? props.control_point_sets : [];
  return raw
    .map((item, index): CameraControlPointSet | null => {
      const rec = readRecord(item);
      const id = readString(rec.id) || `${element.id}:control-set:${index}`;
      const label = readString(rec.label) || `Vista ${index + 1}`;
      const controlPoints = Array.isArray(rec.control_points) ? rec.control_points : [];
      const set: CameraControlPointSet = {
        id,
        label,
        pose_reference: readRecord(rec.pose_reference),
        stream_scope: {
          compatible_roles: readStringArray(readRecord(rec.stream_scope).compatible_roles),
          compatible_source_ids: readStringArray(readRecord(rec.stream_scope).compatible_source_ids),
        },
        control_points: controlPoints as CameraControlPointSet["control_points"],
      };
      return completeControlPointCount(set) >= 4 ? set : null;
    })
    .filter((item): item is CameraControlPointSet => Boolean(item));
}

const ROLE_ORDER = ["sub", "thumbnail", "main", "custom"];

export function matchesNotificationSource(
  cameras: RenderViewContext["notificationCameraSources"], cameraId: string, sourceId: string,
): boolean {
  if (!cameras) return true;
  const sources = cameras.get(cameraId);
  return !!sources && (!sources.size || sources.has(sourceId));
}

export function projectionOptions(
  elements: CompositionElement[],
  elementTypesById: Record<string, ElementType>,
  liveViews: CameraLiveView[],
  notificationCameraSources?: RenderViewContext["notificationCameraSources"],
) {
  const groups: { element: CompositionElement; options: ProjectionCandidate[] }[] = [];
  for (const element of elements) {
    const props = readRecord(element.props);
    const cameraId = readString(props.camera_id);
    if (!cameraId || Object.prototype.hasOwnProperty.call(props, "panorama_mapping")) continue;
    if (notificationCameraSources && !notificationCameraSources.has(cameraId)) continue;
    const sets = mappedControlPointSets(element).sort((a, b) => a.id.localeCompare(b.id));
    if (!sets.length && !Array.isArray(props.calibrated_views) && !Array.isArray(props.control_point_sets)) continue;
    const options: ProjectionCandidate[] = [];
    for (const view of liveViews) {
      if (!view.id || view.enabled === false || readString(view.camera_id) !== cameraId) continue;
      if (notificationCameraSources && view.owner_kind === "pipeline_output") continue;
      for (const variant of view.variants ?? []) {
        if (!variant.id || variant.enabled === false) continue;
        const source = readString(variant.camera_source_id);
        if (!matchesNotificationSource(notificationCameraSources, cameraId, source)) continue;
        const role = readString(variant.role);
        const compatible = sets.filter(({ stream_scope: scope }) => {
          const roles = scope?.compatible_roles?.length ? scope.compatible_roles : ["main", "sub"];
          const sources = scope?.compatible_source_ids ?? [];
          return roles.includes(role) && (!sources.length || sources.includes(source));
        });
        if (!compatible.length) continue;
        const { clip, warning } = resolveAreaClipForElement(element, elements, elementTypesById, compatible);
        options.push({
          id: JSON.stringify([element.id, view.id, variant.id, cameraId, source, variant.transmission_id, role]),
          cameraId, cameraSourceId: source || null, variantId: variant.id, liveViewId: view.id,
          transmissionId: variant.transmission_id, role,
          hasPtz: variant.has_ptz ?? view.has_ptz ?? null,
          label: view.name || element.name || cameraId, element,
          controlPointSets: compatible, initialControlPointSet: compatible[0],
          areaClip: clip, areaClipWarning: warning,
        });
      }
    }
    const rank = (role: string) => ROLE_ORDER.includes(role) ? ROLE_ORDER.indexOf(role) : ROLE_ORDER.length;
    options.sort((a, b) => rank(a.role) - rank(b.role) || a.id.localeCompare(b.id));
    groups.push({ element, options });
  }
  return groups;
}

export function selectProjectionCandidates(
  groups: ReturnType<typeof projectionOptions>,
  matches: (candidate: ProjectionCandidate) => boolean,
): ProjectionCandidate[] {
  return groups.flatMap(({ options }) => options.length ? [options.find(matches) ?? options[0]] : []);
}

export function resolveProjectionCandidates(
  elements: CompositionElement[],
  elementTypesById: Record<string, ElementType>,
  liveViews: CameraLiveView[],
  matches: (candidate: ProjectionCandidate) => boolean = () => false,
): ProjectionCandidate[] {
  return selectProjectionCandidates(projectionOptions(elements, elementTypesById, liveViews), matches);
}
