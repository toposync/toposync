import type { ElementType } from "@toposync/plugin-api";
import type { Composition } from "../../util/api";
import type { CaptureGroup } from "../../util/captures";
import { localToGeographic, readGeoreference } from "../../util/georeference";

export type SpatialOrigin = "position" | "camera" | "probable";
export type SpatialPoint = { x: number; y: number; z: number; compositionId: string; elementId?: string };
export type SpatialSource = SpatialPoint & { origin: SpatialOrigin; group: CaptureGroup };
export type ScreenPoint = { x: number; y: number };
export type SpatialProject = (point: SpatialPoint) => ScreenPoint | null;

export function resolveSpatialCaptures(
  groups: CaptureGroup[], compositions: Composition[], types: Record<string, ElementType>,
  activeId: string, geographic: boolean, includeInferred: boolean,
) {
  const cameras = new Map<string, SpatialPoint | null>();
  const spaces = new Map(compositions.map(item => [item.id, item]));
  for (const { id, elements } of compositions) {
    for (const element of elements) {
      let camera: string | undefined;
      try { camera = types[element.type]?.getCaptureCameraId?.(element); }
      catch { continue; }
      if (!camera) continue;
      // A camera can occur on several floors. The first match alone is not evidence.
      cameras.set(camera, cameras.has(camera) ? null : { ...element.position, compositionId: id, elementId: element.id });
    }
  }
  const points: SpatialSource[] = [];
  const sections: Record<SpatialOrigin | "other" | "unplaced", CaptureGroup[]> = {
    position: [], camera: [], probable: [], other: [], unplaced: [],
  };
  for (const group of groups) {
    const marker = group.markers[0];
    const world = marker?.world;
    const origin = world ? "position" : marker?.camera_inferred ? "probable" : "camera";
    const location = world
      ? { x: world.x, z: world.z, y: 0, compositionId: world.composition_id }
      : marker?.camera_id && (!marker.camera_inferred || includeInferred) ? cameras.get(marker.camera_id) : null;
    if (!location || ![location.x, location.y, location.z].every(Number.isFinite) || !location.compositionId) {
      sections.unplaced.push(group);
      continue;
    }
    if (geographic) {
      const reference = readGeoreference(spaces.get(location.compositionId)?.meta?.georeference);
      try {
        if (!reference || Math.abs(localToGeographic(location, reference).lat) > 85.05112878) {
          sections.unplaced.push(group);
          continue;
        }
      } catch { sections.unplaced.push(group); continue; }
    } else if (location.compositionId !== activeId) {
      sections.other.push(group);
      continue;
    }
    points.push({ ...location, origin, group });
    sections[origin].push(group);
  }
  return { points, sections };
}

type Cluster = ScreenPoint & {
  origin: SpatialOrigin; compositionId: string; count: number; groups: CaptureGroup[];
};
export type SpatialLabel = Cluster & { left: number; top: number; width: number; preview: boolean };
export type Obstacle = { left: number; right: number; top: number; bottom: number };

type Anchor = { screenX: number; screenY: number };
type ScreenImage = Anchor & { image?: { anchor: readonly number[] } };
export type ScreenNotification = ScreenImage & {
  companions?: readonly ScreenImage[];
  trails?: readonly (readonly ScreenPoint[])[];
};

export function controlObstacle({ screenX, screenY }: Anchor, halfWidth = 22): Obstacle {
  return { left: screenX - halfWidth, right: screenX + halfWidth, top: screenY - 22, bottom: screenY + 22 };
}

// Protect the pin, optional anchored images, and each trail separately. Never join gaps between tracks.
export function notificationObstacles(pin: ScreenNotification): Obstacle[] {
  const obstacles: Obstacle[] = [];
  for (const { screenX, screenY, image } of [pin, ...pin.companions ?? []]) {
    if (!image) {
      obstacles.push({ left: screenX - 22, right: screenX + 22, top: screenY - 48, bottom: screenY + 8 });
      continue;
    }
    // Keep in sync with the maximum dimensions of .activityMapImage.
    const left = screenX - image.anchor[0] * 160, top = screenY - image.anchor[1] * 140;
    obstacles.push({ left, top, right: left + 160, bottom: top + 140 });
  }
  for (const trail of pin.trails ?? []) {
    // Coalesce small consecutive steps to bound the cost of a densely sampled path.
    let last: Obstacle | undefined;
    for (let index = 0; index < trail.length; index++) {
      const a = trail[Math.max(0, index - 1)], b = trail[index];
      const left = Math.min(a.x, b.x) - 5, right = Math.max(a.x, b.x) + 5;
      const top = Math.min(a.y, b.y) - 5, bottom = Math.max(a.y, b.y) + 5;
      if (last && Math.max(last.right, right) - Math.min(last.left, left) <= 28 &&
          Math.max(last.bottom, bottom) - Math.min(last.top, top) <= 28) {
        last.left = Math.min(last.left, left);
        last.right = Math.max(last.right, right);
        last.top = Math.min(last.top, top);
        last.bottom = Math.max(last.bottom, bottom);
      } else {
        last = { left, right, top, bottom };
        obstacles.push(last);
      }
    }
  }
  return obstacles;
}

