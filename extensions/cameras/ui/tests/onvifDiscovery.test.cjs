const { test } = require("node:test");
const assert = require("node:assert/strict");
const fs = require("node:fs");
const path = require("node:path");
const typescript = require("typescript");
const { chromium, expect } = require("@playwright/test");

const modules = {
  "plugin-api": fs.readFileSync(path.resolve(__dirname, "../../../../frontend/packages/plugin-api/basePath.js"), "utf8"),
};
for (const file of [
  "settings/CamerasSettingsPanel.tsx", "settings/CameraWorkspace.tsx", "settings/CameraVideoCheck.tsx", "api/camerasApi.ts", "parsing.ts", "constants.ts",
  "translations.ts", "live/livePanoramaTranslations.ts",
  ...fs.readdirSync(path.resolve(__dirname, "../src/settings"))
    .filter(name => name.endsWith(".ts")).map(name => "settings/" + name),
]) {
  modules[path.parse(file).name] = typescript.transpileModule(fs.readFileSync(path.resolve(__dirname, "../src", file), "utf8"), {
    compilerOptions: { module: typescript.ModuleKind.CommonJS, target: typescript.ScriptTarget.ES2022, jsx: typescript.JsxEmit.React, esModuleInterop: true },
  }).outputText;
}

async function mount(context, locale) {
  const browser = await chromium.launch();
  context.after(() => browser.close());
  const page = await browser.newPage({ viewport: { width: 390, height: 780 } });
  page.setDefaultTimeout(5000);
  const requests = [];
  const errors = [];
  page.on("pageerror", error => errors.push(error.message));
  await page.route("**/*", route => {
    const request = route.request();
    if (request.isNavigationRequest()) return route.fulfill({ contentType: "text/html", body: '<div id="root"></div>' });
    if (request.method() === "GET") return route.fulfill({ json: {} });
    requests.push(route);
  });
  await page.goto("http://camera.test/ingress/settings");
  for (const name of ["react", "react-dom"]) {
    await page.addScriptTag({ path: path.join(path.dirname(require.resolve(name)), "umd", name + ".development.js") });
  }
  await page.evaluate(({ locale, modules }) => {
    window.__TOPOSYNC_PUBLIC_BASE_PATH__ = "/ingress";
    const cache = { react: React };
    for (const name of ["SubModal", "VisionModelConsentModal", "CameraFlowsSection", "CameraSourcePanoramaSection",
      "CameraPipelinePresetModal", "CameraObservationPresetModal", "CameraOnvifResourcesModal"]) {
      cache[name] = { [name]: () => null };
    }
    function load(path) {
      const name = path.split("/").pop();
      if (cache[name]) return cache[name];
      const module = { exports: {} };
      new Function("require", "module", "exports", modules[name])(load, module, module.exports);
      return cache[name] = module.exports;
    }
    const translations = load("translations").camerasTranslations;
    const panel = load("CamerasSettingsPanel").createCamerasSettingsPanel({});
    function Host() {
      const [language, changeLanguage] = React.useState(locale);
      window.switchLanguage = changeLanguage;
      const t = (key, params = {}, fallback) => (translations[language][key] || fallback || key).replace(/{{(\w+)}}/g, (_, token) => params[token]);
      const i18n = { t, useI18n: () => ({ locale: language, t }) };
      const [settings, setSettings] = React.useState({});
      window.discard = () => setSettings({});
      return panel.render({
        i18n, settings, updateSettings: patch => { window.settings = patch; setSettings(patch); },
      });
    }
    ReactDOM.createRoot(document.getElementById("root")).render(React.createElement(Host));
  }, { locale, modules });

  const button = name => page.getByRole("button", { name });
  const scan = button(/Scan network|Find cameras on my network|Procurar .*rede/);
  await expect(scan).toBeEnabled();
  assert.equal(requests.length, 0);
  let clicks = 0;
  async function start() {
    await scan.click();
    await expect.poll(() => requests.length).toBe(++clicks);
    const route = requests[clicks - 1];
    assert.equal(route.request().method(), "POST");
    assert.equal(route.request().url(), "http://camera.test/ingress/api/cameras/onvif/discover");
    assert.deepEqual(route.request().postDataJSON(), { timeout_ms: 6400, max_rounds: 4, force: true, exclude_known: true });
    return async (response, status = 200, cancelled = false) => {
      await route.fulfill({ status, json: { devices: [], ...response } });
      if (!cancelled) await expect(scan).toBeEnabled();
      assert.equal(requests.length, clicks);
      assert.deepEqual(errors, []);
    };
  }
  return { page, button, start, requests, errors };
}

