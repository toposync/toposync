const { test } = require("node:test");
const assert = require("node:assert/strict");
const fs = require("node:fs");
const path = require("node:path");
const ts = require("typescript");
const { chromium } = require("playwright");

const sources = {};
for (const file of [
  "constants.ts", "settings/CameraFlowsSection.tsx", "settings/CameraObservationPresetModal.tsx",
  "settings/cameraFlowRecipes.ts", "settings/useRecipeProcessing.tsx", "settings/DetectionModelPreparation.tsx", "settings/VisionModelConsentModal.tsx", "settings/detectorTranslations.ts",
  "settings/useDetectionModelStatus.ts", "settings/visionModelCatalog.ts", "ui/SubModal.tsx", "api/camerasApi.ts", "parsing.ts",
  "translations.ts", "live/livePanoramaTranslations.ts", "settings/sourcePanoramaTranslations.ts",
  "settings/catActivityTranslations.ts", "settings/audioTranslations.ts", "settings/onvifTranslations.ts",
  "settings/cameraVideoTranslations.ts", "settings/CameraPipelinePresetModal.tsx",
]) {
  sources[path.parse(file).name] = ts.transpileModule(fs.readFileSync(path.join(__dirname, "../src", file), "utf8"), {
    compilerOptions: { jsx: ts.JsxEmit.React, esModuleInterop: true, module: ts.ModuleKind.CommonJS, target: ts.ScriptTarget.ES2022 },
  }).outputText;
}
sources["plugin-api"] = fs.readFileSync(path.join(__dirname, "../../../../frontend/packages/plugin-api/basePath.js"), "utf8");

async function fixture(context) {
  const browser = await chromium.launch();
  context.after(() => browser.close());
  const page = await browser.newPage({ viewport: { width: 390, height: 780 } });
  page.setDefaultTimeout(6000);
  const model = {
    model_id: "rfdetr_det_medium", display_name: "RF-DETR Medium", availability: "manifest_only",
    local_build_supported: true, license: { weights_license: "Apache 2.0" },
    local_build_source_label: "https://example.test/detector?token=private", download_size_bytes: 12_000_000,
  };
  const requests = [];
  const reads = [];
  let status = 200;
  let reportedServer;
  await page.route("http://detector.test/**", route => {
    if (route.request().isNavigationRequest()) return route.fulfill({ contentType: "text/html", body: '<div id="root"></div>' });
    const request = route.request();
    if (request.method() === "GET") reads.push(new URL(request.url()));
    requests.push({ path: new URL(request.url()).pathname, body: request.postDataJSON(), method: request.method() });
    if (request.method() === "POST" && request.url().endsWith("/pipelines/presets")) {
      return route.fulfill({ json: { pipeline_name: "garage_flow" } });
    }
    if (request.method() === "POST") {
      model.install_job = { status: "downloading", progress_pct: 37 };
      return route.fulfill({ json: { ok: true } });
    }
    return route.fulfill({ status, json: { ok: true, status: { id: reportedServer, vision: { task_catalogs: { detection: { items: [model] } } } } } });
  });
  await page.goto("http://detector.test/");
  for (const name of ["react", "react-dom"]) {
    await page.addScriptTag({ path: path.join(path.dirname(require.resolve(name)), `umd/${name}.development.js`) });
  }
  await page.evaluate(sources => {
    window.__TOPOSYNC_PUBLIC_BASE_PATH__ = "/ingress";
    const cache = { react: React, "react-dom": ReactDOM, CameraOnvifRecipeOptimization: { CameraOnvifRecipeOptimization: () => null } };
    function load(file) {
      const name = file.split("/").at(-1);
      if (cache[name]) return cache[name];
      const module = { exports: {} };
      new Function("require", "module", "exports", sources[name])(load, module, module.exports);
      return cache[name] = module.exports;
    }
    let setLocale;
    const i18n = {
      useI18n() {
        const [locale, change] = React.useState("pt-BR");
        setLocale = change;
        const messages = {
          ...load("translations").camerasTranslations[locale],
          ...load("detectorTranslations").detectorTranslations[locale],
          "core.actions.cancel": locale === "pt-BR" ? "Cancelar" : "Cancel",
          "core.actions.close": locale === "pt-BR" ? "Fechar" : "Close",
        };
        const t = (key, values = {}, fallback) => (messages[key] || fallback || key).replace(/{{(\w+)}}/g, (_, key) => values[key]);
        return { t, locale };
      },
    };
    const render = load("DetectionModelPreparation").createAutomaticPreparation(i18n);
    window.language = locale => setLocale(locale);
    const root = ReactDOM.createRoot(document.getElementById("root"));
    window.showRecipe = () => root.render(React.createElement(load("CameraPipelinePresetModal").CameraPipelinePresetModal, {
      open: true, preset: "people_simple", activeSourceId: "main", mappedCompositions: [], processingServers: [], i18n,
      camera: { id: "camera", sources: [{ id: "main", name: "Main", enabled: true, kind: "video", origin: {} }] },
    }));
    window.showFlowCatalog = (overrides = {}) => {
      const camera = {
        id: "garage", name: "Garagem", control: { type: "manual" },
        sources: [
          { id: "main", name: "Main", enabled: true, kind: "video", origin: { has_ptz: true } },
          { id: "low", name: "Low", enabled: true, kind: "video", origin: {} },
        ],
      };
      root.render(React.createElement(load("CameraFlowsSection").CameraFlowsSection, {
        camera, cameras: [camera], i18n, ui: {}, activeSourceId: "low", persisted: true,
        processingServers: [], cameraPipelines: { camera_id: camera.id, pipelines: [] },
        cameraContexts: { camera_id: camera.id, compositions: [] },
        onReload: () => { window.flowReloads = (window.flowReloads || 0) + 1; },
        onOpenSection: section => { window.correction = section; root.render(null); },
        ...overrides,
      }));
    };
    window.refreshes = 0;
    window.show = changes => root.render(render({
      issue: { operator: "vision.detect", code: "vision_model_artifact_missing", severity: "error",
        processing_server_id: "local", model_id: "rfdetr_det_medium", ...changes },
      onRefresh: () => window.refreshes++,
    }));
  }, sources);
  return {
    page, model, requests, reads, setStatus: value => { status = value; }, setServer: value => { reportedServer = value; },
    show: (changes = {}) => page.evaluate(issue => window.show(issue), changes),
    posts: () => requests.filter(request => request.method === "POST"),
  };
}

