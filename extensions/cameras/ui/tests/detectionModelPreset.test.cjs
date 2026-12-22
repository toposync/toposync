const { test } = require("node:test");
const assert = require("node:assert/strict");
const fs = require("node:fs");
const path = require("node:path");
const ts = require("typescript");
const { chromium } = require("playwright");

async function mountPreset(page, observation = false) {
  await page.goto("http://preset.test/");
  for (const name of ["react", "react-dom"]) {
    await page.addScriptTag({ path: path.join(path.dirname(require.resolve(name)), `umd/${name}.development.js`) });
  }
  const files = {
    "./detectorTranslations": "settings/detectorTranslations.ts",
    "./visionModelCatalog": "settings/visionModelCatalog.ts",
    "./useDetectionModelStatus": "settings/useDetectionModelStatus.ts",
    "../api/camerasApi": "api/camerasApi.ts",
    "../parsing": "parsing.ts",
    "./useRecipeProcessing": "settings/useRecipeProcessing.tsx",
    "./DetectionModelPreparation": "settings/DetectionModelPreparation.tsx",
    "./cameraFlowRecipes": "settings/cameraFlowRecipes.ts",
    "./preset": observation ? "settings/CameraObservationPresetModal.tsx" : "settings/CameraPipelinePresetModal.tsx",
    "./categories": "settings/catActivityTranslations.ts",
  };
  const modules = {};
  for (const [name, file] of Object.entries(files)) {
    modules[name] = ts.transpileModule(fs.readFileSync(path.join(__dirname, "../src", file), "utf8"), {
      compilerOptions: { jsx: ts.JsxEmit.React, esModuleInterop: true, module: ts.ModuleKind.CommonJS, target: ts.ScriptTarget.ES2022 },
    }).outputText;
  }
  modules["@toposync/plugin-api"] = fs.readFileSync(path.join(__dirname, "../../../../frontend/packages/plugin-api/basePath.js"), "utf8");
  await page.evaluate(({sources, observation}) => {
    const cache = {
      react: React,
      "../ui/SubModal": { SubModal: ({ children }) => children },
      "./CameraOnvifRecipeOptimization": { CameraOnvifRecipeOptimization: () => null },
      "./VisionModelConsentModal": { VisionModelConsentModal: () => null },
    };
    function load(name) {
      if (cache[name]) return cache[name];
      const module = { exports: {} };
      new Function("require", "module", "exports", sources[name])(load, module, module.exports);
      return cache[name] = module.exports;
    }
    const preset = load("./preset");
    const component = observation ? preset.CameraObservationPresetModal : preset.CameraPipelinePresetModal;
    ReactDOM.createRoot(document.getElementById("root")).render(React.createElement(component, {
      open: true, preset: observation ? "area_presence" : "people_simple", activeSourceId: "hd", processingServers: [],
      mappedCompositions: observation ? [{ id: "map", camera_elements: [{ has_mapping: true }],
        areas: [{ id: "garage", name: "Garage", vertices_count: 4 }] }] : [],
      onCreated: () => {}, onClose: () => {},
      camera: { id: "camera", sources: [{ id: "hd", name: "HD", enabled: true, kind: "video", origin: {} }] },
      i18n: { useI18n: () => ({ locale: "en", t: (key, params, fallback) =>
        load("./detectorTranslations").detectorTranslations.en[key] || load("./categories").catActivityTranslations.en[key] || fallback || key }) },
    }));
  }, { sources: modules, observation });
}

test("the camera preset recovers from a gateway error without reporting an old model diagnosis", async () => {
  const browser = await chromium.launch();
  try {
    const page = await browser.newPage();
    const model = {
      model_id: "rfdetr_det_medium", display_name: "RF-DETR Medium", availability: "manifest_only",
      local_build_supported: false, local_build_reason: "python_version_unsupported",
    };
    let calls = 0;
    await page.route("http://preset.test/**", async (route) => {
      if (route.request().isNavigationRequest()) return route.fulfill({ contentType: "text/html", body: '<div id="root"></div>' });
      assert.equal(new URL(route.request().url()).pathname, "/api/processing-servers/local/status");
      calls++;
      if (calls === 2) return route.fulfill({ status: 502 });
      if (calls === 3) Object.assign(model, { availability: "available", artifact_exists: true });
      return route.fulfill({ json: { ok: true, status: { vision: { task_catalogs: { detection: { items: [model] } } } } } });
    });
    await mountPreset(page);
    const create = page.getByRole("button", { name: "Create flow" });
    await page.getByText(/not ready.*automatic preparation is unavailable/).first().waitFor();
    assert.equal(await create.isDisabled(), true);
    await page.getByRole("button", { name: "Refresh models" }).click();
    await page.getByText("Model status unavailable", { exact: true }).waitFor();
    await page.getByText(/We could not check this detector/).waitFor();
    assert.equal(await page.getByText(/not ready.*automatic preparation is unavailable/).count(), 0);
    assert.equal(await page.getByText(/Choose another ready model/).count(), 0);
    assert.equal(await create.isDisabled(), true);
    await page.waitForFunction(() => Array.from(document.querySelectorAll("button")).some(button => button.textContent === "Create flow" && !button.disabled));
    assert.equal(calls, 3);
  } finally {
    await browser.close();
  }
});

test("area selections survive detector changes and only supported categories are saved", async () => {
  const browser = await chromium.launch();
  try {
    const page = await browser.newPage({ viewport: { width: 360, height: 730 } });
    page.setDefaultTimeout(5000);
    const items = [
      { model_id: "rfdetr_det_medium", availability: "available",
        classes: { labels: ["person", "cat", "dog", "bicycle", "car", "backpack"] } },
      { model_id: "custom", availability: "available", classes: { labels: ["bicycle", "box"] } },
      { model_id: "old", availability: "available" },
    ];
    await page.route("http://preset.test/**", route => {
      const request = route.request();
      if (request.isNavigationRequest()) return route.fulfill({ contentType: "text/html", body: '<div id="root"></div>' });
      if (request.method() === "POST") return route.fulfill({ json: { pipeline_name: "presence" } });
      return route.fulfill({ json: { ok: true, status: { vision: { task_catalogs: { detection: { items } } } } } });
    });
    await mountPreset(page, true);
    const create = page.getByTestId("create-camera-flow");
    const category = name => page.getByRole("checkbox", { name });
    await category("bicycle").check();
    await page.getByLabel("Choose the area to observe").selectOption({ label: "Garage" });
    assert.equal(await create.isEnabled(), true);
    await page.locator("details > summary").first().click();
    const model = page.locator('select[id$="-model-label"]');
    await model.selectOption("old");
    await page.getByText(/did not provide a category list/).waitFor();
    assert.equal(await create.isDisabled(), true);
    await model.selectOption("custom");
    assert.equal(await create.isDisabled(), true);
    assert.equal(await category("bicycle").isChecked(), true);
    for (const name of ["person", "cat", "dog"]) {
      const unavailable = category(name + " · unavailable");
      await unavailable.click();
      assert.equal(await unavailable.count(), 0);
    }
    assert.equal(await create.isEnabled(), true);
    await category("box").check();
    const posted = page.waitForRequest(request => request.method() === "POST");
    await create.click();
    const body = (await posted).postDataJSON();
    assert.equal(body.model_id, "custom");
    assert.equal(body.enabled, false);
    assert.deepEqual(body.area_categories, ["bicycle", "box"]);
  } finally {
    await browser.close();
  }
});