// Model a response already in flight when the browser receives the abort.
// The panel must cancel the request and ignore even a delivered response.
async function deliverCancelledRequests(page) {
  await page.evaluate(() => {
    const fetch = window.fetch.bind(window);
    window.discoveries = [];
    window.fetch = async (url, init) => {
      if (!String(url).includes("/onvif/")) return fetch(url, init);
      const entry = { cancelled: false, received: false };
      window.discoveries.push(entry);
      init.signal?.addEventListener("abort", () => { entry.cancelled = true; });
      const response = await fetch(url, { ...init, signal: undefined });
      const reader = response.ok ? "json" : "text";
      const read = response[reader].bind(response);
      response[reader] = async () => {
        const result = await read();
        entry.received = true;
        return result;
      };
      return response;
    };
  });
  return async index => {
    await page.waitForFunction(i => window.discoveries[i]?.received, index);
    await page.evaluate(() => new Promise(resolve => requestAnimationFrame(() => requestAnimationFrame(resolve))));
    assert.equal(await page.evaluate(i => window.discoveries[i].cancelled, index), true);
  };
}

test("ONVIF discovery waits for local access, keeps partial results and clears stale suggestions", async context => {
  const { page, button, start } = await mount(context, "pt-BR");
  const finish = await start();
  await expect(button("Procurando…")).toBeDisabled();
  await expect(page.getByRole("status")).toContainText("rede local");
  await expect(button(/Adicionar manual|Já tenho o endereço do vídeo/)).toBeEnabled();
  await finish({ discovery_issue: "partial", devices: [{ device_id: "1", name: "Pátio", xaddr: "http://camera.test/onvif" }] });
  await expect(button(/Pátio/)).toBeEnabled();
  await expect(page.getByRole("status")).toContainText("parcial");
  assert.equal(await page.evaluate(() => window.settings), undefined);
  const retry = await start();
  await expect(button(/Pátio/)).toHaveCount(0);
  await expect(page.getByRole("status")).not.toContainText("parcial");
  await retry({ discovery_issue: "access_denied" });
  await expect(page.getByRole("status")).toContainText("permissão");
  await expect(page.getByText(/Nenhuma câmera nova/)).toHaveCount(0);
  const accepted = await start();
  await expect(page.getByText(/permissão/)).toHaveCount(0);
  await accepted({ only_known: false });
  await expect(page.getByRole("status")).toContainText("Se acabou de permitir");
  await button(/Adicionar manual|Já tenho o endereço do vídeo/).click();
  assert.ok(await page.evaluate(() => window.settings));
});

test("a scan keeps manual controls in place and distinguishes cameras with the same name", async context => {
  const { page, button, start } = await mount(context, "pt-BR");
  const manual = button("Adicionar manualmente");
  const position = await manual.boundingBox();
  const finish = await start();
  await expect(button("Procurando…")).toBeDisabled();
  assert.deepEqual(await manual.boundingBox(), position);
  await finish({ devices: [
    { name: "IPC", hardware: "Modelo A", device_id: "one", xaddr: "http://one.test/onvif" },
    { name: "IPC", hardware: "Modelo B", device_id: "two", xaddr: "http://two.test/onvif" },
    { name: "Modelo C", hardware: "Modelo C", device_id: "three", xaddr: "http://three.test/onvif" },
  ] });
  await expect(page.getByText(/compare o endereço/)).toBeVisible();
  await expect(page.locator(".settingsListTitle")).toHaveText([
    "IPC · Modelo A · Adicionar", "IPC · Modelo B · Adicionar", "Modelo C · Adicionar",
  ]);
  await button(/Modelo B/).click();
  await expect(page.locator("#camera-onvif-address")).toHaveValue("http://two.test/onvif");
  await expect(page.locator("#camera-onvif-password")).toHaveValue("");
});

