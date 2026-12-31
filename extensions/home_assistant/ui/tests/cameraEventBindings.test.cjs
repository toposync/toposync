const { test } = require("node:test");
const assert = require("node:assert/strict");
const fs = require("node:fs");
const path = require("node:path");
const ts = require("typescript");
const { chromium } = require("playwright");

test("binary sensor bindings preserve server settings and reject duplicate signals in the editor", async context => {
  const browser = await chromium.launch();
  context.after(() => browser.close());
  const page = await browser.newPage({ viewport: { width: 390, height: 780 } });
  page.setDefaultTimeout(3000);
  await page.setContent('<div id="root"></div>');
  for (const name of ["react", "react-dom"]) {
    await page.addScriptTag({ path: path.join(path.dirname(require.resolve(name)), "umd", name + ".development.js") });
  }
  const modules = {};
  for (const file of ["constants.ts", "parsing.ts", "settings/HomeAssistantSettingsPanel.tsx", "settings/CameraEventBindings.tsx"]) {
    modules[path.parse(file).name] = ts.transpileModule(fs.readFileSync(path.resolve(__dirname, "../src", file), "utf8"), {
      compilerOptions: { jsx: ts.JsxEmit.React, esModuleInterop: true, module: ts.ModuleKind.CommonJS, target: ts.ScriptTarget.ES2022 },
    }).outputText;
  }
  await page.evaluate(modules => {
    const cache = {
      react: React,
      "plugin-api": { requestJson: async path => {
        if (path !== "/api/cameras/index") throw new Error("Unexpected request");
        return { cameras: [{ id: "porch", name: "Varanda", sources: [
          { id: "main", kind: "video", name: "Main" }, { id: "off", kind: "video", enabled: false },
        ] }] };
      } },
      homeAssistantApi: { fetchHomeAssistantServers: async () => [], fetchHomeAssistantRegistry: async () =>
        ({ entities: [{ entity_id: "binary_sensor.door" }, { entity_id: "light.room" }] }) },
    };
    function load(file) {
      const name = file.split("/").at(-1);
      if (cache[name]) return cache[name];
      const module = { exports: {} };
      new Function("require", "module", "exports", modules[name])(load, module, module.exports);
      return cache[name] = module.exports;
    }
    const panel = load("HomeAssistantSettingsPanel").createHomeAssistantSettingsPanel();
    function Host() {
      const [settings, setSettings] = React.useState({ servers: [{ id: "one", name: "Casa", host: "http://home.test" }] });
      window.settings = settings;
      return panel.render({ settings, updateSettings: patch => setSettings(current => ({ ...current, ...patch })),
        i18n: { useI18n: () => ({ t: key => key, locale: "pt-BR" }) } });
    }
    ReactDOM.createRoot(document.querySelector("#root")).render(React.createElement(Host));
  }, modules);
  await page.getByText(/Sinais para câmeras/).click();
  await page.getByRole("button", { name: "Adicionar vínculo" }).click();
  await page.getByRole("combobox", { name: "Câmera" }).selectOption("porch");
  await page.getByRole("combobox", { name: "Fonte" }).selectOption("main");
  assert.equal(await page.locator("option[value=off]").count(), 0);
  assert.deepEqual(await page.locator("datalist option").evaluateAll(items => items.map(item => item.value)), ["binary_sensor.door"]);
  await page.getByLabel("Sensor binário").fill("binary_sensor.door");
  const binding = await page.evaluate(() => window.settings.camera_event_bindings[0]);
  assert.equal(binding.server_id, "one");
  assert.equal(binding.source_id, "main");
  assert.equal(binding.camera_id, "porch");
  assert.deepEqual(binding.sensors, [{ kind: "motion", entity_id: "binary_sensor.door" }]);
  assert.equal(await page.getByRole("button", { name: "core.actions.delete" }).isDisabled(), true);
  await page.getByRole("button", { name: "Adicionar sensor" }).click();
  await page.getByLabel("Sinal", { exact: true }).nth(1).fill("motion");
  await page.getByText("Use sinais e sensores distintos.").first().waitFor();
  await page.getByLabel("Sinal", { exact: true }).nth(1).fill("pet");
  await page.getByLabel("Sensor binário").nth(1).fill("binary_sensor.pet");
  assert.equal(await page.getByText("Use sinais e sensores distintos.").count(), 0);
  assert.equal(await page.evaluate(() => window.settings.camera_event_bindings[0].id), binding.id);
  assert.equal(await page.evaluate(() => window.settings.servers[0].name), "Casa");
});
