const { test } = require("node:test");
const assert = require("node:assert/strict");
const fs = require("node:fs");
const path = require("node:path");
const ts = require("typescript");
const { chromium } = require("playwright");

const sources = {};
for (const file of [
  "settings/CamerasSettingsPanel.tsx", "settings/CameraWorkspace.tsx", "settings/CameraVideoCheck.tsx", "settings/cameraVideoSetup.ts",
  "translations.ts", "live/livePanoramaTranslations.ts", "api/camerasApi.ts", "parsing.ts", "constants.ts",
  ...fs.readdirSync(path.resolve(__dirname, "../src/settings")).filter(name => name.endsWith(".ts")).map(name => "settings/" + name),
]) {
  sources[path.parse(file).name] = ts.transpileModule(fs.readFileSync(path.join(__dirname, "../src", file), "utf8"), {
    compilerOptions: { jsx: ts.JsxEmit.React, esModuleInterop: true, module: ts.ModuleKind.CommonJS, target: ts.ScriptTarget.ES2022 },
  }).outputText;
}
sources["plugin-api"] = fs.readFileSync(path.join(__dirname, "../../../../frontend/packages/plugin-api/basePath.js"), "utf8");

async function fixture(context, shared = true, initialSettings = {}) {
  const browser = await chromium.launch();
  context.after(() => browser.close());
  const page = await browser.newPage({ viewport: { width: 390, height: 780 } });
  page.setDefaultTimeout(5000);
  const writes = [];
  const errors = [];
  let running = false;
  let reconciled = false;
  page.on("pageerror", error => errors.push(error.message));
  await page.route("**/*", async route => {
    const request = route.request();
    if (request.isNavigationRequest()) return route.fulfill({ contentType: "text/html", body: '<div id="root"></div>' });
    const url = new URL(request.url());
    if (url.hostname !== "video.test" || !url.pathname.startsWith("/ingress/api/")) {
      errors.push("Unexpected request outside ingress");
      return route.abort();
    }
    const endpoint = url.pathname.slice("/ingress/api".length);
    if (request.method() !== "GET") writes.push(endpoint);
    if (endpoint === "/cameras/runtime/source-health") return route.fulfill({ json: { sources: [], shared_ingest_available: shared, can_publish_video: shared } });
    if (!shared && endpoint.startsWith("/streams/")) errors.push(endpoint);
    if (endpoint === "/cameras/onvif/discover") return route.fulfill({ json: { devices: [] } });
    if (endpoint === "/cameras/rtsp/probe") return route.fulfill({ json: { status: "unauthorized", latency_ms: 25 } });
    if (endpoint === "/cameras/onvif/inspect") return route.fulfill({ json: {
      xaddr: "https://video.test/onvif",
      profiles: [{ token: "sub", name: "Detail" }, { token: "main", name: "Wide" }],
    } });
    if (endpoint.endsWith("/snapshot")) {
      assert.equal(url.searchParams.get("source_id"), "main");
      assert.equal(url.searchParams.get("fresh"), "true");
      assert.equal(url.searchParams.get("freshness"), "decoder");
      return route.fulfill({ contentType: "image/svg+xml", body: '<svg xmlns="http://www.w3.org/2000/svg" width="160" height="90"/>' });
    }
    if (endpoint === "/streams/reconcile") reconciled = true;
    if (endpoint === "/streams/engine/start") running = true;
    if (endpoint === "/streams/engine/status") return route.fulfill({ json: { running } });
    if (endpoint === "/streams/live-views") {
      const id = await page.evaluate(() => window.saved.devices[0].id);
      const view = { owner_kind: "camera_source", camera_id: id, id: "verified", variants: [{ id: "one", camera_source_id: "main" }] };
      return route.fulfill({ json: reconciled ? [{ ...view, camera_id: "another", id: "other" }, view] : [] });
    }
    return route.fulfill({ json: [] });
  });
  await page.goto("https://video.test/ingress/settings?guided=1");
  await page.addStyleTag({ path: path.join(__dirname, "../../../../frontend/src/ui/styles.css") });
  for (const name of ["react", "react-dom"]) {
    await page.addScriptTag({ path: path.join(path.dirname(require.resolve(name)), `umd/${name}.development.js`) });
  }
  await page.evaluate(([sources, initialSettings]) => {
    window.__TOPOSYNC_PUBLIC_BASE_PATH__ = "/ingress";
    const cache = { react: React, useDetectionModelStatus: { useDetectionModelStatus: () => ({}) } };
    for (const name of ["CameraFlowsSection", "CameraSourcePanoramaSection", "CameraPipelinePresetModal", "SubModal",
      "CameraObservationPresetModal", "CameraOnvifResourcesModal", "DetectionModelPreparation"]) {
      cache[name] = { [name]: () => null, PrepareDetectionModelButton: () => null };
    }
    function load(file) {
      const name = file.split("/").at(-1);
      if (cache[name]) return cache[name];
      const module = { exports: {} };
      new Function("require", "module", "exports", sources[name])(load, module, module.exports);
      return cache[name] = module.exports;
    }
    const messages = load("translations").camerasTranslations;
    const panel = load("CamerasSettingsPanel").createCamerasSettingsPanel({
      LiveViewPlayer: ({ cameraId, sourceId, liveViewId, onFrame }) => {
        React.useEffect(() => {
          window.player = { cameraId, sourceId, liveViewId };
          window.present = (sequence, source = sourceId) => onFrame({
            cameraId, sourceId: source, width: 640, height: 480, sequence, mediaTime: sequence / 25,
            epoch: "test", presentedAt: performance.now(),
          });
          return () => { delete window.player; };
        }, [cameraId, sourceId, liveViewId, onFrame]);
        return null;
      },
    });
    window.saved = initialSettings;
    const root = ReactDOM.createRoot(document.getElementById("root"));
    function Host() {
      const [locale, setLocale] = React.useState("pt-BR");
      window.switchLanguage = setLocale;
      const t = (key, params = {}, fallback) => (messages[locale][key] || fallback || key).replace(/{{(\w+)}}/g, (_, name) => params[name]);
      const i18n = { t, useI18n: () => ({ t, locale }) };
      const [settings, setSettings] = React.useState(window.saved);
      const [saving, setSaving] = React.useState(false);
      const [revision, setRevision] = React.useState(0);
      return panel.render({
        settings, i18n, saving, saveRevision: revision, savedSettings: window.saved, dirty: settings !== window.saved,
        updateSettings: setSettings,
        discardSettings: () => setSettings(window.saved),
        saveSettings: async () => {
          setSaving(true);
          await new Promise(resolve => { window.finishSave = resolve; });
          window.saved = settings;
          setRevision(value => value + 1);
          setSaving(false);
        },
      });
    }
    root.render(React.createElement(React.StrictMode, null, React.createElement(Host)));
  }, [sources, initialSettings]);
  const button = name => page.getByRole("button", { name, exact: true });
  return { page, button, writes, errors };
}

