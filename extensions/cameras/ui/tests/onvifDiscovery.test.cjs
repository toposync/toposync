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
  "settings/CamerasSettingsPanel.tsx", "api/camerasApi.ts", "parsing.ts", "constants.ts",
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
    const cache = { react: React, SubModal: { SubModal: () => null }, VisionModelConsentModal: { VisionModelConsentModal: () => null } };
    function load(path) {
      const name = path.split("/").pop();
      if (cache[name]) return cache[name];
      const module = { exports: {} };
      new Function("require", "module", "exports", modules[name])(load, module, module.exports);
      return cache[name] = module.exports;
    }
    const labels = load("translations").camerasTranslations[locale];
    const t = (key, params = {}, fallback) => (labels[key] || fallback || key).replace(/{{(\w+)}}/g, (_, token) => params[token]);
    const i18n = { useI18n: () => ({ locale, t }) };
    const panel = load("CamerasSettingsPanel").createCamerasSettingsPanel({});
    ReactDOM.createRoot(document.getElementById("root")).render(panel.render({
      i18n, settings: {}, updateSettings: patch => { window.settings = patch; },
    }));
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
    return async (response, status = 200) => {
      await route.fulfill({ status, json: { devices: [], ...response } });
      await expect(scan).toBeEnabled();
      assert.equal(requests.length, clicks);
      assert.deepEqual(errors, []);
    };
  }
  return { page, button, start };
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
