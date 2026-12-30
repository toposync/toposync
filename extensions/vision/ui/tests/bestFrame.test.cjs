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
    window.utils = load("/frontend/src/ui/screens/pipelines/utils");
    i18n.registerTranslations(bestFrameTranslations);
    i18n.setLocale(locale);
    function Editor() {
      const [config, editConfig] = React.useState({ input_artifact_name: "masked" });
      const [upstreamOperators, move] = React.useState(["camera.source"]);
      window.move = move;
      window.restore = editConfig;
      window.config = config;
      const panel = { config, editConfig, i18n, editors: {}, upstreamOperators, showAdvanced: true, openTelemetry: field => { window.field = field; } };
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
  await page.evaluate(() => window.move(["camera.source", "vision.detect"]));
  await expect(page.getByRole("button", { name: /Selecionar cena detectada/ })).toBeVisible();
  assert.ok(await page.evaluate(() => document.documentElement.scrollWidth <= innerWidth));
  assert.deepEqual(await saved(), before);
  await page.getByRole("button", { name: /Selecionar cena detectada/ }).click();
  assert.equal((await saved()).target_fps, 2);
  assert.equal((await saved()).emit_first, false);
  assert.equal((await saved()).region, "auto");
  await page.evaluate(() => window.move(["camera.source", "vision.detect", "vision.track"]));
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
