const assert = require("node:assert/strict");
const { test, after } = require("node:test");
const fs = require("node:fs");
const os = require("node:os");
const path = require("node:path");
const typescript = require("typescript");

const directory = fs.mkdtempSync(path.join(os.tmpdir(), "toposync-panorama-editor-"));
for (const name of ["panoramaCrop", "panoramaEditor"]) {
  const source = fs.readFileSync(path.resolve(__dirname, `../src/settings/${name}.ts`), "utf8");
  fs.writeFileSync(path.join(directory, `${name}.js`), typescript.transpileModule(source, {
    compilerOptions: { module: typescript.ModuleKind.CommonJS, target: typescript.ScriptTarget.ES2022 },
  }).outputText);
}
const { FULL_PANORAMA_CROP } = require(path.join(directory, "panoramaCrop.js"));
const { canonicalPanoramaPoint, changePanoramaDraft, nearbyPanoramaPoint, pointHasPanoramaCoverage, pointInsidePanoramaCrop, refreshPanoramaEditorPoints, rememberPanoramaGesture, samePanoramaDraft, travelPanoramaHistory } = require(path.join(directory, "panoramaEditor.js"));
after(() => fs.rmSync(directory, { recursive: true, force: true }));

const point = (id, fields = {}) => ({ id, name: null, u: .5, v: .5, persistence: "preset", status: "draft", origin: null, ...fields });
const initial = (points = []) => ({ past: [], present: { crop: FULL_PANORAMA_CROP, points }, future: [] });

test("draft history reverses area, additions, name and position together without mutating prior states", () => {
  const original = initial();
  let history = changePanoramaDraft(original, { crop: { ...FULL_PANORAMA_CROP, v_start: .1, v_height: .8 }, points: [] });
  history = changePanoramaDraft(history, { ...history.present, points: [point("one")] });
  history = changePanoramaDraft(history, { ...history.present, points: [point("one", { name: "Gate", u: .6 })] });
  const latest = structuredClone(history.present);
  history = travelPanoramaHistory(history, "undo");
  assert.equal(history.present.points[0].name, null);
  history = travelPanoramaHistory(history, "undo");
  assert.equal(history.present.points.length, 0);
  history = travelPanoramaHistory(history, "undo");
  assert.deepEqual(history.present, original.present);
  for (let index = 0; index < 3; index++) history = travelPanoramaHistory(history, "redo");
  assert.deepEqual(history.present, latest);
  assert.deepEqual(original, initial());
});

test("a drag records one undo step and cancellation preserves redo", () => {
  const before = initial([point("one")]);
  let history = before;
  for (const u of [.55, .6, .65]) history = changePanoramaDraft(history, { ...history.present, points: [point("one", { u })] }, false);
  history = rememberPanoramaGesture(history, before.present);
  assert.equal(history.past.length, 1);
  history = travelPanoramaHistory(history, "undo");
  assert.equal(history.present.points[0].u, .5);
  const cancelled = changePanoramaDraft(changePanoramaDraft(history, { ...history.present, points: [] }, false), history.present, false);
  assert.equal(travelPanoramaHistory(cancelled, "redo").present.points[0].u, .65);
  assert.equal(changePanoramaDraft(history, { ...history.present, points: [point("two")] }).future.length, 0);
});

test("history is bounded and remote status alone does not make local edits dirty", () => {
  let history = initial([point("one")]);
  for (let index = 0; index < 60; index++) history = changePanoramaDraft(history, { ...history.present, points: [point("one", { name: String(index) })] });
  assert.equal(history.past.length, 30);
  assert.equal(samePanoramaDraft(history.present, { ...history.present, points: [{ ...history.present.points[0], status: "ready", origin: "toposync_created" }] }), true);
});

test("source progress locates existing points without losing local names or introducing an undo deletion", () => {
  const saved = initial([point("existing", { u: null, v: null, status: "unlocated", origin: "camera_existing" })]).present;
  const local = changePanoramaDraft({ past: [], present: saved, future: [] }, { ...saved, points: [{ ...saved.points[0], name: "Local name" }] });
  const incoming = [point("existing", { status: "ready", origin: "camera_existing" }), point("found", { status: "ready", origin: "camera_existing", u: .8 })];
  const refreshed = refreshPanoramaEditorPoints(local, saved, incoming);
  assert.equal(refreshed.history.present.points[0].u, .5);
  assert.equal(refreshed.history.present.points[0].name, "Local name");
  assert.equal(refreshed.history.present.points[0].status, "ready");
  const undone = travelPanoramaHistory(refreshed.history, "undo");
  assert.equal(undone.present.points[0].name, null);
  assert.equal(undone.present.points[0].u, .5);
  assert.equal(undone.present.points[1].id, "found");
});

