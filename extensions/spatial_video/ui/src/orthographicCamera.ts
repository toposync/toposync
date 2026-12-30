import type { BoundsXZ } from "@toposync/plugin-api";
import type { OrthographicCamera } from "three";

type Point = { x: number; y: number };
type Size = { width: number; height: number };
export type CameraMotion = { from: Point; to: Point; factor: number };

function fitHeight(bounds: BoundsXZ, aspect: number): number {
  return Math.max(2, (bounds.maxZ - bounds.minZ) * 1.12, (bounds.maxX - bounds.minX) * 1.12 / aspect);
}

// The frustum always describes the whole scene. An area changes the zoom and
// center only, so zooming back out still reaches every projection.
export function fitOrthographicCamera(
  camera: OrthographicCamera, scene: BoundsXZ, size: Size, initial?: BoundsXZ, target?: BoundsXZ,
  previousHeight?: number,
): number {
  const aspect = size.width / size.height;
  const fullHeight = fitHeight(scene, aspect);
  const initialZoom = initial ? fullHeight / fitHeight(initial, aspect) : 1;
  const maxZoom = Math.max(1, initialZoom) * 8;
  const previousScale = previousHeight && (camera.top - camera.bottom) / (previousHeight * camera.zoom);
  camera.top = fullHeight / 2;
  camera.bottom = -camera.top;
  camera.right = camera.top * aspect;
  camera.left = -camera.right;
  if (previousScale) {
    camera.zoom = Math.max(0.35, Math.min(maxZoom, fullHeight / (previousScale * size.height)));
  } else {
    const bounds = target ?? scene;
    const centerX = (bounds.minX + bounds.maxX) / 2;
    const centerZ = (bounds.minZ + bounds.maxZ) / 2;
    camera.position.set(centerX, 80, centerZ);
    camera.lookAt(centerX, 0, centerZ);
    camera.zoom = Math.min(maxZoom, fullHeight / fitHeight(bounds, aspect));
  }
  camera.updateProjectionMatrix();
  return maxZoom;
}

export function moveOrthographicCamera(camera: OrthographicCamera, size: Size, maxZoom: number,
  { from, to, factor }: CameraMotion) {
  const unit = (camera.top - camera.bottom) / size.height;
  const oldZoom = camera.zoom;
  camera.zoom = Math.max(0.35, Math.min(maxZoom, oldZoom * factor));
  camera.position.x += unit * ((from.x - size.width / 2) / oldZoom - (to.x - size.width / 2) / camera.zoom);
  camera.position.z += unit * ((from.y - size.height / 2) / oldZoom - (to.y - size.height / 2) / camera.zoom);
  camera.updateProjectionMatrix();
}
