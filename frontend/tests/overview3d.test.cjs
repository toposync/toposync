const assert = require("node:assert/strict");
const { test } = require("node:test");
const fs = require("node:fs");
const path = require("node:path");
const vm = require("node:vm");
const ts = require("typescript");
const THREE = require("three");
const moduleScope = { require, exports: {} };
vm.runInNewContext(ts.transpileModule(fs.readFileSync(path.resolve(__dirname, "../shared/overview3d.ts"), "utf8"), {
  compilerOptions: { module: ts.ModuleKind.CommonJS, target: ts.ScriptTarget.ES2022 },
}).outputText, moduleScope);
const { initialOverviewBounds, fitCameraAngledOverview, updateOverviewDepth } = moduleScope.exports;

for (const aspect of [390/844, 844/390, 1440/900]) {
  test("large surroundings and small rooms fit without using the previous depth range, aspect " + aspect, () => {
    const camera = new THREE.PerspectiveCamera(65, aspect, .1, 200);
    const controls = { target: new THREE.Vector3(), minDistance: .1, maxDistance: 40, update() {} };
    for (const span of [360, 4, 0]) {
      const box = new THREE.Box3(new THREE.Vector3(-span, 0, -span/2), new THREE.Vector3(span, 6, span/2));
      fitCameraAngledOverview(camera, controls, box);
      camera.updateMatrixWorld(true);
      for (const x of [-span, span]) for (const y of [0, 6]) for (const z of [-span/2, span/2]) {
        const point = new THREE.Vector3(x, y, z).project(camera);
        for (const v of point.toArray()) assert.ok(Math.abs(v) < 1);
      }
      camera.position.multiplyScalar(3);
      updateOverviewDepth(camera, box, new THREE.Vector3());
      assert.ok(camera.far > camera.position.distanceTo(box.max));
      assert.ok(camera.near > 0 && camera.near <= .1);
    }
  });
}

test("a room uses its floor rectangle and wall height, without clipping the wider scene", () => {
  const camera = new THREE.PerspectiveCamera(65, 390 / 692, .1, 200);
  const controls = { target: new THREE.Vector3(), minDistance: .3, maxDistance: 40, update() {} };
  const room = initialOverviewBounds({ minX: 8, maxX: 12, minZ: -8, maxZ: -2 }, 2.7);
  assert.deepEqual(room.min.toArray(), [8, 0, -8]);
  assert.deepEqual(room.max.toArray(), [12, 2.7, -2]);
  const site = new THREE.Box3(new THREE.Vector3(-300, 0, -200), new THREE.Vector3(500, 10, 200));
  fitCameraAngledOverview(camera, controls, room, site);
  const atRoom = camera.position.clone();
  assert.equal(controls.target.x, 10);
  assert.equal(controls.target.z, -5);
  assert.ok(camera.far > camera.position.distanceTo(site.max));
  const initialLimit = controls.maxDistance;

  fitCameraAngledOverview(camera, controls, site);
  assert.ok(camera.position.distanceTo(controls.target) < initialLimit);
  assert.equal(controls.target.x, 100);
  fitCameraAngledOverview(camera, controls, room, site);
  assert.ok(camera.position.distanceTo(atRoom) < 1e-6);
});

test("late geometry updates depth and zoom-out limit without changing a manual viewpoint", () => {
  const camera = new THREE.PerspectiveCamera(65, .45, .1, 200);
  camera.position.set(-1, 5, 6);
  const controls = { target: new THREE.Vector3(2, 0, 0), maxDistance: 40 };
  const extent = new THREE.Box3(new THREE.Vector3(-2, 0, -2), new THREE.Vector3(1500, 4, 20));
  updateOverviewDepth(camera, extent, new THREE.Vector3(), controls);
  assert.ok(controls.maxDistance > 1500);
  assert.ok(camera.far > camera.position.distanceTo(extent.max));
  assert.deepEqual(camera.position.toArray(), [-1, 5, 6]);
  assert.deepEqual(controls.target.toArray(), [2, 0, 0]);
});

test("missing or degenerate areas use the full-scene fallback", () => {
  const rect = { minX: 0, minZ: 0, maxX: 6, maxZ: 30 };
  for (const bounds of [undefined, { ...rect, maxZ: NaN }, { ...rect, minX: 6 }, { ...rect, maxZ: -1 }]) {
    assert.equal(initialOverviewBounds(bounds, 2.7), null);
  }
});
