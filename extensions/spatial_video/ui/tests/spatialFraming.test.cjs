const assert = require("node:assert/strict");
const { test } = require("node:test");
const fs = require("node:fs");
const path = require("node:path");
const ts = require("typescript");
const vm = require("node:vm");
const THREE = require("three");

function load(file, dependencies = require) {
  const scope = { require: dependencies, exports: {} };
  const code = fs.readFileSync(path.resolve(__dirname, "../src", file), "utf8");
  vm.runInNewContext(ts.transpileModule(code, {
    compilerOptions: { module: ts.ModuleKind.CommonJS, target: ts.ScriptTarget.ES2022, jsx: ts.JsxEmit.ReactJSX },
  }).outputText, scope);
  return scope.exports;
}

const { fitOrthographicCamera, moveOrthographicCamera } = load("orthographicCamera.ts");
const scene = { minX: -175, maxX: 320, minZ: -120, maxZ: 170 };
const room = { minX: 10, maxX: 16, minZ: -31, maxZ: -1 };
const portrait = { width: 390, height: 692 };
const landscape = { width: 844, height: 238 };

function unproject(camera, size, point) {
  camera.updateMatrixWorld(true);
  return new THREE.Vector3(point.x * 2 / size.width - 1, 1 - point.y * 2 / size.height, 0).unproject(camera);
}

for (const size of [portrait, landscape]) {
  test("360 camera can leave and return to the selected area, width " + size.width, () => {
    const camera = new THREE.OrthographicCamera();
    camera.up.set(0, 0, -1);
    assert.equal(fitOrthographicCamera(camera, scene, size), 8);
    assert.equal(camera.zoom, 1);
    const overview = camera.position.clone();
    const max = fitOrthographicCamera(camera, scene, size, room, room);
    assert.equal(camera.position.x, 13);
    assert.equal(camera.position.z, -16);
    assert.equal(max, camera.zoom * 8);
    const initialZoom = camera.zoom;
    camera.updateMatrixWorld(true);
    for (const x of [room.minX, room.maxX]) for (const z of [room.minZ, room.maxZ]) {
      const projected = new THREE.Vector3(x, 0, z).project(camera);
      assert.ok(Math.max(Math.abs(projected.x), Math.abs(projected.y)) < 1);
    }
    fitOrthographicCamera(camera, scene, size, room);
    assert.equal(camera.zoom, 1);
    assert.ok(camera.position.equals(overview));
    fitOrthographicCamera(camera, scene, size, room, room);
    assert.equal(camera.zoom, initialZoom);
  });
}

test("two-finger zoom keeps the anchor, rotation and late scene bounds preserve the manual view", () => {
  const camera = new THREE.OrthographicCamera();
  camera.up.set(0, 0, -1);
  const max = fitOrthographicCamera(camera, scene, portrait, room, room);
  const zoom = camera.zoom;
  assert.ok(zoom > 8);
  const from = { x: 142, y: 308 }, to = { x: 182, y: 290 };
  const anchor = unproject(camera, portrait, from);
  moveOrthographicCamera(camera, portrait, max, { from, to, factor: 3 });
  assert.equal(camera.zoom, zoom * 3);
  assert.ok(anchor.distanceTo(unproject(camera, portrait, to)) < 1e-6);
  const manual = camera.position.clone();
  const units = 2 * camera.top / portrait.height / camera.zoom;
  const wider = { ...scene, maxX: 750 };
  const rotated = { width: 844, height: 320 };
  fitOrthographicCamera(camera, wider, rotated, room, undefined, portrait.height);
  assert.ok(camera.position.equals(manual));
  assert.ok(Math.abs(2 * camera.top / rotated.height / camera.zoom - units) < 1e-6);
  // Losing more height to the toolbar would exceed the 8x limit. Keep the target and clamp.
  const limit = fitOrthographicCamera(camera, wider, landscape, room, undefined, rotated.height);
  assert.equal(camera.zoom, limit);
  assert.ok(camera.position.equals(manual));
});