test("preparation requires consent and rechecks the exact detector before starting once", async context => {
  const { page, posts, model, show, reads, requests } = await fixture(context);
  await show();
  const start = page.getByRole("button", { name: "Preparar detecção neste computador" });
  await start.click();
  const dialog = page.getByRole("dialog");
  assert.match(await dialog.innerText(), /Apache 2.0/);
  assert.match(await dialog.innerText(), /12 MB/);
  assert.doesNotMatch(await dialog.innerText(), /private/);
  const confirm = dialog.getByRole("button", { name: /Baixar e preparar/ });
  assert.equal(await confirm.isDisabled(), true);
  await dialog.getByRole("button", { name: "Cancelar" }).click();
  assert.equal(posts().length, 0);
  await start.click();
  await dialog.getByRole("checkbox").check();
  await confirm.evaluate(button => { button.click(); button.click(); });
  await page.getByText(/Preparando o detector.*37%/).waitFor();
  assert.deepEqual(requests.slice(0, 4).map(request => request.method), ["GET", "GET", "POST", "GET"]);
  for (const url of reads) {
    assert.equal(url.pathname, "/ingress/api/processing-servers/local/status");
    assert.equal(url.searchParams.get("preparation_model"), model.model_id);
  }
  assert.deepEqual(posts(), [{
    path: "/ingress/api/processing-servers/local/vision/models/rfdetr_det_medium/install",
    body: { mode: "local_build", acknowledge_upstream_terms: true }, method: "POST",
  }]);
  Object.assign(model, { availability: "available", artifact_exists: true, install_job: { status: "completed" } });
  await page.waitForFunction(() => window.refreshes === 1);
  await show();
  assert.equal(await page.evaluate(() => window.refreshes), 1);
  assert.equal(posts().length, 1);
});

test("unknown model, disconnection, unsupported machine and another computer never fall back to the local default", async context => {
  const { page, posts, requests, model, show, setStatus } = await fixture(context);
  await show({ operator: "vision.pose_estimate" });
  assert.equal(requests.length, 0);
  const issue = { processing_server_id: "server-2", model_id: "other", code: "vision_model_unresolved" };
  await show(issue);
  await page.getByText(/Não encontramos o detector/).waitFor();
  setStatus(502);
  const refresh = page.getByRole("button", { name: "Verificar novamente" });
  await refresh.click();
  await page.getByText(/Não foi possível verificar/).waitFor();
  setStatus(200);
  Object.assign(model, { model_id: "other", local_build_supported: false });
  await refresh.click();
  await page.getByText(/não consegue preparar/).waitFor();
  Object.assign(model, { local_build_supported: true, install_job: { status: "failed", error: "No space left on /private/path" } });
  await refresh.click();
  await page.getByText(/Falta espaço/).waitFor();
  assert.doesNotMatch(await page.locator("body").innerText(), /private/);
  await page.getByRole("button", { name: "Tentar novamente" }).click();
  await page.getByRole("checkbox").check();
  model.install_job = { status: "installing" };
  await page.getByRole("button", { name: /Baixar e preparar/ }).click();
  await page.getByText(/Preparando o detector/).waitFor();
  assert.doesNotMatch(await page.locator("body").innerText(), /%/);
  assert.equal(posts().length, 0);
  assert.ok(requests.every(request => request.path === "/ingress/api/processing-servers/server-2/status"));
});