test("camera form saves once, uses the right player over ingress and releases it after confirmation", async context => {
  const { page, button, writes, errors } = await fixture(context);
  await button("Adicionar manualmente").click();
  await button("Usar endereço do vídeo").click();
  const address = page.getByLabel("Endereço do vídeo RTSP");
  await address.fill("https://wrong.test");
  assert.equal(await button("Salvar e testar").isEnabled(), false);
  await address.fill("rtsp://user:private@video.test/main");
  assert.equal(await address.getAttribute("type"), "password");
  await button("Salvar e testar").click();
  await button("Salvando câmera…").waitFor();
  await page.waitForTimeout(250);
  assert.deepEqual(writes, []);
  await page.evaluate(() => window.finishSave());
  await button("Ativar vídeo e testar").waitFor();
  assert.equal(await page.evaluate(() => document.documentElement.scrollWidth <= innerWidth), true);
  assert.deepEqual(writes, ["/streams/reconcile"]);
  await button("Ativar vídeo e testar").click();
  await page.waitForFunction(() => window.player);
  const camera = await page.evaluate(() => window.saved.devices[0]);
  assert.equal(camera.sources.length, 1);
  assert.deepEqual(await page.evaluate(() => window.player), { cameraId: camera.id, sourceId: "main", liveViewId: "verified" });
  const confirm = button("Esta é a câmera certa");
  await page.evaluate(() => window.present(1, "sub"));
  await page.evaluate(() => window.present(2));
  assert.equal(await confirm.isEnabled(), false);
  await page.evaluate(() => window.present(3));
  await page.getByText("Ao vivo", { exact: true }).waitFor();
  await confirm.click();
  await page.waitForFunction(() => !window.player);
  await page.getByTestId("camera-overview").waitFor();
  assert.equal(await page.locator(".cameraMenuItem").count(), 5);
  assert.ok(camera.sources[0].metadata.transmit);
  assert.doesNotMatch(page.url(), /private|user:|rtsp/);
  assert.deepEqual(writes, ["/streams/reconcile", "/streams/engine/start"]);
  assert.deepEqual(errors, []);
});

