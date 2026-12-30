const assert = require("node:assert/strict");
const { test, before, after } = require("node:test");
const fs = require("node:fs");
const path = require("node:path");
const typescript = require("typescript");
const { chromium, expect } = require("@playwright/test");

const root = path.resolve(__dirname, "../../../..");
const modules = {};
for (const source of [
  "extensions/vision/ui/src/pipelines/BestFrame.tsx", "extensions/vision/ui/src/translations.ts",
  "frontend/packages/pipeline-ui/ManualPanel.tsx", "frontend/packages/pipeline-ui/panel.ts",
  "frontend/packages/pipeline-ui/PipelinesNumberInput.tsx", "frontend/packages/pipeline-ui/format.ts",
  "frontend/packages/pipeline-ui/select.ts", "frontend/src/util/i18n.ts", "frontend/src/util/pipelineOperatorTranslations.ts",
  "frontend/src/ui/streams/inspectionTranslations.ts", "frontend/src/ui/notifications/activityTranslations.ts",
  "frontend/src/ui/screens/pipelines/utils.ts", "frontend/src/ui/screens/pipelines/constants.ts",
  "frontend/src/ui/screens/pipelines/editor/panels/panelInputPath.ts",
]) {
  modules["/" + source.replace(/\.tsx?$/, "")] = typescript.transpileModule(fs.readFileSync(path.join(root, source), "utf8"), {
    compilerOptions: { module: typescript.ModuleKind.CommonJS, target: typescript.ScriptTarget.ES2022, jsx: typescript.JsxEmit.React, esModuleInterop: true },
  }).outputText;
}

let browser;
before(async () => { browser = await chromium.launch(); });
after(async () => { await browser?.close(); });

async function mount(t, locale, width) {
  const page = await browser.newPage({ viewport: { width, height: 820 } });
  t.after(() => page.close());
  page.setDefaultTimeout(5000);
  await page.route("**/*", route => route.request().isNavigationRequest()
    ? route.fulfill({ contentType: "text/html", body: '<div id="root"></div>' })
    : route.abort());
  await page.goto("http://best-frame.test/ingress/");
  await page.addStyleTag({ path: path.join(root, "frontend/src/ui/styles.css") });
  for (const name of ["react", "react-dom"]) {
    await page.addScriptTag({ path: path.join(path.dirname(require.resolve(name)), `umd/${name}.development.js`) });
  }
  await page.evaluate(({ modules, locale }) => {
    const cache = { react: React };
    function load(key) {
      if (cache[key]) return cache[key];
      if (!modules[key]) throw Error("Module missing " + key);
      const exports = cache[key] = {};
      const imports = name => load(name.startsWith(".") ? new URL(name, location.origin + key).pathname : name);
      new Function("require", "exports", modules[key])(imports, exports);
      return exports;
    }
    const { i18n } = load("/frontend/src/util/i18n");
    const { bestFrameTranslations } = load("/extensions/vision/ui/src/translations");
    const { BestFrameConfigCard } = load("/extensions/vision/ui/src/pipelines/BestFrame");
    const { ManualPanel } = load("/frontend/packages/pipeline-ui/ManualPanel");
    const { panelInputPath } = load("/frontend/src/ui/screens/pipelines/editor/panels/panelInputPath");
    window.utils = load("/frontend/src/ui/screens/pipelines/utils");
    i18n.registerTranslations(bestFrameTranslations);
    i18n.setLocale(locale);
    function Editor() {
      const [config, editConfig] = React.useState({ input_artifact_name: "masked" });
      const [{ operators: upstreamOperators, mode, edges }, setLocation] = React.useState({ operators: ["camera.source"] });
      window.move = (operators, mode, edges) => setLocation({ operators, mode, edges });
      const steps = [...upstreamOperators, "vision.best_frame"].map((operatorId, i) => ({
        nodeId: String(i), operatorId, configText: JSON.stringify({ password: "private", emit_mode: mode }),
      }));
      const defs = Object.fromEntries(steps.map(({ operatorId }) => [operatorId, {
        capabilities: ({ "camera.source": ["source"], "vision.track": ["split_stream"], "vision.detect": ["split_stream"],
          "vision.group_events": ["split_stream"], "core.lifecycle_from_boolean": ["event"] })[operatorId] ?? [],
        outputs: [{ name: "out", preserves_input_contract: true }],
        ...(operatorId === "vision.detect" && { defaults: { emit_mode: "events" },
          config_schema: { properties: { emit_mode: { enum: ["events", "annotate", "filter"] } } } }),
      }]));
      const inputPath = () => panelInputPath(steps, steps.length - 1, defs,
        edges?.map(([source, target, targetPort = "in"]) => ({
          data: { sourceNodeId: String(source), targetNodeId: String(target), sourcePort: "out", targetPort },
        })));
      window.inputPath = inputPath;
      window.restore = editConfig;
      window.config = config;
      const panel = { config, editConfig, i18n, editors: { inputPath }, upstreamOperators, showAdvanced: true, openTelemetry: field => { window.field = field; } };
      return React.createElement(ManualPanel, { panel }, React.createElement(BestFrameConfigCard));
    }
    ReactDOM.createRoot(document.querySelector("#root")).render(React.createElement(Editor));
  }, { modules, locale });
  return page;
}