test("reopening while preparation is running or complete only reads status", async context => {
  const { page, model, posts, show } = await fixture(context);
  model.install_job = { status: "queued" };
  await show();
  await page.getByText(/Preparando o detector/).waitFor();
  assert.equal(await page.getByRole("button").count(), 0);
  await show({ code: "another_issue" });
  await page.getByText(/Preparando o detector/).waitFor({ state: "detached" });
  Object.assign(model, { availability: "available", artifact_exists: true, install_job: null });
  await show();
  await page.waitForFunction(() => window.refreshes === 1);
  assert.equal(posts().length, 0);
});

test("a changed license or wrong server invalidates consent before sending an installation", async context => {
  const { page, model, posts, show, setServer } = await fixture(context);
  await page.setViewportSize({ width: 1440, height: 1000 });
  await show();
  await page.getByRole("button", { name: "Preparar detecção neste computador" }).click();
  const checkbox = page.getByRole("checkbox");
  await checkbox.check();
  model.license.weights_license = "Different license";
  await page.getByRole("button", { name: /Baixar e preparar/ }).click();
  await page.getByText(/Os dados do detector mudaram/).waitFor();
  assert.equal(await checkbox.isChecked(), false);
  setServer("another-computer");
  await page.getByRole("button", { name: "Cancelar" }).click();
  await page.getByText(/Não foi possível verificar/).waitFor();
  assert.equal(posts().length, 0);
});

test("switching languages updates the open consent and errors without clearing choices or making requests", async context => {
  const { page, model, posts, show, requests, setStatus } = await fixture(context);
  model.download_size_bytes = 1_250_000;
  await show();
  await page.getByRole("button", { name: "Preparar detecção neste computador" }).click();
  const dialog = page.getByRole("dialog");
  await dialog.getByText("1,25 MB").waitFor();
  await dialog.getByRole("button", { name: "Fechar" }).waitFor();
  await dialog.getByRole("checkbox", { name: /Autorizo o Toposync/ }).check();
  await page.evaluate(() => window.language("en"));
  await dialog.getByText("1.25 MB").waitFor();
  await dialog.getByRole("button", { name: "Close" }).waitFor();
  assert.equal(await dialog.getByRole("checkbox", { name: /I authorize Toposync/ }).isChecked(), true);
  assert.equal(requests.length, 1);
  setStatus(403);
  await dialog.getByRole("button", { name: /Download and prepare/ }).click();
  await dialog.getByText(/You need permission/).waitFor();
  await page.evaluate(() => window.language("pt-BR"));
  await dialog.getByText(/Você precisa de permissão/).waitFor();
  assert.equal(await dialog.getByRole("checkbox").isChecked(), false);
  assert.equal(requests.length, 2);
  assert.equal(posts().length, 0);
});

test("progress and missing tools follow the selected language with no internal codes", async context => {
  const { page, model, show, posts } = await fixture(context);
  Object.assign(model, { local_build_supported: false, local_build_missing_tools: ["CMake"] });
  await show();
  await page.getByText(/instale a ferramenta CMake/).waitFor();
  model.local_build_missing_tools.push("Python");
  await page.getByRole("button", { name: "Verificar novamente" }).click();
  await page.getByText(/instale as ferramentas CMake e Python/).waitFor();
  await page.evaluate(() => window.language("en"));
  await page.getByText(/CMake and Python tools/).waitFor();
  model.install_job = { status: "installing", phase: "exporting_onnx", progress_pct: 61.25 };
  await page.getByRole("button", { name: "Check again" }).click();
  await page.getByText(/Converting the detector.*61\.25%/).waitFor();
  await page.evaluate(() => window.language("pt-BR"));
  await page.getByText(/Adaptando o detector.*61,25%/).waitFor();
  assert.doesNotMatch(await page.locator("body").innerText(), /ext\.cameras|exporting_onnx|installing|CMake/);
  assert.equal(posts().length, 0);
});

test("download units use decimal byte counts and unavailable sizes remain hidden", () => {
  const module = { exports: {} };
  new Function("module", "exports", sources.detectorTranslations)(module, module.exports);
  const { formatDetectorDownloadSize, detectorTranslations } = module.exports;
  for (const locale of ["pt-BR", "en"]) {
    for (const [bytes, label] of [[0, ""], [NaN, ""], [1, "1 byte"], [2, "2 bytes"], [1_000, "1 kB"],
      [1_000_000, "1 MB"], [1_000_000_000, "1 GB"]]) {
      assert.equal(formatDetectorDownloadSize(bytes, locale), label);
    }
  }
  const placeholders = message => (message.match(/{{\w+}}/g) || []).sort();
  for (const [key, value] of Object.entries(detectorTranslations.en)) {
    assert.deepEqual(placeholders(detectorTranslations["pt-BR"][key]), placeholders(value));
  }
});