test("ONVIF discovery is requested explicitly and an empty result leaves manual entry available", async context => {
  const { page, button, writes, errors } = await fixture(context);
  await button("Procurar câmeras na minha rede").waitFor();
  assert.deepEqual(writes, []);
  await button("Procurar câmeras na minha rede").click();
  await page.getByText(/Nenhuma câmera nova encontrada/).waitFor();
  await button("Adicionar manualmente").click();
  await button("Usar endereço do vídeo").click();
  await page.getByLabel("Endereço do vídeo RTSP").waitFor();
  assert.deepEqual(writes, ["/cameras/onvif/discover"]);
  assert.deepEqual(errors, []);
});

test("direct server remains direct, verifies a decoded fresh photo and does not claim live playback", async context => {
  const { page, button, writes, errors } = await fixture(context);
  await button("Adicionar manualmente").click();
  await button("Usar endereço do vídeo").click();
  await page.getByLabel("Endereço do vídeo RTSP").fill("rtsp://video.test/external");
  await page.getByRole("checkbox", { name: /Usar meu servidor/ }).check();
  await button("Salvar e testar").click();
  await page.evaluate(() => window.finishSave());
  await page.getByText(/^Foto recente/).waitFor();
  assert.equal(await page.getByText("Ao vivo", { exact: true }).count(), 0);
  assert.equal(await page.evaluate(() => window.saved.devices[0].sources[0].ingest.mode), "direct");
  await button("Esta é a câmera certa").click();
  assert.deepEqual(writes, []);
  assert.deepEqual(errors, []);
});

test("without streaming the default is direct, verifies a decoded fresh photo and does not claim live playback", async context => {
  const { page, button, writes, errors } = await fixture(context, false);
  await button("Adicionar manualmente").click();
  await button("Usar endereço do vídeo").click();
  await page.getByLabel("Endereço do vídeo RTSP").fill("rtsp://video.test/external");
  await button("Salvar e testar").click();
  await page.evaluate(() => window.finishSave());
  await page.getByText(/^Foto recente/).waitFor();
  assert.equal(await page.getByText("Ao vivo", { exact: true }).count(), 0);
  assert.equal(await page.evaluate(() => window.saved.devices[0].sources[0].ingest.mode), "direct");
  await button("Esta é a câmera certa").click();
  assert.deepEqual(writes, []);
  assert.deepEqual(errors, []);
});