test("changing position suggests a strategy without rewriting settings on a narrow screen", async t => {
  const page = await mount(t, "pt-BR", 320);
  const saved = () => page.evaluate(() => window.config);
  const rate = page.getByLabel("Máximo de quadros por segundo");
  await rate.fill("2");
  await expect(page.getByText(/Janela de 500 ms/)).toBeVisible();
  await page.getByLabel("Região de avaliação").selectOption("full");
  const before = await saved();
  await expect(page.getByText(/últimos 400 ms/)).toBeVisible();
  await page.evaluate(() => window.move(["camera.source", "vision.detect"], "annotate"));
  await expect(page.getByRole("button", { name: /Selecionar cena detectada/ })).toBeVisible();
  assert.ok(await page.evaluate(() => document.documentElement.scrollWidth <= innerWidth));
  assert.deepEqual(await saved(), before);
  await page.getByRole("button", { name: /Selecionar cena detectada/ }).click();
  assert.equal((await saved()).target_fps, 2);
  assert.equal((await saved()).maximum_age_ms, 1500);
  assert.equal((await saved()).emit_first, false);
  assert.equal((await saved()).region, "auto");
  await page.evaluate(() => window.move(["camera.source", "vision.detect", "vision.track"], "annotate"));
  await page.getByRole("button", { name: /Escolher evidência/ }).click();
  await expect(rate).toHaveCount(0);
  await expect(page.getByLabel("Ganho mínimo")).toHaveValue("0.05");
  const selection = await saved();
  assert.equal(selection.input_artifact_name, "masked");
  assert.equal(selection.policy, "improvement");
  assert.equal(selection.target_fps, null);
  assert.equal(selection.maximum_age_ms, null);
  assert.equal(selection.emit_first, null);
  await page.getByRole("combobox", { name: "Saída" }).selectOption("score_only");
  assert.equal((await saved()).minimum_improvement, null);
  await expect(page.getByLabel("Ganho mínimo")).toHaveCount(0);
  assert.ok(await page.evaluate(() => document.documentElement.scrollWidth <= innerWidth));
  assert.equal(await page.evaluate(() => utils.prettyOperatorName("vision.best_frame")), "Melhor quadro");
  const alert = await page.evaluate(() => utils.localizePipelineAlert({
    code: "best_frame_tracking_gap", details: { reason: "too_slow", related_node_id: "track_1" },
  }));
  assert.match(alert.message, /track_1.*encerrar/);
});

test("event output requires changing detector mode or moving the step before detection", async t => {
  const page = await mount(t, "pt-BR", 320);
  const button = page.getByRole("button", { name: /Selecionar cena detectada/ });
  await page.evaluate(() => window.move(["camera.source", "vision.detect"]));
  await expect(page.getByText(/mova esta etapa para antes do detector/)).toBeVisible();
  await expect(button).toHaveCount(0);
  await page.evaluate(() => window.move(["camera.source", "vision.detect"], "events"));
  await expect(page.getByText(/annotate ou filter/)).toBeVisible();
  await expect(button).toHaveCount(0);
  await page.evaluate(() => window.move(["camera.source", "vision.detect"], "filter"));
  await expect(button).toBeVisible();
  assert.deepEqual(await page.evaluate(() => window.config), { input_artifact_name: "masked" });
});

