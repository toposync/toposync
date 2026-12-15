const { test } = require("node:test");
const assert = require("node:assert/strict");
const fs = require("node:fs");
const path = require("node:path");
const ts = require("typescript");
const { chromium } = require("playwright");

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
      "./preset": "settings/CameraPipelinePresetModal.tsx",
    };
    const modules = {};
    for (const [name, file] of Object.entries(files)) {
      modules[name] = ts.transpileModule(fs.readFileSync(path.join(__dirname, "../src", file), "utf8"), {
        compilerOptions: { jsx: ts.JsxEmit.React, esModuleInterop: true, module: ts.ModuleKind.CommonJS, target: ts.ScriptTarget.ES2022 },
      }).outputText;
    }
    modules["@toposync/plugin-api"] = fs.readFileSync(path.join(__dirname, "../../../../frontend/packages/plugin-api/basePath.js"), "utf8");
    await page.evaluate((sources) => {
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
      ReactDOM.createRoot(document.getElementById("root")).render(React.createElement(load("./preset").CameraPipelinePresetModal, {
        open: true, preset: "people_simple", activeSourceId: "hd", mappedCompositions: [], processingServers: [],
        camera: { id: "camera", sources: [{ id: "hd", name: "HD", enabled: true, kind: "video", origin: {} }] },
        i18n: { useI18n: () => ({ locale: "en", t: (key, params, fallback) =>
          load("./detectorTranslations").detectorTranslations.en[key] || fallback || key }) },
      }));
    }, modules);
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