test("ONVIF discovery distinguishes known cameras, silence, local failures and account errors", async context => {
  const { page, start } = await mount(context, "en");
  const status = page.getByRole("status");
  await (await start())({ only_known: true });
  await expect(status).toContainText("already");
  await (await start())({});
  await expect(status).toHaveText("No new cameras found.");
  await (await start())({ discovery_issue: "partial", only_known: false });
  await expect(status).toContainText("partial");
  await expect(status).toContainText("No new cameras");
  for (const [issue, expected] of [["network_error", "connection"], ["no_targets", "targets"]]) {
    await (await start())({ discovery_issue: issue });
    await expect(status).toContainText(expected);
    await expect(page.getByText(/No new cameras/)).toHaveCount(0);
  }
  await (await start())({ detail: "forbidden" }, 403);
  await expect(status).toContainText("account");
  await expect(status).not.toContainText("local network");
});

test("choosing manual entry cancels pending discovery without reviving stale suggestions", async context => {
  const { page, button, start, errors } = await mount(context, "pt-BR");
  const cancelled = await deliverCancelledRequests(page);
  const finish = await start();
  await button("Adicionar manualmente").click();
  await button("Usar endereço do vídeo").click();
  const address = page.getByLabel("Endereço do vídeo RTSP");
  await address.fill("rtsp://manual.test/main");
  await expect(button("Procurar câmeras na minha rede")).toHaveCount(0);
  await finish({ devices: [{ device_id: "late", name: "Atrasada", xaddr: "http://late.test/onvif" }] }, 200, true);
  await cancelled(0);
  await expect(button(/Atrasada/)).toHaveCount(0);
  await expect(address).toHaveValue("rtsp://manual.test/main");
  assert.equal(await page.evaluate(() => window.settings.devices.length), 1);
  assert.deepEqual(errors, []);
});

test("late profile success or error cannot replace a newer camera, its credentials or its inspection", async context => {
  const { page, button, start, requests, errors } = await mount(context, "pt-BR");
  const cancelled = await deliverCancelledRequests(page);
  const first = "http://first.test/onvif";
  const second = "http://second.test/onvif";
  await (await start())({ devices: [
    { device_id: "one", name: "Entrada", xaddr: first },
    { device_id: "two", name: "Entrada", xaddr: second },
  ] });
  const address = page.locator("#camera-onvif-address");
  const user = page.locator("#camera-onvif-username");
  const password = page.locator("#camera-onvif-password");
  const inspect = button("Buscar vídeos da câmera");
  const suggestion = host => page.locator(".settingsListItem").filter({
    has: page.locator(".settingsListMeta").filter({ hasText: host }),
  });
  await suggestion("first.test").click();
  await expect(address).toHaveValue(first);
  await user.fill("one");
  await password.fill("first-secret");
  await inspect.click();
  await expect.poll(() => requests.length).toBe(2);
  assert.equal(requests[1].request().postDataJSON().xaddr, first);
  // Reopen the search in history before the first request has finished.
  await page.evaluate(() => { history.pushState(null, "", "?section=add"); window.dispatchEvent(new PopStateEvent("popstate")); });
  await suggestion("second.test").click();
  await expect(address).toHaveValue(second);
  await expect(user).toHaveValue("");
  await expect(password).toHaveValue("");
  await user.fill("two");
  await inspect.click();
  await expect.poll(() => requests.length).toBe(3);
  assert.equal(requests[2].request().postDataJSON().xaddr, second);

  await requests[1].fulfill({ json: { xaddr: first, profiles: [{ token: "stale" }] } });
  await cancelled(1);
  await expect(address).toHaveValue(second);
  await expect(address).toBeDisabled();
  assert.deepEqual(await page.evaluate(() => window.settings.devices.map(c => [c.onvif.username, c.sources.length])),
    [["one", 0], ["two", 0]]);

  await page.goBack();
  await page.goBack();
  await expect(address).toHaveValue(first);
  await requests[2].fulfill({ status: 502, json: { detail: "unauthorized" } });
  await cancelled(2);
  await expect(page.locator("[data-testid=camera-device-settings] .errorText")).toHaveCount(0);
  await expect(user).toHaveValue("one");
  await inspect.click();
  await expect.poll(() => requests.length).toBe(4);
  await requests[3].fulfill({ json: { xaddr: first, profiles: [{ token: "accepted" }] } });
  await expect.poll(() => page.evaluate(() => window.settings.devices.map(c =>
    c.sources.map(source => source.origin.profile_token)))).toEqual([["accepted"], []]);
  assert.deepEqual(errors, []);
});

