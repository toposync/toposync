const { test } = require("node:test");
const assert = require("node:assert/strict");
const fs = require("node:fs");
const path = require("node:path");
const ts = require("typescript");
const vm = require("node:vm");

function load(file, dependencies = {}) {
  const filename = path.resolve(__dirname, "../src", file);
  const context = { exports: {}, AbortSignal, require: name => dependencies[name] || {} };
  vm.runInNewContext(ts.transpileModule(fs.readFileSync(filename, "utf8"), {
    compilerOptions: { target: ts.ScriptTarget.ES2022, module: ts.ModuleKind.CommonJS },
  }).outputText, context);
  return context.exports;
}

const { visibleCameraPipelines, CAMERA_PIPELINE_PRESET_CARDS: cards, canUseRecipe } = load("settings/cameraFlowRecipes.ts");
test("explicit camera flows include drafts and each user flow is counted once", () => {
  const flows = visibleCameraPipelines({ pipelines: [
    { name: "implicit__legacy" }, { name: "auto", implicit: true }, { name: "live", implicit: true },
    { name: "paused", enabled: false }, { name: "audio", enabled: true }, { name: "audio", enabled: true },
  ] });
  assert.deepEqual(Array.from(flows, item => item.name), ["paused", "audio"]);
});

test("the proximity recipe leads the catalog and the simple test needs no mapping", () => {
  assert.deepEqual(Array.from(cards, card => card.preset), [
    "presence_area", "people_simple", "external_objects", "event_detection", "area_presence", "area_entry", "person_stopped", "vehicle_stopped",
    "people_individual", "person_vehicle_interaction", "doorbell_visitor", "audio_anomaly", "visual_state", "area_group_entry",
  ]);
  assert.ok(cards.every(card => card.tags.length <= 2));
  assert.equal(canUseRecipe(cards[1], [], "hd"), true);
  assert.equal(canUseRecipe(cards[0], [], "hd"), false);
});

test("mapping eligibility is source-specific, accepts legacy mappings and requires an actual area only where needed", () => {
  const element = { has_mapping: true };
  const spaces = [{ camera_elements: [element], areas: [] }];
  assert.equal(canUseRecipe(cards[0], spaces, "hd"), true);
  element.mapping = { source_id: "hd", live_mapping: false };
  assert.equal(canUseRecipe(cards[0], spaces, "hd"), false);
  element.mapping = { source_id: "hd", live_mapping: true, live_source_ids: ["hd", "low"] };
  assert.equal(canUseRecipe(cards[0], spaces, "low"), true);
  assert.equal(canUseRecipe(cards[0], spaces, "old"), false);
  assert.equal(canUseRecipe(cards.find(item => item.preset === "area_presence"), spaces, "hd"), false);
  spaces[0].areas.push({ vertices_count: 3 });
  assert.equal(canUseRecipe(cards.find(item => item.preset === "area_presence"), spaces, "hd"), true);
});

test("a lost create response checks the disabled draft once before allowing a retry", async () => {
  const requests = [];
  const { createCameraPipelinePreset } = load("api/camerasApi.ts", { "@toposync/plugin-api": {
    requestJson: async (url, options) => {
      requests.push(options.method || "GET");
      if (options.method === "POST") throw new TypeError("lost response");
      return { camera_id: "porch", pipelines: [{ name: "porch_flow", source_ids: ["hd"], enabled: false }] };
    },
  } });
  const saved = await createCameraPipelinePreset("porch", { source_id: "hd" }, undefined, "porch_flow");
  assert.equal(saved.pipeline_name, "porch_flow");
  assert.deepEqual(requests, ["POST", "GET"]);
  await assert.rejects(createCameraPipelinePreset("porch", { source_id: "low" }, undefined, "porch_flow"), /lost response/);
});

test("notification defaults follow the active language and server failures keep sensitive details out of the form", () => {
  const { recipeNotification, recipeCreationError } = load("settings/cameraFlowRecipes.ts");
  assert.match(recipeNotification("presence_area", "pt-BR").notification_title, /Presença detectada/);
  assert.match(recipeNotification("people_simple", "en").notification_title, /Person detected/);
  const error = new Error("camera rtsp://secret@device/private");
  error.status = 400;
  assert.doesNotMatch(recipeCreationError(error, "en"), /secret|private/);
});

test("only provider tracking can use an enabled data source", () => {
  const { recipeSources } = load("settings/cameraFlowRecipes.ts");
  const sources = [
    { id: "objects", kind: "data", enabled: true },
    { id: "off", kind: "data", enabled: false },
    { id: "main", kind: "video", enabled: true },
  ];
  for (const card of cards) {
    const identifiers = recipeSources(sources, card.preset).map(source => source.id);
    assert.deepEqual(identifiers, card.preset === "external_objects" ? ["objects", "main"] : ["main"]);
  }
});
