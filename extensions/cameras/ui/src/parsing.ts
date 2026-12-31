import type {
  CameraConfig,
  CameraCalibratedView,
  CameraConnectionType,
  CameraControlPoint,
  CameraControlPointSet,
  CameraImageRegion,
  CameraIngestConfig,
  CameraIngestMode,
  CameraOnvifConfig,
  CameraPoseReference,
  CameraProjectionBoundaryEdge,
  CameraProjectionBoundaryPoint,
  CameraProjectionModel,
  CameraProjectionRefinementPoint,
  CameraProjectionWorldQuad,
  CameraVisualPoseSignature,
  CameraMappingQuality,
  CameraSourceConfig,
  CameraSourceOriginConfig,
  CameraSourceRole,
  CameraStreamProfile,
} from "./types";

const BOUNDARY_EDGES: CameraProjectionBoundaryEdge[] = ["top", "right", "bottom", "left"];
const MAX_PROJECTION_BOUNDARY_POINTS = 32;
const MAX_PROJECTION_BOUNDARY_POINTS_PER_EDGE = 8;

export function readString(value: unknown, fallback = ""): string {
  return typeof value === "string" ? value : fallback;
}

export function readRecord(value: unknown): Record<string, unknown> {
  return value && typeof value === "object" && !Array.isArray(value) ? (value as Record<string, unknown>) : {};
}

export function createUniqueId(): string {
  const cryptoAny = crypto as unknown as { randomUUID?: () => string };
  return cryptoAny.randomUUID?.() ?? `${Date.now()}-${Math.random().toString(16).slice(2)}`;
}

export function labelForIndex(index: number): string {
  const alphabet = "ABCDEFGHIJKLMNOPQRSTUVWXYZ";
  if (index >= 0 && index < alphabet.length) return alphabet[index];
  return String(index + 1);
}

export function readFiniteNumber(value: unknown, fallback: number): number {
  return typeof value === "number" && Number.isFinite(value) ? value : fallback;
}

export function readNormalizedPoint(value: unknown): { x: number; y: number } | null {
  const record = readRecord(value);
  const x = readFiniteNumber(record.x, NaN);
  const y = readFiniteNumber(record.y, NaN);
  if (!Number.isFinite(x) || !Number.isFinite(y)) return null;
  return { x: Math.max(0, Math.min(1, x)), y: Math.max(0, Math.min(1, y)) };
}

export function readWorldPoint(value: unknown): { x: number; z: number } | null {
  const record = readRecord(value);
  const x = readFiniteNumber(record.x, NaN);
  const z = readFiniteNumber(record.z, NaN);
  if (!Number.isFinite(x) || !Number.isFinite(z)) return null;
  return { x, z };
}

function readStringArray(value: unknown): string[] {
  if (!Array.isArray(value)) return [];
  const out: string[] = [];
  for (const item of value) {
    const normalized = readString(item).trim();
    if (normalized && !out.includes(normalized)) out.push(normalized);
  }
  return out;
}

export function readOptionalFiniteNumber(value: unknown): number | null {
  const parsed = readFiniteNumber(value, NaN);
  return Number.isFinite(parsed) ? parsed : null;
}

export function readCameraControlPoints(value: unknown): CameraControlPoint[] {
  if (!Array.isArray(value)) return [];
  const output: CameraControlPoint[] = [];
  for (let index = 0; index < value.length; index += 1) {
    const record = readRecord(value[index]);
    const id = readString(record.id).trim();
    if (!id) continue;
    const label = readString(record.label).trim() || labelForIndex(index);
    output.push({
      id,
      label,
      image: readNormalizedPoint(record.image),
      world: readWorldPoint(record.world),
    });
  }
  return output;
}

export function createDefaultControlPoints(count = 4): CameraControlPoint[] {
  const clampedCount = Math.max(1, Math.min(12, Math.floor(count)));
  return Array.from({ length: clampedCount }, (_, index) => ({
    id: createUniqueId(),
    label: labelForIndex(index),
    image: null,
    world: null,
  }));
}

