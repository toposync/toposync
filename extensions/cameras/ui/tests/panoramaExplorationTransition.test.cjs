const assert = require("node:assert/strict");
const { test } = require("node:test");
const fs = require("node:fs");
const path = require("node:path");
const ts = require("typescript");
const vm = require("node:vm");

const filename = path.join(__dirname, "../src/elements/CameraPanoramaMappingModal.tsx");
const source = ts.createSourceFile(filename, fs.readFileSync(filename, "utf8"), ts.ScriptTarget.Latest, true, ts.ScriptKind.TSX);
let initialScreen = null;
function visit(node) {
  if (ts.isFunctionDeclaration(node) && node.name?.text === "initialScreen") initialScreen = node;
  ts.forEachChild(node, visit);
}
visit(source);

function fitPoints(count) {
  return Array.from({ length: count }, (_, index) => ({ id: String(index),  }));
}

test("ready panoramas open the same mapping screen regardless of control count", () => {
  assert.ok(initialScreen);
  const code = initialScreen.getText(source).replace("function initialScreen", "globalThis.initialScreen = function");
  const context = { globalThis: {}, MINIMUM_FIT_POINTS: 4 };
  vm.runInNewContext(ts.transpileModule(code, { compilerOptions: { target: ts.ScriptTarget.ES2022 } }).outputText, context);
  const job = { active: false, panorama_url: "/panorama.jpg", state: "ready", permissions: { can_activate: false }, points: fitPoints(4), solution: { preview: { eligible: false } } };
  assert.equal(context.globalThis.initialScreen(job), "mapping");
  assert.equal(context.globalThis.initialScreen({ ...job, points: fitPoints(3) }), "mapping");
});

test("the guided notification uses the exact active, validated mapping and requires live framing", () => {
  const code = source.statements
    .filter(node => ts.isFunctionDeclaration(node) && ["supportsLiveMapping", "matchesActiveMapping"].includes(node.name?.text))
    .map(node => node.getText(source)).join("\n");
  const context = {};
  vm.runInNewContext(ts.transpileModule(code, { compilerOptions: { target: ts.ScriptTarget.ES2022 } }).outputText, context);
  const reference = { compatible: true, geometry: { framing: "fixed" } };
  const job = {
    id: "map", revision: 6, active: true, permissions: { map_validated: true },
    camera_id: "camera", element_id: "element", composition_id: "ground", source_id: "wide",
    source_panorama: reference, solution: { type: "panorama_image_plane_v1" },
  };
  const matches = change => context.matchesActiveMapping(
    { ...job, ...change }, { job_id: "map", revision: 6 }, "ground", "element", "camera", "wide",
  );
  assert.equal(matches({}), true);
  assert.equal(matches({ solution: { type: "panorama_ray_plane_v1" }, source_panorama: { compatible: true } }), true);
  for (const change of [
    { id: "other" }, { revision: 7 }, { active: false }, { permissions: { map_validated: false } },
    { camera_id: "other" }, { source_id: "other" }, { composition_id: "other" }, { element_id: "other" },
    { source_panorama: { ...reference, compatible: false } }, { source_panorama: { compatible: true } },
    { source_panorama: { ...reference, geometry: { framing: "movable" } } },
  ]) assert.equal(matches(change), false, JSON.stringify(change));
});
