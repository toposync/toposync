import { LineMaterial } from "three/examples/jsm/lines/LineMaterial.js";
import { LineSegments2 } from "three/examples/jsm/lines/LineSegments2.js";
import { LineSegmentsGeometry } from "three/examples/jsm/lines/LineSegmentsGeometry.js";

type Trail = readonly { x: number; z: number }[];

// WebGL native lines usually render at one pixel. Use screen-space width and reuse the
// buffers for the maximum 2,048 recorded observations while scrubbing or receiving updates.
export function createScreenTrail(THREE: typeof import("three"), color: number, height = 0.01) {
  const positions = new Float32Array(2048 * 6);
  const geometry = new LineSegmentsGeometry().setPositions(positions);
  const style = { color, transparent: true, depthTest: false, depthWrite: false };
  const line = new LineSegments2(geometry, new LineMaterial({ ...style, linewidth: 3.5 }));
  const markers = new THREE.Points(new THREE.BufferGeometry(),
    new THREE.PointsMaterial({ ...style, size: 9, sizeAttenuation: false }));
  const endpoints = new THREE.Float32BufferAttribute(new Float32Array(2048 * 3), 3);
  markers.geometry.setAttribute("position", endpoints);
  line.renderOrder = 10_000;
  markers.renderOrder = 10_001;
  line.frustumCulled = markers.frustumCulled = false;

  function update(trails: readonly Trail[], pin?: { x: number; z: number }) {
    let offset = 0;
    let count = 0;
    for (const trail of trails) {
      for (let index = 1; index < trail.length && offset < positions.length; index++) {
        const a = trail[index - 1], b = trail[index];
        positions[offset++] = a.x;
        positions[offset++] = height;
        positions[offset++] = a.z;
        positions[offset++] = b.x;
        positions[offset++] = height;
        positions[offset++] = b.z;
      }
      // A sample after a gap can be a point on its own. Never connect it to the previous track.
      const last = trail.at(-1);
      if (last && count < endpoints.count && (last.x !== pin?.x || last.z !== pin.z)) {
        endpoints.setXYZ(count++, last.x, height + 0.01, last.z);
      }
    }
    // Both endpoints share one interleaved buffer. Refresh picking bounds lazily after an update.
    geometry.instanceCount = offset / 6;
    geometry.getAttribute("instanceStart").needsUpdate = true;
    geometry.boundingBox = geometry.boundingSphere = null;
    markers.geometry.setDrawRange(0, count);
    markers.geometry.boundingSphere = null;
    endpoints.needsUpdate = true;
  }

  function dispose() {
    geometry.dispose();
    line.material.dispose();
    markers.geometry.dispose();
    markers.material.dispose();
  }

  return { line, markers, update, dispose };
}
