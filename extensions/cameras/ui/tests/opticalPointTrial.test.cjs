const assert = require("node:assert/strict");
const { test, before, after } = require("node:test");
const fs = require("node:fs");
const path = require("node:path");
const ts = require("typescript");
const { chromium } = require("playwright");

let browser;
before(async () => { browser = await chromium.launch({ headless: true }); });
after(async () => { await browser?.close(); });

const modules = {};
for (const file of ["parsing.ts", "live/livePanoramaTranslations.ts", "live/livePanorama.ts", "live/OpticalPointTrial.tsx"]) {
  modules[path.parse(file).name] = ts.transpileModule(fs.readFileSync(path.join(__dirname, "../src", file), "utf8"), {
    compilerOptions: { module: ts.ModuleKind.CommonJS, target: ts.ScriptTarget.ES2022, jsx: ts.JsxEmit.React, esModuleInterop: true },
  }).outputText;
}

async function fixture(t, flags = {}) {
  const page = await browser.newPage({ viewport: { width: 375, height: 780 } });
  t.after(() => page.close());
  page.setDefaultTimeout(3000);
  await page.route("**/*", route => route.request().isNavigationRequest()
    ? route.fulfill({ contentType: "text/html", body: '<div id="root"></div>' }) : route.abort());
  await page.goto("https://trial.test");
  for (const name of ["react", "react-dom"]) {
    await page.addScriptTag({ path: path.join(path.dirname(require.resolve(name)), "umd/" + name + ".development.js") });
  }
  await page.evaluate(({ modules, flags }) => {
    const cache = { react: React };
    function load(path) {
      const key = path.split("/").pop();
      if (cache[key]) return cache[key];
      const exports = {};
      new Function("require", "exports", modules[key])(load, exports);
      return cache[key] = exports;
    }
    const { useOpticalPointTrial } = load("OpticalPointTrial");
    const translations = load("livePanoramaTranslations").livePanoramaTranslations["pt-BR"];
    const t = (key, args, fallback) => (translations[key] || fallback || key)
      .replace(/{{(\w+)}}/g, (_, key) => args?.[key] ?? "");
    const binding = { binding_id: "chosen", revision: 3, zoom_source_id: "tele", trials: 1,
      qualified: false, recovery_required: Boolean(flags.recover), marks: flags.marks,
      temporary_guard: flags.guard && { status: flags.guard, origin: "external", seconds: 23 } };
    window.guardStatus = status => { binding.temporary_guard.status = status; };
    const zooms = [{ id: "tele", name: "Tele" }];
    const catalog = { zoom_sources: zooms, bindings: [binding], running: !!flags.running,
      recovery_required: binding.recovery_required, pipelines: [{ id: "flow", name: "Front" }],
      reference: { artifact_id: "active", revision: flags.stale ? 1 : 2, geometry_digest: "abc" } };
    window.calls = [];
    const request = async (path, method, body) => {
      window.calls.push({ path, method, body });
      if (flags.denied || window.revoked) throw Error("denied");
      if (method === "GET") return structuredClone(catalog);
      if (path.endsWith("optical-points")) {
        if (!body.replace_binding_id) return binding;
        const next = { ...binding, binding_id: "second", revision: 1, temporary_guard: null, trials: 0, marks: [] };
        catalog.bindings.push(next);
        return next;
      }
      if (flags.lost) throw Error("response lost");
      const recovering = path.endsWith("/recover");
      if (flags.delayed) await new Promise(resolve => { window.finish = resolve; });
      catalog.recovery_required = binding.recovery_required = false;
      const mark = binding.marks?.find(item => item.u === body.u && item.v === body.v);
      if (mark) mark.passes++;
      return { status: "completed", commands: recovering ? 0 : 3, acknowledged_commands: recovering ? 0 : 2,
        movement_observed: !recovering, physical_state: "stopped", arrival_verified: !recovering,
        return_verified: true, photo_verified: false, recovery_required: false };
    };
    function App() {
      const [stopped, setStopped] = React.useState(true);
      window.stopChanged = setStopped;
      const trial = useOpticalPointTrial({ t, request, cameraId: "front/a", sourceId: "wide 1",
        showLandmark: (u, v) => { window.focused = [u, v]; return { x: 100 * u, y: 200 * v }; },
        secondary: zooms, artifact: { id: "active", revision: 2 }, authorized: !flags.unauthorized, stationary: stopped });
      return React.createElement("div", null, trial.trigger, trial.panel,
        React.createElement("button", { onClick: () => trial.choose?.({ x: .35, y: .65, marker: { x: 5, y: 6 } }) }, "pixel"));
    }
    const style = document.createElement("style");
    style.textContent = load("livePanorama").livePanoramaStyles;
    document.head.appendChild(style);
    ReactDOM.createRoot(document.querySelector("#root")).render(React.createElement(App));
  }, { modules, flags });
  await page.getByText("pixel").waitFor();
  return page;
}