test("discarding the draft invalidates its pending inspection", async context => {
  const { page, button, requests, errors } = await mount(context, "pt-BR");
  const cancelled = await deliverCancelledRequests(page);
  await button("Adicionar manualmente").click();
  await page.locator("#camera-onvif-address").fill("http://discard.test/onvif");
  await button("Buscar vídeos da câmera").click();
  await expect.poll(() => requests.length).toBe(1);
  await page.evaluate(() => window.discard());
  const device = page.getByTestId("camera-device-settings");
  await expect(device).toHaveCount(0);
  await requests[0].fulfill({ json: { profiles: [{ token: "late" }] } });
  await cancelled(0);
  await expect(device).toHaveCount(0);
  assert.deepEqual(errors, []);
});

test("discovery rephrases plural results and an existing permission error when the language changes", async context => {
  const { page, start, requests, errors } = await mount(context, "en");
  const status = page.getByRole("status");
  const device = { device_id: "a", name: "Gate", xaddr: "http://a.test/onvif" };
  await (await start())({ devices: [device] });
  await expect(status).toHaveText("1 new camera found.");
  await page.evaluate(() => window.switchLanguage("pt-BR"));
  await expect(status).toHaveText("1 câmera nova encontrada.");
  await (await start())({ devices: [device, { ...device, device_id: "b", xaddr: "http://b.test/onvif" }] });
  await expect(status).toHaveText("2 câmeras novas encontradas.");
  await page.evaluate(() => window.switchLanguage("en"));
  await expect(status).toHaveText("2 new cameras found.");
  await (await start())({ detail: "private details" }, 403);
  await expect(status).toContainText("account");
  await page.evaluate(() => window.switchLanguage("pt-BR"));
  await expect(status).toContainText("Sua conta");
  await expect(status).not.toContainText("private details");
  assert.equal(requests.length, 3);
  assert.deepEqual(errors, []);
});

test("a denied camera profile lookup is explained in both languages without leaking device errors", async context => {
  const { page, button, requests, errors } = await mount(context, "en");
  await button("Add manually").click();
  await button("Find camera videos").click();
  await expect(page.getByRole("alert")).toContainText("Enter the camera address");
  await page.getByLabel("ONVIF address", { exact: true }).fill("https://camera.test/onvif");
  await page.getByLabel("ONVIF user", { exact: true }).fill("sample");
  await button("Find camera videos").click();
  await expect.poll(() => requests.length).toBe(1);
  await requests[0].fulfill({ json: { profiles: [], warnings: ["NotAuthorized rtsp://private.test/secret"] } });
  await expect(page.getByText(/Camera access denied/)).toBeVisible();
  await page.evaluate(() => window.switchLanguage("pt-BR"));
  await expect(page.getByText(/A câmera recusou o acesso/)).toBeVisible();
  await expect(page.getByLabel("Usuário ONVIF", { exact: true })).toHaveValue("sample");
  await expect(page.locator("body")).not.toContainText("private.test");
  assert.equal(requests.length, 1);
  assert.deepEqual(errors, []);
});