export function readCameraPoseReference(value: unknown): CameraPoseReference | null {
  const record = readRecord(value);
  const pan = readOptionalFiniteNumber(record.pan);
  const tilt = readOptionalFiniteNumber(record.tilt);
  const zoom = readOptionalFiniteNumber(record.zoom);
  const presetToken = readString(record.preset_token).trim();
  const presetName = readString(record.preset_name).trim();
  if (pan === null && tilt === null && zoom === null && !presetToken && !presetName) return null;
  return {
    pan,
    tilt,
    zoom,
    preset_token: presetToken || null,
    preset_name: presetName || null,
  };
}

export function readControlPointSets(value: unknown): CameraControlPointSet[] {
  if (!Array.isArray(value)) return [];
  const output: CameraControlPointSet[] = [];
  for (let index = 0; index < value.length; index += 1) {
    const record = readRecord(value[index]);
    const id = readString(record.id).trim();
    if (!id) continue;
    output.push({
      id,
      label: readString(record.label).trim() || `View ${index + 1}`,
      pose_reference: readCameraPoseReference(record.pose_reference),
      control_points: readCameraControlPoints(record.control_points),
    });
  }
  return output;
}

export function defaultImageRegion(): CameraImageRegion {
  return {
    top_left: { x: 0, y: 0 },
    bottom_right: { x: 1, y: 1 },
  };
}

export function createDefaultWorldQuad(center: { x: number; z: number }, options?: { estimated?: boolean }): CameraProjectionWorldQuad {
  const width = options?.estimated ? 2.4 : 3.2;
  const depth = options?.estimated ? 1.6 : 2.2;
  return {
    top_left: { x: center.x - width / 2, z: center.z - depth },
    top_right: { x: center.x + width / 2, z: center.z - depth },
    bottom_right: { x: center.x + width / 2, z: center.z },
    bottom_left: { x: center.x - width / 2, z: center.z },
  };
}

function readImageRegion(value: unknown): CameraImageRegion {
  const record = readRecord(value);
  const topLeft = readNormalizedPoint(record.top_left) ?? { x: 0, y: 0 };
  const bottomRight = readNormalizedPoint(record.bottom_right) ?? { x: 1, y: 1 };
  return {
    top_left: {
      x: Math.min(topLeft.x, bottomRight.x),
      y: Math.min(topLeft.y, bottomRight.y),
    },
    bottom_right: {
      x: Math.max(topLeft.x, bottomRight.x),
      y: Math.max(topLeft.y, bottomRight.y),
    },
  };
}

function readWorldQuad(value: unknown): CameraProjectionWorldQuad | null {
  const record = readRecord(value);
  const topLeft = readWorldPoint(record.top_left);
  const topRight = readWorldPoint(record.top_right);
  const bottomRight = readWorldPoint(record.bottom_right);
  const bottomLeft = readWorldPoint(record.bottom_left);
  if (!topLeft || !topRight || !bottomRight || !bottomLeft) return null;
  return {
    top_left: topLeft,
    top_right: topRight,
    bottom_right: bottomRight,
    bottom_left: bottomLeft,
  };
}

function readProjectionRefinement(value: unknown): CameraProjectionModel["refinement"] {
  const record = readRecord(value);
  if (readString(record.model, "local_rbf_v1").trim() !== "local_rbf_v1") return null;
  const rawPoints = Array.isArray(record.points) ? record.points : [];
  const points: CameraProjectionRefinementPoint[] = [];
  for (let index = 0; index < rawPoints.length && points.length < 24; index += 1) {
    const item = readRecord(rawPoints[index]);
    const image = readNormalizedPoint(item.image);
    const world = readWorldPoint(item.world);
    if (!image || !world) continue;
    points.push({
      id: readString(item.id).trim() || createUniqueId(),
      image,
      world,
    });
  }
  return points.length > 0 ? { model: "local_rbf_v1", points } : null;
}