// Quantize after projection. Movement, rotation and zoom never mutate the underlying world points.
export function spatialLabels(points: SpatialSource[], project: SpatialProject, width: number, height: number, avoid: Obstacle[] = []) {
  const bins = new Map<string, Cluster>();
  for (const point of points) {
    const pixel = project(point);
    if (!pixel || !Number.isFinite(pixel.x) || !Number.isFinite(pixel.y) ||
        pixel.x < 0 || pixel.x > width || pixel.y < 0 || pixel.y > height) continue;
    const { origin, compositionId, group } = point;
    const id = JSON.stringify([origin, compositionId, Math.floor(pixel.x / 86), Math.floor(pixel.y / 64)]);
    const bin = bins.get(id);
    if (bin) {
      bin.count += group.count;
      bin.x += (pixel.x - bin.x) * group.count / bin.count;
      bin.y += (pixel.y - bin.y) * group.count / bin.count;
      bin.groups.push(group);
    } else {
      bins.set(id, { x: pixel.x, y: pixel.y, count: group.count, groups: [group], compositionId, origin });
    }
  }
  const result: SpatialLabel[] = [];
  // Each label tries several columns. Keep one ordered list instead of filtering
  // and sorting the same controls and trail segments again for each attempt.
  const taken = [...avoid].sort((a, b) => a.top - b.top);
  const deferred: Cluster[] = [];
  let previews = width < 600 ? 1 : 4;
  const max = Math.min(40, Math.ceil(width * height / 11500));
  const rank = { position: 0, camera: 1, probable: 2 };
  // Reserve space for observed locations first. Inference must never displace all confirmed sources.
  for (const group of [...bins.values()].sort((a, b) => rank[a.origin] - rank[b.origin] || b.count - a.count)) {
    let label: SpatialLabel | undefined;
    if (result.length < max) {
      for (const preview of previews > 0 ? [true, false] : [false]) {
        const size = (group.count < 1000 ? 72 : 94) + (preview ? 52 : 0);
        if (size + 8 > width) continue;
        const position = nearestFreePosition(group, size, width, height, taken);
        if (!position) continue;
        const { left, top } = position;
        const index = taken.findIndex(rect => rect.top > top);
        taken.splice(index < 0 ? taken.length : index, 0, { left, top, right: left + size, bottom: top + 44 });
        label = { ...group, left, top, width: size, preview };
        if (preview) previews--;
        break;
      }
    }
    if (label) result.push(label);
    else deferred.push(group);
  }
  // In dense grids adjacent bins can share a label. Keep provenance and floors separate.
  for (const group of deferred) {
    let nearest: SpatialLabel | undefined;
    let best = 220;
    for (const label of result) {
      if (label.origin !== group.origin || label.compositionId !== group.compositionId) continue;
      const distance = Math.hypot(label.x - group.x, label.y - group.y);
      if (distance < best) { nearest = label; best = distance; }
    }
    if (!nearest) continue;
    nearest.count += group.count;
    nearest.x += (group.x - nearest.x) * group.count / nearest.count;
    nearest.y += (group.y - nearest.y) * group.count / nearest.count;
    nearest.groups.push(...group.groups);
  }
  return result;
}

// A vertical route or a stack of controls may occupy the whole centre column on a phone.
function nearestFreePosition(group: Cluster, width: number, viewportWidth: number, height: number, taken: Obstacle[]) {
  const gap = group.origin === "position" ? 10 : 26;
  const center = group.x - width / 2;
  const side = width / 2 + gap;
  let best = 175;
  let position: { left: number; top: number } | undefined;
  for (const offset of [0, -side, side, -side - 40, side + 40]) {
    const left = Math.max(4, Math.min(center + offset, viewportWidth - width - 4));
    if (Math.abs(left - center) >= best) continue;
    const top = nearestFreeTop(group, left, width, height, taken, gap);
    if (top === undefined) continue;
    const distance = Math.hypot(left - center, top + 22 - group.y);
    if (distance < best) { position = { left, top }; best = distance; }
  }
  return position;
}

function nearestFreeTop(group: Cluster, left: number, width: number, height: number, taken: Obstacle[], gap: number) {
  let protectPin = group.x + gap > left && group.x - gap < left + width;
  let start = 4;
  let best = 175;
  let top: number | undefined;
  function consider(end: number) {
    if (end - start < 44) return;
    const candidate = Math.min(end - 44, Math.max(start, group.y - 22));
    const distance = Math.abs(candidate + 22 - group.y);
    if (distance < best) { top = candidate; best = distance; }
  }
  function skipPin() {
    consider(Math.min(height - 4, group.y - gap));
    start = Math.max(start, group.y + gap);
    protectPin = false;
  }
  for (const rect of taken) {
    if (rect.right + 4 <= left || rect.left >= left + width + 4) continue;
    if (protectPin && group.y - gap + 4 < rect.top) skipPin();
    consider(Math.min(height, rect.top) - 4);
    start = Math.max(start, rect.bottom + 4);
    if (start + 44 > height - 4 || start + 22 >= group.y + best) return top;
  }
  if (protectPin) skipPin();
  consider(height - 4);
  return top;
}