test("switching ONVIF profiles requires a deliberate change to the main video before saving", async context => {
  const { page, button, writes, errors } = await fixture(context);
  await button("Adicionar manualmente").click();
  await page.getByLabel("Endereço ONVIF").fill("https://video.test/onvif");
  await button("Buscar vídeos da câmera").click();
  const selector = page.getByLabel("Vídeo para conferir");
  assert.equal(await selector.inputValue(), "main");
  const transmit = page.getByRole("checkbox", { name: /Transmitir esta fonte/ });
  assert.equal(await transmit.count(), 2);
  assert.ok(await transmit.nth(0).isChecked());
  assert.ok(await transmit.nth(1).isChecked());
  await transmit.nth(1).uncheck();
  assert.ok(await transmit.nth(0).isChecked());
  assert.equal(await transmit.nth(1).isChecked(), false);
  await selector.selectOption("sub");
  assert.equal(await button("Salvar e testar").isEnabled(), false);
  assert.match(await page.locator("body").innerText(), /Confira a imagem e o mapeamento novamente/);
  await button("Usar Detail como vídeo principal").click();
  assert.equal(await button("Salvar e testar").isEnabled(), true);
  assert.equal(await selector.inputValue(), "sub");
  assert.deepEqual(writes, ["/cameras/onvif/inspect"]);
  assert.deepEqual(errors, []);
});

test("switching language preserves the saved camera, active video and accessible instructions", async context => {
  const { page, button, writes, errors } = await fixture(context);
  await page.waitForFunction(() => window.switchLanguage);
  await page.evaluate(() => window.switchLanguage("en"));
  await button("Add manually").click();
  await button("Use video address").click();
  await page.getByLabel("Nickname").fill("Entrance");
  const address = page.getByLabel("RTSP video address");
  await address.fill("http://invalid.test");
  assert.equal(await address.getAttribute("aria-invalid"), "true");
  assert.equal(await address.getAttribute("aria-describedby"), "camera-video-address-help");
  await address.fill("rtsp://video.test/main");
  await page.getByLabel("Video username", { exact: true }).fill("sample");
  await button("Save and test").click();
  await page.evaluate(() => window.finishSave());
  await button("Enable video and test").click();
  await page.waitForFunction(() => window.player);
  await page.evaluate(() => window.present(1));
  await page.evaluate(() => window.present(2));
  await page.getByText("Live", { exact: true }).waitFor();
  const saved = await page.evaluate(() => { window.original = window.player; return window.saved; });
  assert.equal(saved.devices[0].sources[0].name, "Main");
  const confirm = button("This is the right camera");
  assert.equal(await confirm.getAttribute("aria-describedby"), "camera-video-status");
  await confirm.focus();
  await page.evaluate(() => window.switchLanguage("pt-BR"));
  await page.getByText("Ao vivo", { exact: true }).waitFor();
  assert.equal(await button("Esta é a câmera certa").evaluate(element => element === document.activeElement), true);
  assert.equal(await page.getByLabel("Usuário do vídeo", { exact: true }).inputValue(), "sample");
  assert.equal(await page.getByLabel("Apelido").inputValue(), "Entrance");
  assert.equal(await page.evaluate(() => window.player === window.original), true);
  assert.deepEqual(await page.evaluate(() => window.saved), saved);
  assert.deepEqual(writes, ["/streams/reconcile", "/streams/engine/start"]);
  assert.deepEqual(errors, []);
});