const base = "/api/cameras/cameras/front%2Fa/sources/wide%201/optical-points";
const posts = page => page.evaluate(() => window.calls.filter(call => call.method === "POST"));
const open = page => page.getByRole("button", { name: "Testar ponto na panorâmica" }).click();
const run = page => page.getByRole("button", { name: "Ir ao ponto e voltar" });
async function selectPoint(page) {
  await open(page);
  await page.getByRole("combobox", { name: "Guarda e zoom" }).selectOption({ index: 1 });
  await page.getByText("pixel").click();
  assert.equal(await run(page).isDisabled(), true);
  await page.getByRole("checkbox").check();
}

test("point selection never moves, confirmation is single-use and results distinguish unverified photos", async t => {
  const page = await fixture(t, { delayed: true });
  await selectPoint(page);
  assert.deepEqual(await posts(page), []);
  await page.evaluate(() => window.stopChanged(false));
  await page.getByText(/Aguarde a parada/).waitFor();
  assert.equal(await run(page).isDisabled(), true);
  await page.evaluate(() => window.stopChanged(true));
  await page.getByRole("checkbox").check();
  await run(page).click();
  await page.waitForFunction(() => window.finish);
  assert.equal(await run(page).isDisabled(), true);
  await page.evaluate(() => window.finish());
  await page.getByText(/Chegada confirmada.*Foto no zoom sem confirmação.*Guarda verificada/).waitFor();
  await page.getByText(/Comandos reservados · 3.*Comandos com recibo · 2.*Deslocamento observado/).waitFor();
  const [sent] = await posts(page);
  assert.equal((await posts(page)).length, 1);
  assert.equal(sent.path, base + "/chosen/trials");
  assert.match(sent.body.request_id, /^[a-z0-9-]{36}$/);
  assert.deepEqual({ ...sent.body, request_id: null }, { request_id: null, revision: 3, u: .35, v: .65 });
  assert.equal(await run(page).isDisabled(), true);
  assert.ok(await page.locator(".liveOpticalTrial").evaluate(el => el.scrollWidth <= el.clientWidth));
});

test("setup carries only the selected pipeline, zoom and source revision", async t => {
  const page = await fixture(t);
  await open(page);
  await page.getByRole("combobox", { name: /Fluxo de eventos/ }).selectOption("flow");
  await page.getByText("Vincular lentes sem mover").click();
  await page.getByText(/Lentes vinculadas/).waitFor();
  assert.deepEqual(await posts(page), [{ method: "POST", path: base, body: { zoom_source_id: "tele",
    pipeline_id: "flow", reference: { artifact_id: "active", revision: 2, geometry_digest: "abc" } } }]);
});

for (const flag of ["unauthorized", "denied", "stale"]) test("trial controls hidden for " + flag, async t => {
  const page = await fixture(t, { [flag]: true });
  if (flag !== "unauthorized") await page.waitForFunction(() => window.calls.length > 0);
  assert.equal(await page.getByRole("button", { name: "Testar ponto na panorâmica" }).count(), 0);
  assert.deepEqual(await posts(page), []);
});