test("the camera recipe keeps the open consent when changing languages and translates preparation errors", async context => {
  const { page, model, posts } = await fixture(context);
  model.install_job = { status: "failed", error: "No space left on /private/path" };
  await page.evaluate(() => window.showRecipe());
  const recipe = page.getByRole("dialog", { name: "Detecção simples de pessoas" });
  await recipe.getByText(/Falta espaço/).waitFor();
  await recipe.getByRole("button", { name: /Baixar e preparar/ }).click();
  await page.getByRole("dialog", { name: "Preparar detecção" }).getByRole("checkbox").check();
  await page.evaluate(() => window.language("en"));
  const dialog = page.getByRole("dialog", { name: "Prepare detection" });
  await dialog.getByRole("button", { name: "Close" }).waitFor();
  assert.equal(await dialog.getByRole("checkbox", { name: /I authorize Toposync/ }).isChecked(), true);
  await page.getByRole("dialog", { name: "Simple people detection" }).getByText(/not enough free space/).waitFor();
  assert.doesNotMatch(await page.locator("body").innerText(), /private\/path|No space left|Falta espaço/);
  assert.equal(posts().length, 0);
});

test("a missing map is explained, and returning restores the same recipe and compatible source", async context => {
  const { page, posts, model } = await fixture(context);
  Object.assign(model, { availability: "available", artifact_exists: true });
  await page.evaluate(() => window.showFlowCatalog({ cameraPipelines: null, cameraPipelinesLoading: true }));
  await page.getByRole("status").waitFor();
  assert.equal(await page.locator(".cameraPipelinePresetCard").count(), 0);
  await page.evaluate(() => window.showFlowCatalog());
  const grouped = page.getByTestId("camera-recipe-presence_area");
  await grouped.focus();
  await page.keyboard.press("Enter");
  const dialog = page.getByRole("dialog", { name: "Pessoas e pets por proximidade" });
  await dialog.getByRole("button", { name: "Abrir mapeamento" }).click();
  await page.waitForFunction(() => window.correction === "mapping");
  await page.evaluate(() => window.showFlowCatalog({ cameraContexts: {
    camera_id: "garage", compositions: [{
      id: "home", name: "Casa", areas: [],
      camera_elements: [{ has_mapping: true, mapping: { live_mapping: true, live_source_ids: ["main"] } }],
    }],
  } }));
  const create = dialog.getByTestId("create-camera-flow");
  await page.waitForFunction(() => document.querySelector('[data-testid="create-camera-flow"]:enabled'));
  assert.equal(posts().length, 0);
  const selected = dialog.locator('select[id$="-source"]');
  assert.equal(await selected.inputValue(), "main");
  await selected.selectOption("low");
  assert.equal(await create.isDisabled(), true);
  await selected.selectOption("main");
  await create.click();
  await page.waitForURL("**/ingress/settings/pipelines/garage_flow?**");
  const query = new URL(page.url()).searchParams;
  assert.equal(query.get("review"), "1");
  assert.equal(query.get("camera_id"), "garage");
  assert.equal(query.get("source_id"), "main");
  assert.equal(await page.evaluate(() => window.flowReloads), 1);
  assert.equal(posts().length, 1);
  const body = posts()[0].body;
  assert.equal(body.enabled, false);
  assert.equal(body.display_name, "Pessoas e pets por proximidade · Garagem");
  assert.equal(body.composition_id, "home");
  assert.equal(body.enable_ptz_attention, false);
});

test("an existing disabled flow stays actionable and audio setup needs no detector or automatic retention", async context => {
  const { page, requests } = await fixture(context);
  await page.evaluate(() => window.showFlowCatalog({ cameraPipelines: { camera_id: "garage", pipelines: [
    { name: "implicit__live", enabled: true }, { name: "explicit", display_name: "Entrada", enabled: false },
  ] } }));
  await page.getByRole("button", { name: "Revisar e ativar" }).waitFor();
  assert.equal(await page.locator(".cameraPipelinePresetCard").count(), 0);
  await page.getByRole("button", { name: "Criar fluxo" }).click();
  await page.getByTestId("camera-recipe-audio_anomaly").click();
  const dialog = page.getByRole("dialog", { name: "Som acima da referência" });
  assert.equal(await dialog.getByRole("checkbox").isChecked(), false);
  assert.equal(await dialog.getByTestId("create-camera-flow").isDisabled(), true);
  assert.equal(requests.length, 0);
});