test("topology suggestions follow the primary data path without exposing other settings", async t => {
  const page = await mount(t, "en", 1024);
  const scene = page.getByRole("button", { name: /Select a detected scene/ });
  const topology = edges => page.evaluate(links => window.move(
    ["vision.detect", "camera.source", "vision.track", "core.filter"], "annotate", links,
  ), edges);
  await topology([[1, 0], [0, 2], [0, 3], [2, 3, "side"], [3, 4]]);
  await expect(scene).toBeVisible();
  assert.deepEqual(await page.evaluate(() => JSON.parse(JSON.stringify(window.inputPath()))), [
    { operatorId: "core.filter", capabilities: [] },
    { operatorId: "vision.detect", capabilities: ["split_stream"], emitMode: "annotate" },
    { operatorId: "camera.source", capabilities: ["source"] },
  ]);
  await topology([[1, 0], [0, 2], [0, 3], [2, 4]]);
  await expect(page.getByRole("button", { name: /Choose evidence per passage/ })).toBeVisible();
  await topology([[1, 0], [0, 2], [0, 3], [3, 4], [2, 4]]);
  await expect(page.getByRole("button", { name: /Suggested here/ })).toHaveCount(0);
  await page.evaluate(() => window.move(["vision.detect", "core.lifecycle_from_boolean"], "annotate"));
  await expect(scene).toHaveCount(0);
  await page.evaluate(() => window.move(["camera.source", "vision.detect"], "unpublished-value"));
  await expect(scene).toHaveCount(0);
  assert.equal(await page.evaluate(() => window.inputPath()[0].emitMode), undefined);
});

test("age defaults follow explicit profile changes while saved and custom limits are preserved", async t => {
  const page = await mount(t, "en", 1024);
  const goal = page.getByLabel("Goal");
  const age = page.getByLabel("Maximum frame age (ms)");
  await expect(age).toHaveValue("400");
  await page.evaluate(() => window.restore({ strategy: "visual", maximum_age_ms: 1500 }));
  await expect(age).toHaveValue("1500");
  await age.fill("625");
  await goal.selectOption("detections");
  await expect(age).toHaveValue("625");
  await age.fill("1500");
  await goal.selectOption("visual");
  assert.equal(await page.evaluate(() => window.config.maximum_age_ms), 400);
  await expect(age).toHaveValue("400");
});

test("weights, thresholds and alert variants stay bound to the current profile", async t => {
  const page = await mount(t, "en", 1100);
  for (const label of ["Sharpness", "Stability", "Exposure"]) await page.getByLabel(label).fill("0");
  await expect(page.getByRole("alert")).toContainText("above zero");
  await page.getByRole("button", { name: "Reset weights" }).click();
  await expect(page.getByLabel("Sharpness")).toHaveValue("50");
  await page.locator(".pipelinesTelemetryFieldButton").click();
  assert.equal(await page.evaluate(() => window.field.metricId), "best_frame.age_ms");
  await page.getByLabel("Goal").selectOption("passage");
  await expect(page.getByLabel("Detection confidence")).toHaveValue("15");
  await expect(page.getByLabel("Stability")).toHaveCount(0);
  await page.getByLabel("Minimum score gain").fill("0");
  assert.equal(await page.evaluate(() => window.config.minimum_improvement), 0);
  const result = await page.evaluate(() => utils.localizePipelineAlert({
    code: "best_frame_evidence_path", details: { reason: "confidence", related_node_id: "notify_2" },
  }));
  assert.match(result.message, /notify_2.*confidence/);
  assert.match(result.suggestion, /Latest saved input image/);
  await expect(page.locator("body")).not.toContainText("ext.vision.");
});

test("a sparse passage config loads object defaults and survives saving and reopening", async t => {
  const page = await mount(t, "pt-BR", 390);
  await page.evaluate(() => window.restore({ strategy: "passage" }));
  await expect(page.getByLabel("Ganho mínimo")).toHaveValue("0.05");
  await expect(page.getByLabel("Máximo de quadros por segundo")).toHaveCount(0);
  await expect(page.getByLabel("Nitidez")).toHaveValue("35");
  await page.getByLabel("Nome da imagem de entrada").fill("sujeito");
  await page.getByLabel("Ganho mínimo").fill("0.22");
  await page.getByLabel("Nitidez").fill("40");
  const saved = await page.evaluate(() => JSON.parse(JSON.stringify(window.config)));
  assert.equal(saved.weights.sharpness, .4);
  assert.equal(saved.weights.stability, undefined);
  assert.equal(saved.minimum_improvement, .22);
  assert.equal(saved.input_artifact_name, "sujeito");
  await page.evaluate(() => window.restore({ strategy: "visual" }));
  await expect(page.getByLabel("Nitidez")).toHaveValue("50");
  await page.evaluate(snapshot => window.restore(snapshot), saved);
  await expect(page.getByLabel("Nome da imagem de entrada")).toHaveValue("sujeito");
  await expect(page.getByLabel("Ganho mínimo")).toHaveValue("0.22");
  await expect(page.getByLabel("Nitidez")).toHaveValue("40");
});
