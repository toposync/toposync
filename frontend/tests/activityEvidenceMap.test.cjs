const { test } = require("node:test");
const assert = require("node:assert/strict");
const fs = require("node:fs");
const path = require("node:path");
const ts = require("typescript");
const { chromium } = require("playwright");

const sources = {};
for (const filename of ["util/activity.ts", "ui/compositionGeometry.ts", "ui/viewportNavigation.ts", "ui/main2d/shared.ts",
  "ui/Viewport2D.tsx", "ui/notifications/activityLabels.ts", "ui/notifications/ActivityEvidenceMap.tsx",
  "ui/notifications/activityTranslations.ts", "ui/notifications/ActivityView.tsx"]) {
  sources[path.parse(filename).name] = ts.transpileModule(fs.readFileSync(path.resolve(__dirname, "../src", filename), "utf8"), {
    compilerOptions: { jsx: ts.JsxEmit.React, esModuleInterop: true, module: ts.ModuleKind.CommonJS, target: ts.ScriptTarget.ES2022 },
  }).outputText;
}

test("history loads the saved point on demand, only on the authorized matching floor plan", async context => {
  const browser = await chromium.launch();
  context.after(() => browser.close());
  const page = await browser.newPage({ viewport: { width: 390, height: 844 } });
  const errors = [];
  page.on("pageerror", error => errors.push(error.message));
  page.setDefaultTimeout(4000);
  await page.setContent('<div id="root"></div>');
  await page.addStyleTag({ path: path.resolve(__dirname, "../src/ui/styles.css") });
  for (const name of ["react", "react-dom"]) {
    await page.addScriptTag({ path: path.join(path.dirname(require.resolve(name)), "umd", name + ".development.js") });
  }
  await page.evaluate(sources => {
    const id = "a".repeat(64);
    const sample = { participant_id: "one", camera_id: "porch", source_id: "data", observed_at: 12,
      position: [14, -3], coordinate_reference: "porch", mapping_revision: "revision-one",
      position_error_metres: null, clock_domain: "source" };
    const element = { id: "fixture", type: "floor", position: { x: 13, y: 0, z: -4 },
      rotation: { x: 0, y: 0, z: 0 }, props: {} };
    window.requests = [];
    window.response = {};
    const cache = {
      react: React, theme: {}, "plugin-api": { resolveToposyncUrl: url => "/ingress" + url },
      ActivitySequence: { ActivitySequence: () => null },
      api: { isAbortError: error => error.name === "AbortError", requestJson: async (url, init) => {
        window.requests.push({ url, cache: init.cache });
        if (url.endsWith("/map")) {
          if (window.response.status) throw Object.assign(new Error("map"), { status: window.response.status });
          if (window.response.pending) await new Promise(resolve => {
            window.respond = resolve;
            init.signal.addEventListener("abort", () => { window.cancelled = true; resolve(); });
          });
          return { composition_id: "porch", map_revision: "revision-one",
            elements: [element], position: [14, -3], ...window.response };
        }
        return { permissions: { manage: false }, deliveries: [], revisions: [], occurrence: {
          id, title: "Porch", created_at: 1200, expires_at: Date.now() / 1000 + 1000, status: "CLOSE",
          coverage: {}, started_at: 1200, last_observed_at: 1201, duration_seconds: 1, revision: 1,
          participants: { one: { id: "one", category: "person", identification: { status: "unknown" } } },
          evidence: { "sample #1": sample, second: { ...sample, position: null },
            third: { ...sample, mapping_revision: null }, fourth: { ...sample, coordinate_reference: null } },
          artifacts: [], enrichments: [], retention: { event_text: {}, images: {}, private_identity: {}, diagnostics: {}, video: {} },
        } };
      } },
    };
    function load(file) {
      const name = file.split("/").at(-1);
      if (cache[name]) return cache[name];
      const module = { exports: {} };
      new Function("require", "module", "exports", sources[name])(load, module, module.exports);
      return cache[name] = module.exports;
    }
    const messages = load("activityTranslations").activityTranslations.en;
    const t = (key, vars = {}) => (messages[key] || key).replace(/{{(\w+)}}/g, (_, name) => vars[name]);
    cache.i18n = { i18n: { useI18n: () => ({ t, locale: "en" }) } };
    const { ActivityMapElementTypes } = load("ActivityEvidenceMap");
    const { ActivityView } = load("ActivityView");
    const floor = { render2D({ ctx, element, editing, viewport }) {
      const { x, y } = viewport.worldToScreen(element.position);
      window.rendered = { id: element.id, editing, x, y, scale: viewport.scale };
      ctx.fillStyle = "#000000";
      ctx.fillRect(x, y, 8, 8);
    } };
    ReactDOM.createRoot(document.querySelector("#root")).render(React.createElement(ActivityMapElementTypes.Provider,
      { value: { floor } }, React.createElement(ActivityView, { occurrenceId: id, panels: [] })));
  }, sources);
  await page.locator(".activityView > details > summary").first().click();
  const open = page.getByRole("button", { name: "Locate on floor plan" });
  const close = page.getByRole("button", { name: "Hide floor plan" });
  await open.waitFor();
  assert.equal(await open.count(), 1);
  assert.equal(await page.evaluate(() => window.requests.length), 1);
  await open.click();
  const canvas = page.locator(".activityMapViewport canvas");
  await canvas.waitFor();
  // Read the same painted frame. A resize can briefly clear the canvas between two browser calls.
  const frame = await page.waitForFunction(() => {
    const canvas = document.querySelector(".activityMapViewport canvas");
    if (!canvas || !window.rendered) return false;
    const { x, y, scale } = window.rendered;
    const pixel = canvas.getContext("2d").getImageData(x + scale, y + scale, 1, 1).data;
    return pixel[3] > 0 && { ...window.rendered, pixel: Array.from(pixel) };
  });
  assert.equal(await page.locator(".activityMap figcaption").textContent(), "Floor plan revision at observation · revision-one");
  assert.deepEqual(await page.evaluate(() => window.requests[1]), {
    url: "/ingress/api/activity/" + "a".repeat(64) + "/evidence/sample%20%231/map", cache: "no-store",
  });
  const result = await frame.jsonValue();
  assert.equal(result.id, "fixture");
  assert.equal(result.editing, false);
  assert.deepEqual(result.pixel, [196, 43, 57, 255]);
  await close.click();
  assert.equal(await canvas.count(), 0);
  for (const response of [{ composition_id: "another" }, { map_revision: "changed" }, { position: [0, 0] },
    { status: 403 }, { status: 404 }, { status: 409 }]) {
    await page.evaluate(value => { window.response = value; }, response);
    await open.click();
    await page.locator(".activityMap [role=alert]").waitFor();
    assert.equal(await canvas.count(), 0);
    await close.click();
  }
  await page.evaluate(() => { window.response = { pending: true }; });
  await open.click();
  await page.waitForFunction(() => !!window.respond);
  await close.click();
  await page.waitForFunction(() => window.cancelled);
  assert.equal(await canvas.count(), 0);
  assert.deepEqual(errors, []);
});