export function imagePointForBoundaryEdge(edge: CameraProjectionBoundaryEdge, t: number): { x: number; y: number } {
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

function readBoundaryEdge(value: unknown): CameraProjectionBoundaryEdge | null {
  const normalized = readString(value).trim();
  return BOUNDARY_EDGES.includes(normalized as CameraProjectionBoundaryEdge) ? (normalized as CameraProjectionBoundaryEdge) : null;
}

function readProjectionBoundaryRefinement(value: unknown): CameraProjectionModel["boundary_refinement"] {
  const record = readRecord(value);
  if (readString(record.model, "edge_handles_v1").trim() !== "edge_handles_v1") return null;
  const rawPoints = Array.isArray(record.points) ? record.points : [];
  const points: CameraProjectionBoundaryPoint[] = [];
  const perEdge = new Map<CameraProjectionBoundaryEdge, number>();
  for (let index = 0; index < rawPoints.length && points.length < MAX_PROJECTION_BOUNDARY_POINTS; index += 1) {
    const item = readRecord(rawPoints[index]);
    const edge = readBoundaryEdge(item.edge);
    const t = readFiniteNumber(item.t, NaN);
    const world = readWorldPoint(item.world);
    if (!edge || !Number.isFinite(t) || t < 0 || t > 1 || !world) continue;
    const currentEdgeCount = perEdge.get(edge) ?? 0;
    if (currentEdgeCount >= MAX_PROJECTION_BOUNDARY_POINTS_PER_EDGE) continue;
    perEdge.set(edge, currentEdgeCount + 1);
    points.push({
      id: readString(item.id).trim() || createUniqueId(),
      edge,
      t,
      image: imagePointForBoundaryEdge(edge, t),
      world,
    });
  }
  return points.length > 0 ? { model: "edge_handles_v1", points } : null;
}

function readVisualPoseSignature(value: unknown): CameraVisualPoseSignature | null {
  const record = readRecord(value);
  const algorithm = readString(record.algorithm).trim();
  const keypointCount = readFiniteNumber(record.keypoint_count, NaN);
  const keypointsBase64 = readString(record.keypoints_base64).trim();
  const descriptorsBase64 = readString(record.descriptors_base64).trim();
  const originalWidth = readFiniteNumber(record.original_width, NaN);
  const originalHeight = readFiniteNumber(record.original_height, NaN);
  const digestSha256 = readString(record.digest_sha256).trim().toLowerCase();
  if (
    algorithm !== "orb_hamming_v1" ||
    !Number.isInteger(keypointCount) ||
    keypointCount < 1 ||
    keypointCount > 320 ||
    !keypointsBase64 ||
    !descriptorsBase64 ||
    !Number.isInteger(originalWidth) ||
    originalWidth < 2 ||
    !Number.isInteger(originalHeight) ||
    originalHeight < 2 ||
    !/^[0-9a-f]{64}$/.test(digestSha256)
  ) {
    return null;
  }
  return {
    algorithm,
    keypoint_count: keypointCount,
    keypoints_base64: keypointsBase64,
    descriptors_base64: descriptorsBase64,
    original_width: originalWidth,
    original_height: originalHeight,
    digest_sha256: digestSha256,
  };
}

export function readProjectionModel(value: unknown, fallbackCenter?: { x: number; z: number }): CameraProjectionModel {
  const record = readRecord(value);
  if (readString(record.type).trim() && readString(record.type).trim() !== "image_quad_on_world") {
    throw new Error("Unsupported camera projection model");
  }
  return {
    type: "image_quad_on_world",
    image_region: readImageRegion(record.image_region),
    world_quad: readWorldQuad(record.world_quad) ?? createDefaultWorldQuad(fallbackCenter ?? { x: 0, z: 0 }, { estimated: true }),
    refinement: readProjectionRefinement(record.refinement),
    boundary_refinement: readProjectionBoundaryRefinement(record.boundary_refinement),
    visual_pose_signature: readVisualPoseSignature(record.visual_pose_signature),
  };
}

export function createDefaultCalibratedView(
  index = 0,
  center: { x: number; z: number },
  options?: {
    label?: string;
    poseReference?: CameraPoseReference | null;
    projectionModel?: CameraProjectionModel;
    estimated?: boolean;
  },
): CameraCalibratedView {
  const estimated = options?.estimated === true;
  return {
    id: createUniqueId(),
    label: options?.label?.trim() || (index === 0 ? "Vista padrão" : `Vista ${index + 1}`),
    pose_reference: options?.poseReference ?? null,
    stream_scope: { compatible_roles: ["main", "sub"], compatible_source_ids: [] },
    projection_model:
      options?.projectionModel ?? {
        type: "image_quad_on_world",
        image_region: defaultImageRegion(),
        world_quad: createDefaultWorldQuad(center, { estimated }),
        refinement: null,
        boundary_refinement: null,
      },
    projection_quality: {
      status: estimated ? "estimated" : "incomplete",
      estimated,
      note: null,
    },
  };
}

export function readCalibratedViews(value: unknown, fallbackCenter?: { x: number; z: number }): CameraCalibratedView[] {
  if (!Array.isArray(value)) return [];
  const output: CameraCalibratedView[] = [];
  for (let index = 0; index < value.length; index += 1) {
    const record = readRecord(value[index]);
    const id = readString(record.id).trim();
    if (!id) continue;
    const rawProjection = readRecord(record.projection_model);
    if (readString(rawProjection.type).trim() && readString(rawProjection.type).trim() !== "image_quad_on_world") {
      continue;
    }
    const streamScope = readRecord(record.stream_scope);
    const projectionQuality = readRecord(record.projection_quality);
    const status = readString(projectionQuality.status).trim();
    output.push({
      id,
      label: readString(record.label).trim() || `Vista ${index + 1}`,
      pose_reference: readCameraPoseReference(record.pose_reference),
      stream_scope: {
        compatible_roles: readStringArray(streamScope.compatible_roles),
        compatible_source_ids: readStringArray(streamScope.compatible_source_ids),
      },
      projection_model: readProjectionModel(record.projection_model, fallbackCenter),
      projection_quality: {
        status: status === "ready" || status === "estimated" || status === "incomplete" ? status : undefined,
        estimated: projectionQuality.estimated === true,
        note: readString(projectionQuality.note).trim() || null,
      },
    });
  }
  return output;
}

export function controlPointSetFromCalibratedView(view: CameraCalibratedView): CameraControlPointSet {
  const region = view.projection_model.image_region;
  const quad = view.projection_model.world_quad;
  return {
    id: view.id,
    label: view.label,
    pose_reference: view.pose_reference ?? null,
    control_points: [
      { id: "top_left", label: "A", image: region.top_left, world: quad.top_left },
      { id: "top_right", label: "B", image: { x: region.bottom_right.x, y: region.top_left.y }, world: quad.top_right },
      { id: "bottom_right", label: "C", image: region.bottom_right, world: quad.bottom_right },
      { id: "bottom_left", label: "D", image: { x: region.top_left.x, y: region.bottom_right.y }, world: quad.bottom_left },
    ],
    refinement_points: view.projection_model.refinement?.points.map((point) => ({ ...point, image: { ...point.image }, world: { ...point.world } })) ?? [],
    boundary_refinement_points:
      view.projection_model.boundary_refinement?.points.map((point) => ({
        ...point,
        image: { ...point.image },
        world: { ...point.world },
      })) ?? [],
  };
}

export function controlPointSetsFromCalibratedViews(views: CameraCalibratedView[]): CameraControlPointSet[] {
  return views.map(controlPointSetFromCalibratedView);
}

export function summarizeCalibratedViewQuality(view: CameraCalibratedView): CameraMappingQuality {
  const set = controlPointSetFromCalibratedView(view);
  const quality = summarizeControlPointSetQuality(set);
  if (view.projection_quality?.status === "incomplete") {
    return {
      ...quality,
      status: "incomplete",
    };
  }
  return {
    ...quality,
    status: view.projection_quality?.status === "ready" ? "good" : view.projection_quality?.status === "estimated" ? "review" : quality.status,
  };
}

export function calibratedViewsFromControlPointSets(controlPointSets: CameraControlPointSet[]): CameraCalibratedView[] {
  return controlPointSets
    .map((set, index): CameraCalibratedView | null => {
      const complete = set.control_points.filter((point) => point.image && point.world);
      if (complete.length < 4) return null;
      const firstFour = complete.slice(0, 4);
      const imageXs = firstFour.map((point) => point.image!.x);
      const imageYs = firstFour.map((point) => point.image!.y);
      return {
        id: set.id || createUniqueId(),
        label: set.label || `Vista ${index + 1}`,
        pose_reference: set.pose_reference ?? null,
        stream_scope: { compatible_roles: ["main", "sub"], compatible_source_ids: [] },
        projection_model: {
          type: "image_quad_on_world",
          image_region: defaultImageRegion(),
          world_quad: {
            top_left: firstFour[0].world!,
            top_right: firstFour[1].world!,
            bottom_right: firstFour[2].world!,
            bottom_left: firstFour[3].world!,
          },
          refinement: set.refinement_points?.length ? { model: "local_rbf_v1", points: set.refinement_points } : null,
          boundary_refinement: set.boundary_refinement_points?.length
            ? { model: "edge_handles_v1", points: set.boundary_refinement_points }
            : null,
        },
        projection_quality: { status: "ready", estimated: false, note: null },
      };
    })
    .filter((item): item is CameraCalibratedView => Boolean(item));
}

export function createDefaultControlPointSet(
  index = 0,
  options?: { label?: string; controlPoints?: CameraControlPoint[]; poseReference?: CameraPoseReference | null },
): CameraControlPointSet {
  return {
    id: createUniqueId(),
    label: options?.label?.trim() || (index === 0 ? "Main view" : `View ${index + 1}`),
    pose_reference: options?.poseReference ?? null,
    control_points: options?.controlPoints?.map((point) => ({ ...point })) ?? createDefaultControlPoints(4),
  };
}

export function duplicateControlPointSetForNewView(source: CameraControlPointSet, index: number): CameraControlPointSet {
  return {
    id: createUniqueId(),
    label: `View ${index + 1}`,
    pose_reference: null,
    control_points: source.control_points.map((point) => ({
      id: createUniqueId(),
      label: point.label,
      image: null,
      world: point.world ? { ...point.world } : null,
    })),
  };
}

export function summarizeControlPointSetQuality(controlPointSet: CameraControlPointSet): CameraMappingQuality {
  const completePoints = controlPointSet.control_points.filter((point) => point.image && point.world).length;
  const imagePoints = controlPointSet.control_points
    .filter((point): point is CameraControlPoint & { image: { x: number; y: number } } => Boolean(point.image && point.world))
    .map((point) => ({ x: point.image!.x, y: point.image!.y }));
  const hullAreaRatio = convexHullAreaRatio(imagePoints);
  let status: CameraMappingQuality["status"] = "incomplete";
  if (completePoints >= 4) status = hullAreaRatio >= 0.02 ? "good" : "review";
  return {
    status,
    complete_points: completePoints,
    convex_hull_area_ratio_uv: hullAreaRatio,
    is_pose_bound: Boolean(controlPointSet.pose_reference),
  };
}

function convexHullAreaRatio(points: Array<{ x: number; y: number }>): number {
  if (points.length < 3) return 0;
  const unique = Array.from(new Map(points.map((point) => [`${point.x}:${point.y}`, point] as const)).values()).sort((a, b) =>
    a.x === b.x ? a.y - b.y : a.x - b.x,
  );
  if (unique.length < 3) return 0;
  const cross = (origin: { x: number; y: number }, a: { x: number; y: number }, b: { x: number; y: number }) =>
    (a.x - origin.x) * (b.y - origin.y) - (a.y - origin.y) * (b.x - origin.x);
  const lower: Array<{ x: number; y: number }> = [];
  for (const point of unique) {
    while (lower.length >= 2 && cross(lower[lower.length - 2], lower[lower.length - 1], point) <= 0) lower.pop();
    lower.push(point);
  }
  const upper: Array<{ x: number; y: number }> = [];
  for (let index = unique.length - 1; index >= 0; index -= 1) {
    const point = unique[index];
    while (upper.length >= 2 && cross(upper[upper.length - 2], upper[upper.length - 1], point) <= 0) upper.pop();
    upper.push(point);
  }
  const hull = [...lower.slice(0, -1), ...upper.slice(0, -1)];
  if (hull.length < 3) return 0;
  let area = 0;
  for (let index = 0; index < hull.length; index += 1) {
    const point = hull[index];
    const next = hull[(index + 1) % hull.length];
    area += point.x * next.y - next.x * point.y;
  }
  return Math.max(0, Math.min(1, Math.abs(area) / 2));
}

export function parseCameras(settings: Record<string, unknown>): CameraConfig[] {
  const raw = Array.isArray(settings.devices) ? settings.devices : [];
  const output: CameraConfig[] = [];
  for (const item of raw) {
    const device = readRecord(item);
    const id = readString(device.id).trim();
    if (!id) continue;
    const controlRecord = readRecord(device.control);
    const controlType = readString(controlRecord.type).trim().toLowerCase() === "onvif" ? "onvif" : "none";
    const sources = readCameraSources(device.sources);
    output.push({
      id,
      name: readString(device.name),
      enabled: typeof device.enabled === "boolean" ? device.enabled : true,
      clock_domain: readString(device.clock_domain).trim() || `device:${id}`,
      control: {
        type: controlType,
        automation_exclusive_control_confirmed:
          controlType === "onvif" && controlRecord.automation_exclusive_control_confirmed === true,
      },
      onvif: controlType === "onvif" ? readOnvifConfig(device.onvif) ?? { xaddr: "", username: "", password: "" } : null,
      sources,
      metadata: readRecord(device.metadata),
    });
  }
  return output;
}

export function serializeCameras(settings: CameraConfig[]): Record<string, unknown> {
  return {
    schema_version: 4,
    devices: settings.map((camera) => {
      return {
        id: camera.id,
        name: camera.name,
        kind: "camera",
        enabled: camera.enabled,
        clock_domain: camera.clock_domain,
        control: {
          type: camera.control?.type === "onvif" ? "onvif" : "none",
          automation_exclusive_control_confirmed:
            camera.control?.type === "onvif" && camera.control.automation_exclusive_control_confirmed === true,
        },
        onvif: camera.control?.type === "onvif" ? camera.onvif ?? { xaddr: "", username: "", password: "" } : null,
        sources: normalizeCameraSourcesForSave(camera.sources),
        metadata: camera.metadata ?? {},
      };
    }),
  };
}

export function createDefaultCameraSource(index = 0, options?: Partial<CameraSourceConfig>): CameraSourceConfig {
  const id = options?.id?.trim() || (index === 0 ? "main" : `source_${index + 1}`);
  return {
    id,
    name: options?.name || (index === 0 ? "Principal" : `Fonte ${index + 1}`),
    enabled: options?.enabled ?? true,
    is_default: options?.is_default ?? index === 0,
    kind: options?.kind ?? "video",
    role: options?.role ?? (index === 0 ? "main" : "custom"),
    view_id: options?.view_id?.trim() || (index === 0 ? "main" : id),
    origin: normalizeSourceOrigin(options?.origin),
    video: {
      width: readOptionalFiniteNumber(options?.video?.width),
      height: readOptionalFiniteNumber(options?.video?.height),
      fps: readOptionalFiniteNumber(options?.video?.fps),
      codec: options?.video?.codec?.trim() || null,
    },
    ingest: readCameraIngestConfig(options?.ingest),
    metadata: options?.metadata ?? {},
  };
}

export function readCameraSources(value: unknown): CameraSourceConfig[] {
  if (!Array.isArray(value)) return [];
  const output: CameraSourceConfig[] = [];
  const seen = new Set<string>();
  for (const item of value) {
    const record = readRecord(item);
    const id = readString(record.id).trim();
    if (!id || seen.has(id)) continue;
    seen.add(id);
    const origin = normalizeSourceOrigin(record.origin);
    const video = readRecord(record.video);
    output.push({
      id,
      name: readString(record.name) || id,
      enabled: typeof record.enabled === "boolean" ? record.enabled : true,
      is_default: Boolean(record.is_default),
      kind: readString(record.kind).trim().toLowerCase() === "audio" ? "audio" : readString(record.kind).trim().toLowerCase() === "data" ? "data" : "video",
      role: readCameraSourceRole(record.role),
      view_id: readString(record.view_id).trim() || id,
      origin,
      video: {
        width: readOptionalFiniteNumber(video.width),
        height: readOptionalFiniteNumber(video.height),
        fps: readOptionalFiniteNumber(video.fps),
        codec: readString(video.codec).trim() || null,
      },
      ingest: readCameraIngestConfig(record.ingest),
      metadata: readRecord(record.metadata),
    });
  }
  return normalizeCameraSourcesForUi(output);
}

export function normalizeCameraSourcesForUi(sources: CameraSourceConfig[]): CameraSourceConfig[] {
  let defaultSeen = false;
  return sources.map((source, index) => {
    if (source.kind === "data" || source.origin.type === "data") {
      const metadata = { ...source.metadata };
      delete metadata.transmit;
      return {
        ...source, kind: "data", role: "custom", is_default: false, metadata,
        origin: { type: "data", rtsp_url: "" }, video: {}, ingest: { mode: "direct", host_server_id: "local" },
      };
    }
    const isDefault = source.kind === "video" && source.enabled && source.is_default && !defaultSeen;
    if (isDefault) defaultSeen = true;
    return {
      ...createDefaultCameraSource(index, source),
      is_default: isDefault,
    };
  });
}

export function normalizeCameraSourcesForSave(sources: CameraSourceConfig[]): CameraSourceConfig[] {
  const normalized = normalizeCameraSourcesForUi(sources);
  const hasDefault = normalized.some((source) => source.kind === "video" && source.enabled && source.is_default);
  if (hasDefault) return normalized;
  let defaultAssigned = false;
  return normalized.map((source) => {
    if (!defaultAssigned && source.kind === "video" && source.enabled) {
      defaultAssigned = true;
      return { ...source, is_default: true };
    }
    return source;
  });
}

export function normalizeSourceOrigin(value: unknown): CameraSourceOriginConfig {
  const record = readRecord(value);
  const origin = readString(record.type).trim().toLowerCase();
  if (origin === "data") return { type: "data", rtsp_url: "", metadata: readRecord(record.metadata) };
  const type = origin === "onvif_profile" ? "onvif_profile" : "rtsp";
  return {
    type,
    rtsp_url: readString(record.rtsp_url).trim(),
    stream_username: readString(record.stream_username).trim(),
    stream_password: readString(record.stream_password).trim(),
    profile_token: readString(record.profile_token).trim() || null,
    profile_name: readString(record.profile_name).trim() || null,
    has_ptz: Boolean(record.has_ptz),
    metadata: readRecord(record.metadata),
  };
}

export function readCameraSourceRole(value: unknown): CameraSourceRole {
  const role = readString(value).trim().toLowerCase();
  if (role === "main" || role === "sub" || role === "zoom" || role === "custom") return role;
  return "custom";
}

export function readCameraIngestConfig(value: unknown): CameraIngestConfig {
  const record = readRecord(value);
  const rawMode = readString(record.mode).trim().toLowerCase();
  const mode: CameraIngestMode =
    rawMode === "runtime_local" || rawMode === "runtime-local" || rawMode === "runtime"
      ? "runtime_local"
      : rawMode === "direct" || rawMode === "external" || rawMode === "none"
        ? "direct"
        : "centralized";
  const hostServerId = readString(record.host_server_id).trim().toLowerCase() || "local";
  return {
    mode,
    host_server_id: mode === "centralized" ? hostServerId : "local",
  };
}

export function readCameraConnectionType(value: unknown): CameraConnectionType {
  const raw = typeof value === "string" ? value.trim().toLowerCase() : "";
  if (raw === "onvif") return "onvif";
  return "rtsp";
}

export function readCameraStreamProfile(value: unknown, connectionType: CameraConnectionType): CameraStreamProfile {
  if (connectionType !== "onvif") return "custom";
  const raw = typeof value === "string" ? value.trim().toLowerCase() : "";
  if (raw === "custom") return "custom";
  return "onvif";
}

export function readOnvifConfig(
  value: unknown,
  legacy?: { legacyUsername?: string; legacyPassword?: string },
): CameraOnvifConfig | null {
  const record = readRecord(value);
  const deviceId = readString(record.device_id).trim();
  const xaddr = readString(record.xaddr).trim();
  if (!xaddr) return null;
  const username = readString(record.username).trim() || legacy?.legacyUsername?.trim() || "";
  const password = readString(record.password).trim() || legacy?.legacyPassword?.trim() || "";
  const mediaXaddr = readString(record.media_xaddr).trim();
  const ptzXaddr = readString(record.ptz_xaddr).trim();
  const profileToken = readString(record.profile_token).trim();
  const profileName = readString(record.profile_name).trim();
  const ptzProfileToken = readString(record.ptz_profile_token).trim();
  const hardware = readString(record.hardware).trim();
  return {
    device_id: deviceId || undefined,
    xaddr,
    username: username || undefined,
    password: password || undefined,
    media_xaddr: mediaXaddr || undefined,
    ptz_xaddr: ptzXaddr || undefined,
    profile_token: profileToken || undefined,
    profile_name: profileName || undefined,
    ptz_profile_token: ptzProfileToken || undefined,
    hardware: hardware || undefined,
  };
}

export function sourceAddressForDisplay(value: string): string {
  try {
    const address = new URL(value);
    if (!["rtsp:", "rtsps:", "http:", "https:"].includes(address.protocol)) return "";
    address.username = "";
    address.password = "";
    address.search = "";
    address.hash = "";
    return address.toString();
  } catch {
    return "";
  }
}