test("advanced camera diagnostics stay accessible and localized without repeating a probe", async context => {
  const { page, button, writes, errors } = await fixture(context);
  await button("Adicionar manualmente").click();
  await button("Usar endereço do vídeo").click();
  await page.getByLabel("Endereço do vídeo RTSP").fill("rtsp://video.test/main");
  await page.evaluate(() => { history.pushState(null, "", "?section=sources"); window.dispatchEvent(new PopStateEvent("popstate")); });
  await page.getByLabel("Nome da fonte", { exact: true }).fill("Entrada");
  await button("Testar RTSP").click();
  await page.getByText(/A câmera recusou o acesso/).waitFor();
  await page.evaluate(() => window.switchLanguage("en"));
  await page.getByText(/Camera access denied/).waitFor();
  await page.getByLabel("Stream this source", { exact: true }).waitFor();
  assert.equal(await page.getByLabel("Source name", { exact: true }).inputValue(), "Entrada");
  assert.doesNotMatch(await page.locator(".cameraSourceDetails").innerText(), /ext\.cameras\.|\{\{|unauthorized|padrão/);
  assert.deepEqual(writes, ["/cameras/rtsp/probe"]);
  assert.deepEqual(errors, []);
});

test("pasting a video address recognizes the source, clears old credentials and keeps the entered name", async context => {
  const { page, button, writes, errors } = await fixture(context);
  await button("Adicionar manualmente").click();
  await page.locator("#camera-name").fill("Entrada");
  await page.locator("#camera-onvif-username").fill("first-user");
  await page.locator("#camera-onvif-password").fill("first-secret");
  page.once("dialog", dialog => dialog.accept());
  await page.locator("#camera-onvif-address").fill("rtsps://video.test/main");
  await page.locator("#camera-video-address").waitFor();
  assert.equal(await page.locator("#camera-name").inputValue(), "Entrada");
  assert.equal(await page.locator("#camera-video-username").inputValue(), "");
  assert.equal(await page.locator("#camera-video-password").inputValue(), "");
  assert.doesNotMatch(page.url(), /first-user|first-secret|rtsps/);
  assert.deepEqual(writes, []);
  assert.deepEqual(errors, []);
});

test("the browser back button keeps the unsaved camera until the operator discards it", async context => {
  const { page, button, writes, errors } = await fixture(context);
  await button("Adicionar manualmente").click();
  await page.locator("#camera-name").fill("Keep this name");
  page.once("dialog", dialog => dialog.dismiss());
  await page.goBack();
  assert.equal(await page.locator("#camera-name").inputValue(), "Keep this name");
  page.once("dialog", dialog => dialog.accept());
  await page.goBack();
  await page.getByTestId("camera-manual").waitFor();
  await page.getByTestId("camera-manual").click();
  assert.notEqual(await page.locator("#camera-name").inputValue(), "Keep this name");
  assert.deepEqual(writes, []);
  assert.deepEqual(errors, []);
});

test("an integration-only source has no RTSP, capture or publication controls and can receive a separate video later", async context => {
  const { page, button, writes, errors } = await fixture(context, true, { devices: [{
    id: "entrance", name: "Entrada", enabled: true, control: { type: "none" },
    sources: [{ id: "events", kind: "data", name: "Objetos", enabled: true, origin: { type: "data" }, ingest: { mode: "direct" } }],
  }] });
  await page.waitForFunction(() => window.saved?.devices?.length === 1);
  await page.evaluate(() => {
    history.pushState(null, "", "?camera_id=entrance&source_id=events&section=sources");
    window.dispatchEvent(new PopStateEvent("popstate"));
  });
  await page.getByText(/Esta fonte recebe observações/).waitFor();
  assert.equal(await page.locator("#camera-source-origin,#camera-video-address,#camera-source-role").count(), 0);
  assert.equal(await page.getByTestId("camera-video-check").count(), 0);
  assert.equal(await button("Testar RTSP").count(), 0);
  assert.equal(await button("Tornar padrão").count(), 0);
  assert.equal(await page.getByText("Transmitir esta fonte").count(), 0);
  await button("Adicionar fonte de vídeo").click();
  await page.locator("#camera-video-address").waitFor();
  assert.equal(await page.locator("#camera-video-address").inputValue(), "");
  assert.equal(await page.locator(".settingsSourceList .settingsSourceItem").count(), 2);
  assert.deepEqual(writes, []);
  assert.deepEqual(errors, []);
});
