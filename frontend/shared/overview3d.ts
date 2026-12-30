import type { BoundsXZ } from "@toposync/plugin-api";
import * as THREE from "three";
import type { OrbitControls } from "three/examples/jsm/controls/OrbitControls.js";

export function initialOverviewBounds(bounds: BoundsXZ | undefined, wallHeight: number): THREE.Box3 | null {
  if (!bounds || ![bounds.minX, bounds.maxX, bounds.minZ, bounds.maxZ, wallHeight].every(Number.isFinite)
      || bounds.minX >= bounds.maxX || bounds.minZ >= bounds.maxZ) return null;
  return new THREE.Box3(
    new THREE.Vector3(bounds.minX, 0, bounds.minZ),
    new THREE.Vector3(bounds.maxX, Math.max(0, wallHeight), bounds.maxZ),
  );
}

// The user may start inside a small room and zoom out to the entire site.
export function updateOverviewDepth(
  camera: THREE.PerspectiveCamera,
  extent: THREE.Box3 | null,
  scratch: THREE.Vector3,
  controls?: OrbitControls,
) {
  if (!extent || extent.isEmpty()) return;
  const radius = extent.getSize(scratch).length() / 2;
  const depth = camera.position.distanceTo(extent.getCenter(scratch));
  if (controls && Number.isFinite(radius)) {
    const span = controls.target.distanceTo(scratch) + radius;
    const halfFov = THREE.MathUtils.degToRad(camera.getEffectiveFOV()) / 2;
    const slope = Math.tan(halfFov) * Math.max(0.001, Math.min(1, camera.aspect));
    controls.maxDistance = Math.max(controls.maxDistance, span * (1 + 2 / slope));
  }
  const far = Math.max(200, Math.ceil((depth + radius) * 1.1));
  const near = Math.max(0.02, Math.min(0.1, (depth - radius) * 0.5));
  if (Number.isFinite(far) && (camera.far !== far || camera.near !== near)) {
    camera.far = far;
    camera.near = near;
    camera.updateProjectionMatrix();
  }
}

export function fitCameraAngledOverview(
  camera: THREE.PerspectiveCamera,
  controls: OrbitControls,
  bounds: THREE.Box3,
  extent: THREE.Box3 | null = bounds,
): void {
  if (bounds.isEmpty()) return;
  const paddedBounds = bounds.clone();
  const size = new THREE.Vector3();
  paddedBounds.getSize(size);

  const padXZ = Math.max(0.35, Math.max(size.x, size.z) * 0.08);
  const padY = Math.max(0.08, size.y * 0.04);
  paddedBounds.expandByVector(new THREE.Vector3(padXZ, padY, padXZ));

  const center = new THREE.Vector3();
  paddedBounds.getCenter(center);
  paddedBounds.getSize(size);

  // Keep the orbit target close to the ground, but fit using the real camera frustum
  // so tall walls/models don't get clipped or appear shifted.
  const targetY = paddedBounds.min.y + Math.min(0.4, size.y * 0.12);
  const target = new THREE.Vector3(center.x, targetY, center.z);

  // Bird's-eye / 3-quarters view (from a corner) to give depth while keeping the full plan visible.
  const polar = 0.68; // angle from +Y axis (0 = top-down, PI/2 = horizon)
  const azimuth = Math.PI * 0.25; // 45° corner view

  const direction = new THREE.Vector3();
  direction.setFromSpherical(new THREE.Spherical(1, polar, azimuth));

  const { min, max } = paddedBounds;
  // Solve in camera coordinates. The previous far plane must not participate in fitting.
  const vertical = Math.tan(THREE.MathUtils.degToRad(camera.getEffectiveFOV()) / 2) * 0.92;
  const horizontal = vertical * Math.max(0.001, camera.aspect);
  const right = new THREE.Vector3().crossVectors(camera.up, direction).normalize();
  const up = new THREE.Vector3().crossVectors(direction, right);
  let distance = 0.5;
  const offset = new THREE.Vector3();
  for (const x of [min.x, max.x]) for (const y of [min.y, max.y]) for (const z of [min.z, max.z]) {
    offset.set(x, y, z).sub(target);
    distance = Math.max(distance, offset.dot(direction) + Math.max(
      Math.abs(offset.dot(right)) / horizontal, Math.abs(offset.dot(up)) / vertical, 0.2,
    ));
  }
  if (!Number.isFinite(distance)) return;
  distance *= 1.03;

  // Finish a pending orbit before replacing its target, so inertia cannot move the reset view.
  if (controls.enableDamping) {
    controls.enableDamping = false;
    controls.update();
    controls.enableDamping = true;
  }
  controls.target.copy(target);
  camera.position.copy(target).addScaledVector(direction, distance);
  camera.lookAt(target);

  controls.maxDistance = Math.max(controls.maxDistance, distance * 4);
  controls.minDistance = Math.min(controls.minDistance, Math.max(0.15, distance * 0.06));
  controls.update();
  updateOverviewDepth(camera, extent ?? bounds, size, controls);
}
