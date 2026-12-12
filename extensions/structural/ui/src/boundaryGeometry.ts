import type { PlanePoint, Viewport2DContext } from "@toposync/plugin-api";

import { DEFAULT_DRAWING_TOLERANCE_M, MAX_DRAWING_TOLERANCE_M, MAX_BOUNDARY_VERTICES } from "./constants";
import { distanceBetweenPoints } from "./geometry";

export function readBoundaryVertices(value: unknown): PlanePoint[] {
  if (!Array.isArray(value) || value.length > MAX_BOUNDARY_VERTICES) return [];
  const vertices: PlanePoint[] = [];
  for (const point of value) {
    if (!point || !Number.isFinite(point.x) || !Number.isFinite(point.z)) return [];
    const previous = vertices[vertices.length - 1];
    if (!previous || distanceBetweenPoints(previous, point) > 1e-6) {
      vertices.push({ x: point.x, z: point.z });
    }
  }
  return vertices;
}

export function distanceToPath(point: PlanePoint, vertices: PlanePoint[]): number {
  let nearest = Infinity;
  for (let i = 1; i < vertices.length; i++) {
    const a = vertices[i - 1];
    const b = vertices[i];
    const dx = b.x - a.x;
    const dz = b.z - a.z;
    const squaredLength = dx * dx + dz * dz;
    if (squaredLength <= 0) continue;
    const fraction = Math.min(1, Math.max(0, ((point.x - a.x) * dx + (point.z - a.z) * dz) / squaredLength));
    nearest = Math.min(nearest, Math.hypot(point.x - a.x - fraction * dx, point.z - a.z - fraction * dz));
  }
  return nearest;
}

export function drawOpenPath(ctx: CanvasRenderingContext2D, viewport: Viewport2DContext, vertices: PlanePoint[]): void {
  if (!vertices.length) return;
  const start = viewport.worldToScreen(vertices[0]);
  ctx.beginPath();
  ctx.moveTo(start.x, start.y);
  for (const vertex of vertices.slice(1)) {
    const point = viewport.worldToScreen(vertex);
    ctx.lineTo(point.x, point.y);
  }
  ctx.stroke();
}

export function drawDrawingTolerance(
  ctx: CanvasRenderingContext2D, viewport: Viewport2DContext, vertices: PlanePoint[], value: unknown,
): void {
  const tolerance = value ?? DEFAULT_DRAWING_TOLERANCE_M;
  if (typeof tolerance !== "number" || !Number.isFinite(tolerance) || tolerance <= 0 || tolerance > MAX_DRAWING_TOLERANCE_M) return;
  ctx.save();
  ctx.strokeStyle = "rgba(59,130,246,0.20)";
  ctx.lineCap = "round";
  ctx.lineJoin = "round";
  ctx.lineWidth = 2 * tolerance * viewport.scale;
  drawOpenPath(ctx, viewport, vertices);
  ctx.restore();
}
