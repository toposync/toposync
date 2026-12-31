const { test } = require("node:test");
const assert = require("node:assert/strict");
const fs = require("node:fs");
const path = require("node:path");
const ts = require("typescript");
const { chromium } = require("playwright");

const sources = {};
for (const file of [
  "settings/CameraFlowsSection.tsx", "settings/ProviderRecipeModal.tsx", "settings/cameraFlowRecipes.ts",
  "pipelines/CameraProviderPanel.tsx", "api/camerasApi.ts", "constants.ts",
]) {
  sources[path.parse(file).name] = ts.transpileModule(fs.readFileSync(path.resolve(__dirname, "../src", file), "utf8"), {
    compilerOptions: { jsx: ts.JsxEmit.React, esModuleInterop: true, module: ts.ModuleKind.CommonJS, target: ts.ScriptTarget.ES2022 },
  }).outputText;
}
sources["plugin-api"] = fs.readFileSync(path.resolve(__dirname, "../../../../frontend/packages/plugin-api/basePath.js"), "utf8");

test("data sources offer only remote tracking, require a capable provider and return to review over ingress", async context => {
  const browser = await chromium.launch();
  context.after(() => browser.close());
  const page = await browser.newPage({ viewport: { width: 390, height: 844 } });
  page.setDefaultTimeout(3000);
  const requests = [];
  await page.route("**/*", route => {
    const request = route.request();
    if (request.isNavigationRequest()) return route.fulfill({ contentType: "text/html", body: '<div id="root"></div>' });
    const endpoint = new URL(request.url()).pathname;
    requests.push([request.method(), endpoint, request.postDataJSON()]);
    if (endpoint === "/ingress/api/cameras/providers") return route.fulfill({ json: { providers: [
      { id: "events", name: "Events", capabilities: ["read_signal"] },
      { id: "tracker", name: "Tracker", capabilities: ["subscribe_objects", "recording_reference"] },
    ] } });
    if (endpoint === "/ingress/api/cameras/cameras/porch/pipelines/presets") return route.fulfill({ json: { pipeline_name: "flow one" } });
    return route.abort();
  });
  await page.goto("https://camera.test/ingress/settings");
  for (const name of ["react", "react-dom"]) {
    await page.addScriptTag({ path: path.join(path.dirname(require.resolve(name)), "umd", name + ".development.js") });
  }
  await page.evaluate(sources => {
    window.__TOPOSYNC_PUBLIC_BASE_PATH__ = "/ingress";
    const cache = {
      react: React, ManualPanel: {}, PipelinesNumberInput: {}, CameraObservationPresetModal: {},
      CameraPipelinePresetModal: {}, SubModal: { SubModal: ({ children }) => children }, parsing: {},
      useRecipeProcessing: { useRecipeProcessing: enabled => {
        if (enabled) throw new Error("Provider tracking must not inspect the local detector");
        return {};
      } },
    };
    function load(file) {
      const name = file.split("/").at(-1);
      if (cache[name]) return cache[name];
      const module = { exports: {} };
      new Function("require", "module", "exports", sources[name])(load, module, module.exports);
      return cache[name] = module.exports;
    }
    const { CameraFlowsSection } = load("CameraFlowsSection");
    const camera = { id: "porch", name: "Varanda", control: { type: "none" }, sources: [
      { id: "data", name: "Dados", kind: "data", enabled: true },
    ] };
    ReactDOM.createRoot(document.querySelector("#root")).render(React.createElement(CameraFlowsSection, {
      camera, cameras: [camera], processingServers: [], activeSourceId: "data", persisted: true,
      cameraPipelines: { camera_id: "porch", pipelines: [] }, onReload: () => {},
      cameraContexts: { camera_id: "porch", compositions: [{ id: "room", name: "Sala",
        camera_elements: [{ has_mapping: true, mapping: { source_id: "data", live_mapping: true } }] }] },
      i18n: { useI18n: () => ({ locale: "pt-BR", t: key => key }) },
    }));
  }, sources);
  await page.getByTestId("camera-recipe-external_objects").click();
  assert.equal(await page.getByTestId("camera-recipe-event_detection").count(), 0);
  const create = page.getByRole("button", { name: "Criar e revisar" });
  assert.equal(await create.isEnabled(), false);
  await page.getByLabel("Origem dos dados").selectOption("tracker");
  assert.equal(await page.locator('option[value="events"]').count(), 0);
  await page.getByLabel("Classes separadas por vírgula").fill("person, cat, dog, cat");
  await page.getByLabel("Mapeamento").selectOption("room");
  await page.getByLabel("Vincular gravação").check();
  await create.click();
  await page.waitForURL("**/ingress/settings/pipelines/flow%20one?**");
  const query = new URL(page.url()).searchParams;
  assert.equal(query.get("review"), "1");
  assert.equal(query.get("camera_id"), "porch");
  assert.equal(query.get("source_id"), "data");
  assert.equal(requests.length, 2);
  const [method, endpoint, body] = requests[1];
  assert.equal(method, "POST");
  assert.equal(endpoint, "/ingress/api/cameras/cameras/porch/pipelines/presets");
  assert.equal(body.provider_id, "tracker");
  assert.equal(body.preset, "external_objects");
  assert.equal(body.enabled, false);
  assert.equal(body.composition_id, "room");
  assert.equal(body.recording_reference, true);
  assert.equal(body.model_id, undefined);
  assert.deepEqual(body.classes, ["person", "cat", "dog"]);
});