test("refresh does not resurrect a locally removed saved draft", () => {
  const saved = initial([point("draft")]).present;
  const local = changePanoramaDraft({ past: [], present: saved, future: [] }, { ...saved, points: [] });
  const refreshed = refreshPanoramaEditorPoints(local, saved, saved.points);
  assert.equal(refreshed.history.present.points.length, 0);
  assert.equal(travelPanoramaHistory(refreshed.history, "undo").present.points[0].id, "draft");
});

test("a concurrently verified position never qualifies different local coordinates", () => {
  const saved = initial([point("draft")]).present;
  const local = changePanoramaDraft({ past: [], present: saved, future: [] }, { ...saved, points: [point("draft", { u: .7 })] });
  const incoming = [point("draft", { status: "ready", origin: "toposync_created" })];
  const refreshed = refreshPanoramaEditorPoints(local, saved, incoming);
  assert.equal(refreshed.history.present.points[0].u, .7);
  assert.equal(refreshed.history.present.points[0].status, "needs_revalidation");
  assert.equal(refreshed.history.present.points[0].reason, "point_revision_conflict");
  assert.equal(travelPanoramaHistory(refreshed.history, "undo").present.points[0].status, "ready");
});

test("point coordinates remain canonical across a presentation seam and finite sources do not wrap", () => {
  const result = canonicalPanoramaPoint(.3, .6, .8, true);
  assert.ok(Math.abs(result.u - .1) < 1e-9);
  assert.equal(result.v, .6);
  assert.deepEqual(canonicalPanoramaPoint(-.2, 1.2, .8, false), { u: 0, v: 1 });
  assert.ok(canonicalPanoramaPoint(1, .5, 0, false).u < 1);
  const crop = { u_start: .9, u_width: .2, v_start: .3, v_height: .4 };
  assert.equal(pointInsidePanoramaCrop({ u: .05, v: .5 }, crop), true);
  assert.equal(pointInsidePanoramaCrop({ u: .05, v: .5 }, crop, false), false);
  assert.equal(pointInsidePanoramaCrop({ u: .5, v: .5 }, crop), false);
  for (const position of [{ u: null, v: null }, { u: NaN, v: .5 }, { u: 1, v: .5 }, { u: .5, v: -1 }]) assert.equal(pointInsidePanoramaCrop(position, FULL_PANORAMA_CROP), false);
});

test("a coverage hole and missing evidence reject a destination even inside photographed bounds", () => {
  const coverage = { width: 2, height: 2, data: new Uint8Array([255, 0, 255, 255]) };
  assert.equal(pointHasPanoramaCoverage({ u: .2, v: .2 }, coverage), true);
  assert.equal(pointHasPanoramaCoverage({ u: .8, v: .2 }, coverage), false);
  assert.equal(pointHasPanoramaCoverage({ u: .8, v: 1 }, coverage), true);
  for (const invalid of [null, undefined, { ...coverage, data: [] }, { ...coverage, data: new Uint8Array(3) }, { ...coverage, width: Infinity }, { ...coverage, height: 0 }]) assert.equal(pointHasPanoramaCoverage({ u: .2, v: .2 }, invalid), false);
});

test("nearby selection crosses the seam without merging names or unknown positions", () => {
  const points = [point("unknown", { u: null, v: null }), point("existing", { u: .995, name: "Same name", status: "ready" })];
  assert.equal(nearbyPanoramaPoint(points, { u: .005, v: .5 }, 1000, 500, true).id, "existing");
  assert.equal(nearbyPanoramaPoint(points, { u: .005, v: .5 }, 1000, 500, false), undefined);
  assert.equal(nearbyPanoramaPoint(points, { u: .5, v: .5 }, 1000, 500, true), undefined);
});

test("remote deletion removes saved points from undo history while preserving unsaved work", () => {
  const removed = point("removed", { status: "ready" });
  const unsaved = point("new");
  const original = initial([removed]);
  const history = changePanoramaDraft(original, { ...original.present, points: [removed, unsaved] });
  const refreshed = refreshPanoramaEditorPoints(history, original.present, []);
  assert.deepEqual(refreshed.history.present.points, [unsaved]);
  assert.deepEqual(refreshed.saved.points, []);
  assert.deepEqual(travelPanoramaHistory(refreshed.history, "undo").present.points, []);
});