for (const flag of ["lost", "revoked"]) test("no resubmission after " + flag, async t => {
  const page = await fixture(t, { [flag]: true });
  await selectPoint(page);
  await page.evaluate(value => { window.revoked = value; }, flag === "revoked");
  await run(page).click();
  await page.getByText(/Resposta perdida|acesso revogado/).waitFor();
  await page.getByText("pixel").click();
  assert.equal((await posts(page)).length, flag === "lost" ? 1 : 0);
  assert.equal(await run(page).count(), 0);
});

test("pending home permits only recovery without coordinates", async t => {
  const page = await fixture(t, { recover: true });
  await open(page);
  await page.getByRole("combobox", { name: "Guarda e zoom" }).selectOption({ index: 1 });
  assert.equal(await run(page).count(), 0);
  await page.getByText("Verificar Guarda sem mover").click();
  await page.getByText(/Guarda verificada/).waitFor();
  assert.deepEqual(await posts(page), [{ method: "POST", path: base + "/chosen/recover", body: { revision: 3 } }]);
});

test("repeat an exact landmark after reopening, preserving unrounded coordinates", async t => {
  const [u, v] = [.9997382654, .713167493];
  const page = await fixture(t, { marks: [{ u, v, passes: 2 }, { u: .1, v: .2, passes: 1 }] });
  await open(page);
  await page.getByRole("combobox", { name: "Guarda e zoom" }).selectOption({ index: 1 });
  const marks = page.getByRole("combobox", { name: "Marcos salvos e ciclos" });
  await marks.selectOption({ index: 1 });
  await page.getByRole("checkbox").check();
  await marks.selectOption({ index: 2 });
  assert.equal(await run(page).isDisabled(), true);
  await page.getByText("Fechar ensaio").click();
  await open(page);
  await marks.selectOption({ index: 1 });
  assert.deepEqual(await page.evaluate(() => window.focused), [u, v]);
  assert.equal(await run(page).isDisabled(), true);
  assert.deepEqual(await posts(page), []);
  await page.getByRole("checkbox").check();
  await run(page).click();
  await page.getByText(/Guarda verificada/).waitFor();
  assert.match(await marks.locator("option").nth(1).textContent(), /3\/3 ciclos/);
  const [trip] = await posts(page);
  assert.deepEqual([trip.body.u, trip.body.v], [u, v]);
});

test("a stable view gets a new guard without moving or transferring qualification", async t => {
  const page = await fixture(t, { guard: "settling", marks: [{ u: .3, v: .4, passes: 3 }] });
  await open(page);
  const home = page.getByRole("combobox", { name: "Guarda e zoom" });
  await home.selectOption({ index: 1 });
  await page.getByText(/Movimento externo/).waitFor();
  const save = page.getByText("Salvar nova Guarda sem mover");
  assert.equal(await save.count(), 0);
  assert.equal(await run(page).count(), 0);
  await page.evaluate(() => window.guardStatus("ready"));
  await page.getByText("Atualizar referências").click();
  await save.waitFor();
  assert.equal(await save.isDisabled(), true);
  await page.getByRole("checkbox").check();
  await save.click();
  await page.getByText(/Nova Guarda salva/).waitFor();
  assert.deepEqual(await posts(page), [{ method: "POST", path: base,
    body: { zoom_source_id: "tele", reference: { artifact_id: "active", revision: 2, geometry_digest: "abc" },
      replace_binding_id: "chosen", replace_revision: 3 } }]);
  assert.equal(await home.locator("option").count(), 3);
  assert.match(await home.inputValue(), /second/);
  await page.getByText(/Ensaios registrados · 0/).waitFor();
  assert.equal(await run(page).isDisabled(), true);
  assert.equal(await page.getByRole("combobox", { name: "Marcos salvos e ciclos" }).count(), 0);
});

test("a guard that starts moving before submission invalidates confirmation", async t => {
  const page = await fixture(t, { guard: "ready" });
  await open(page);
  await page.getByRole("combobox", { name: "Guarda e zoom" }).selectOption({ index: 1 });
  await page.getByRole("checkbox").check();
  await page.evaluate(() => window.guardStatus("settling"));
  await page.getByText("Salvar nova Guarda sem mover").click();
  await page.getByText(/posição da câmera mudou/).waitFor();
  assert.deepEqual(await posts(page), []);
});