function spatialView() {
  // Exercise the same state and control callbacks used by both renderers.
  let cursor, effect;
  const slots = [];
  const hooks = {
    useState(initial) {
      const n = cursor++;
      return [slots[n] ??= initial, next => { slots[n] = next; }];
    },
    useRef(value) { return slots[cursor++] ??= { current: value }; },
    useCallback(fn) { return fn; },
    useEffect(fn) { effect = fn; },
  };
  const { useSpatialFraming, pinBounds } = load("spatialFraming.tsx", name => name === "react" ? hooks : require(name));
  const evidence = pinBounds({ x: -55, z: 44, trail: [{ x: -51, z: 40 }] });
  function render(id, occurrence, { composition = "ground", initial = room, automatic } = {}) {
    cursor = 0;
    const view = useSpatialFraming({ t: key => key }, composition, initial ?? undefined, id, occurrence, automatic);
    effect();
    return view;
  }
  return { render, evidence };
}

test("implicit evidence stays available, explicit evidence fits once, manual framing survives late data", () => {
  const { render, evidence } = spatialView();
  const passive = { automatic: false };
  render("selected", evidence, passive);
  const start = render("selected", evidence, passive);
  assert.equal(start.frame.mode, "initial");
  assert.equal(start.controls.props.children[0].props.children, "core.ui.initial_view.show_all");
  assert.ok(start.controls.props.children[1]);
  const selected = { automatic: true };
  render("selected", evidence, selected);
  const framed = render("selected", evidence, selected);
  assert.equal(framed.frame.mode, "occurrence");
  assert.ok(framed.frame.bounds.minX < -55 && framed.frame.bounds.maxX > -51);
  framed.controls.props.children[0].props.onClick();
  render("selected", evidence, selected);
  assert.equal(render("selected", evidence, selected).frame.mode, "initial");
  render("late", null, selected).interact();
  render("late", evidence, selected);
  assert.equal(render("late", evidence, selected).frame.mode, "manual");
  render(undefined, null, { composition: "second" });
  assert.equal(render(undefined, null, { composition: "second" }).frame.mode, "initial");
});

test("passive updates and an older host keep the overview without an initial area", () => {
  const { render, evidence } = spatialView();
  const legacy = { initial: null };
  const passive = { initial: null, automatic: false };
  render("first", evidence, legacy);
  const start = render("first", evidence, legacy);
  assert.equal(start.frame.mode, "initial");
  assert.equal(start.frame.bounds, undefined);
  start.controls.props.children[1].props.onClick();
  const framed = render("first", evidence, passive);
  assert.equal(framed.frame.mode, "occurrence");
  framed.interact();
  render("second", evidence, passive);
  assert.equal(render("second", evidence, passive).frame.mode, "manual");
});

test("losing a request preserves a manual view and a new selection can frame late evidence", () => {
  const { render, evidence } = spatialView();
  const selected = { automatic: true };
  const passive = { automatic: false };
  render("first", evidence, selected);
  render("first", evidence, selected).interact();
  render("second", evidence, passive);
  assert.equal(render("second", evidence, passive).frame.mode, "manual");
  render("second", null, selected);
  render("second", evidence, selected);
  assert.equal(render("second", evidence, selected).frame.mode, "occurrence");
  render(undefined, null, passive);
  assert.equal(render(undefined, null, passive).frame.bounds, room);
});

test("show all cancels a pending request and reopening it frames the occurrence", () => {
  const { render, evidence } = spatialView();
  const selected = { automatic: true };
  const passive = { automatic: false };
  render("first", null, selected).controls.props.children[0].props.onClick();
  render("second", evidence, passive);
  const overview = render("second", evidence, passive);
  assert.equal(overview.frame.mode, "all");
  render("first", evidence, selected);
  assert.equal(render("first", evidence, selected).frame.mode, "occurrence");
});

test("a passive notification cannot supply evidence for an earlier request", () => {
  const { render, evidence } = spatialView();
  const passive = { automatic: false };
  render("first", null, { automatic: true });
  render("second", evidence, passive);
  assert.equal(render("second", evidence, passive).frame.bounds, room);
});
