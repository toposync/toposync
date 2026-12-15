const assert = require("node:assert/strict");
const { test, before, after } = require("node:test");
const fs = require("node:fs");
const path = require("node:path");
const typescript = require("typescript");
const { chromium } = require("playwright");
const { expect } = require("@playwright/test");

const modules = { "@toposync/plugin-api": fs.readFileSync(path.join(path.dirname(require.resolve("@toposync/plugin-api")), "basePath.js"), "utf8") };
function compileModule(name, file) {
  modules[name] = typescript.transpileModule(fs.readFileSync(file, "utf8"), {
    compilerOptions: { module: typescript.ModuleKind.CommonJS, target: typescript.ScriptTarget.ES2022, jsx: typescript.JsxEmit.React, esModuleInterop: true },
  }).outputText;
}
for (const name of ["PassageGeometryReview", "passageReviewTranslations", "LineCrossingPanel", "UnusualPassagePanel", "PassagePanelFields", "passageTranslations"]) {
  const directory = path.resolve(__dirname, "../src/pipelines");
  const filename = name.endsWith("Translations") ? name + ".ts" : name + ".tsx";
  compileModule("./" + name, path.join(directory, filename));
}
const frontend = path.resolve(__dirname, "../../../../frontend/src");
compileModule("./AutomaticScreen", path.join(frontend, "ui/automatic/AutomaticScreen.tsx"));
compileModule("./messages", path.join(frontend, "ui/automatic/messages.ts"));
compileModule("../../util/automatic", path.join(frontend, "util/automatic.ts"));

let browser;
before(async () => { browser = await chromium.launch({ headless: true }); });
after(async () => { await browser?.close(); });

async function mount(name, config, route) {
  const page = await browser.newPage({ viewport: { width: 360, height: 740 } });
  page.setDefaultTimeout(5000);
  await page.route("**/*", response => {
    if (response.request().isNavigationRequest()) return response.fulfill({ contentType: "text/html", body: '<div id="root"></div>' });
    return route(response, new URL(response.request().url()));
  });
  await page.goto("http://passage.test/ingress/");
  for (const name of ["react", "react-dom"]) {
    await page.addScriptTag({ path: path.join(path.dirname(require.resolve(name)), `umd/${name}.development.js`) });
  }
  await page.evaluate(({ name, config, modules }) => {
    window.__TOPOSYNC_PUBLIC_BASE_PATH__ = "/ingress";
    const cache = { react: React };
    function load(name) {
      if (cache[name]) return cache[name];
      const module = { exports: {} };
      new Function("require", "module", "exports", modules[name])(load, module, module.exports);
      return cache[name] = module.exports;
    }
    const labels = { ...load("./passageTranslations").passageTranslations.en, ...load("./passageReviewTranslations").passageReviewTranslations.en };
    const t = (key, params) => (labels[key] || key).replace(/{{([a-z]+)}}/g, (_, token) => String(params[token]));
    const i18n = { useI18n: () => ({ t, locale: "en" }) };
    cache["../../util/i18n"] = { i18n };
    cache["../../util/desktopNotifications"] = { isDesktop: () => false };
    cache["../../util/api"] = { fetchAutomatic: signal => load("@toposync/plugin-api").requestJson("/api/automatic", { signal }) };
    const source = { AutomaticPassageProfile: "./UnusualPassagePanel", WallPassageReviews: "./PassageGeometryReview" };
    const Component = load(source[name] || "./" + name)[name];
    function Harness() {
      const [saved, update] = React.useState(config);
      window.saved = saved;
      if (name === "WallPassageReviews") {
        window.moveReviewEndpoint = x => update(old => ({
          ...old, element: { ...old.element, props: { ...old.element.props, a: { x, z: 1 } } },
        }));
        return React.createElement(Component, { ...saved, i18n });
      }
      if (name === "AutomaticPassageProfile") {
        window.updateStatus = update;
        return React.createElement(Component, { status: saved, i18n });
      }
      if (name === "AutomaticScreen") {
        const { AutomaticPassageProfile } = load("./UnusualPassagePanel");
        return React.createElement(Component, { onDirtyChange: () => {}, onOpenFlows: () => {}, onOpenProcessingServers: () => {},
          operatorPanels: { "camera.unusual_passage": { renderStatus: status => React.createElement(AutomaticPassageProfile, { status, i18n }) } },
        });
      }
      return React.createElement(Component, {
        config: saved, cameraId: "cam", stepUid: "step", i18n,
        updateConfig: patch => update(previous => ({ ...previous, ...patch })),
      });
    }
    ReactDOM.createRoot(document.getElementById("root")).render(React.createElement(Harness));
  }, { name, config, modules });
  return page;
}

const compositions = { compositions: [{ id: "front", name: "Front" }, { id: "garden", name: "Garden" }] };
const wall = (id, name) => ({ id, name, type: "com.toposync.structural.wall", automatic: true, available: true });

test("preserves explicit scope on removal, delayed catalog and switching compositions", async () => {
  let barriers = [wall("a", "Wall"), wall("b", "Wall")];
  let held;
  let hold = false;
  let fail = false;
  const page = await mount("LineCrossingPanel", { composition_id: "front", element_ids: ["a", "lost"] }, async (route, url) => {
    if (url.pathname === "/ingress/api/compositions") return route.fulfill({ json: compositions });
    assert.equal(url.pathname, "/ingress/api/cameras/passage-barriers");
    if (hold) await new Promise(resolve => { held = resolve; });
    if (fail) return route.fulfill({ status: 503, json: { detail: "offline" } });
    return route.fulfill({ json: { elements: url.searchParams.get("composition_id") === "front" ? barriers : [wall("g", "Garden wall")] } });
  });
  try {
    const saved = () => page.evaluate(() => window.saved);
    const lost = page.getByLabel("Saved barrier unavailable · lost");
    await expect(lost).toBeChecked();
    await lost.click();
    await expect(page.getByLabel("Wall · Wall · a")).toBeDisabled();
    assert.deepEqual((await saved()).element_ids, ["a"]);
    hold = true;
    await page.getByLabel("Wall · Wall · b").focus();
    await page.evaluate(() => window.dispatchEvent(new Event("focus")));
    await expect(page.getByText("Loading…")).toBeVisible();
    await expect(page.getByLabel("Wall · Wall · b")).toBeFocused();
    barriers = [wall("b", "Renamed")];
    hold = false;
    held();
    await expect(page.getByLabel("Saved barrier unavailable · a")).toBeChecked();
    await page.getByLabel("Renamed").check();
    assert.deepEqual((await saved()).element_ids, ["a", "b"]);
    fail = true;
    await page.evaluate(() => window.dispatchEvent(new Event("focus")));
    await expect(page.getByText("Could not load these options.")).toBeVisible();
    await expect(page.getByLabel("Renamed")).toBeChecked();
    fail = false;
    await page.getByRole("button", { name: "Refresh" }).click();
    await expect(page.getByText("Could not load these options.")).toHaveCount(0);
    await page.getByLabel("Space", { exact: true }).selectOption("garden");
    assert.equal((await saved()).composition_id, "front");
    await page.getByLabel("Barriers to observe").selectOption("specific");
    await page.getByLabel("Garden wall").check();
    assert.deepEqual(await saved(), { composition_id: "garden", element_ids: ["g"] });
    await page.getByLabel("Barriers to observe").selectOption("all");
    assert.deepEqual((await saved()).element_ids, []);
    await page.getByLabel("Other model label").fill("horse");
    await page.getByRole("button", { name: "Add", exact: true }).click();
    assert.deepEqual((await saved()).categories, ["person", "horse"]);
  } finally { await page.close(); }
});

test("retention only commits a valid completed edit and preserves the previous policy on an error", async () => {
  const page = await mount("UnusualPassagePanel", { retention_days: 56 }, route => route.abort());
  const field = page.getByLabel("Profile retention (days)");
  const saved = () => page.evaluate(() => window.saved.retention_days);
  try {
    await field.fill("");
    await field.pressSequentially("120");
    assert.equal(await saved(), 56);
    await field.press("Tab");
    await expect(field).toHaveValue("120");
    await expect(field).toHaveAttribute("aria-invalid", "true");
    await expect(page.getByRole("status")).toContainText("Current retention is 56 days");
    assert.equal(await saved(), 56);
    await field.press("Escape");
    await expect(field).toHaveValue("56");
    await field.fill("");
    await field.pressSequentially("60");
    assert.equal(await saved(), 56);
    await field.press("Enter");
    assert.equal(await saved(), 60);
    await field.fill("90");
    await field.press("Tab");
    assert.equal(await saved(), 90);
  } finally { await page.close(); }
});

test("learns silently by default, opens profiles on demand and confirms deletion of the selected scope", async () => {
  const calls = [];
  let count = 12;
  const page = await mount("UnusualPassagePanel", {}, async (route, url) => {
    const method = route.request().method();
    calls.push([url.pathname, url.search, method]);
    if (url.pathname === "/ingress/api/compositions") return route.fulfill({ json: compositions });
    if (url.pathname === "/ingress/api/cameras/index") return route.fulfill({ json: { cameras: [{ id: "cam", name: "Camera" }] } });
    assert.equal(url.pathname, "/ingress/api/cameras/passage-profile");
    assert.equal(url.searchParams.get("camera_id"), "cam");
    if (method === "DELETE") {
      assert.equal(url.searchParams.get("composition_id"), "front");
      count = 0;
      return route.fulfill({ json: { deleted: true } });
    }
    return route.fulfill({ json: { event_count: count, observed_hours: 2.5, observed_seconds: count ? 9000 : 0, geometry_suggestions: [],
      can_erase: url.searchParams.get("composition_id") === "front" } });
  });
  try {
    await expect(page.getByLabel("Learn passage patterns")).toBeChecked();
    await expect(page.getByLabel("Enable unusual-passage notifications")).not.toBeChecked();
    assert.equal(calls.length, 0);
    await page.getByText("Local passage history").click();
    await page.getByLabel("Space", { exact: true }).selectOption("garden");
    await expect(page.getByText("12 passages · 2.5 hours of estimated coverage")).toBeVisible();
    await expect(page.getByRole("button", { name: "Erase this profile" })).toHaveCount(0);
    await page.getByLabel("Space", { exact: true }).selectOption("front");
    await page.getByRole("button", { name: "Erase this profile" }).click();
    await page.getByRole("button", { name: "Cancel" }).click();
    assert.equal(calls.filter(row => row[2] === "DELETE").length, 0);
    await page.getByRole("button", { name: "Erase this profile" }).click();
    await page.getByRole("button", { name: "Confirm deletion" }).click();
    await expect(page.getByText("0 passages · 0 seconds of estimated coverage")).toBeVisible();
    assert.equal(calls.filter(row => row[2] === "DELETE").length, 1);
  } finally { await page.close(); }
});

test("the legacy Automatic panel can read the selected camera's existing profile while paused", async () => {
  const profiles = [];
  const capability = "camera.line_protection";
  const rule = (name, camera_id) => ({ id: camera_id, name, camera_id, capability, composition_id: "front",
    eligible: true, state: "paused", reason: null, sources: [] });
  const page = await mount("AutomaticScreen", {}, async (route, url) => {
    if (url.pathname === "/ingress/api/automatic") return route.fulfill({ json: {
      configuration: { enabled: false, revision: 1, intents: [], defaults: {} }, activities: {}, provider_errors: [], targets: [],
      catalog: [{ id: capability, kind: "observation", managed_only: true, managed_status_operator: "camera.unusual_passage", title: { en: "Protection for this space" } }],
      managed: [rule("Driveway", "cam1"), rule("Garden", "cam2")],
    } });
    assert.equal(url.pathname, "/ingress/api/cameras/passage-profile");
    profiles.push([url.searchParams.get("camera_id"), url.searchParams.get("composition_id"), route.request().method()]);
    return route.fulfill({ json: { event_count: 4, observed_seconds: 45, observed_hours: 0, can_erase: true, geometry_suggestions: [] } });
  });
  try {
    await page.locator("summary").filter({ hasText: "Protection for this space" }).click();
    const garden = page.getByRole("group", { name: "Garden", exact: true });
    await expect(garden.getByText("Local passage history")).toBeVisible();
    assert.deepEqual(profiles, []);
    await garden.getByText("Local passage history").click();
    await expect(garden.getByText("4 passages · 45 seconds of estimated coverage")).toBeVisible();
    await expect(garden.getByRole("button", { name: "Erase this profile" })).toBeVisible();
    await expect(garden.getByRole("combobox")).toHaveCount(0);
    assert.deepEqual(profiles, [["cam2", "front", "GET"]]);
  } finally { await page.close(); }
});

test("describes observed coverage, muted learning and preview blockers without reading a profile", async () => {
  const status = { name: "West gate", camera_id: "gatecam", composition_id: "yard", barrier_count: 3,
    eligible: true, state: "active", state_label: "Active", parameters: { learning_enabled: true }, automatic_enabled: true,
    diagnostics: { observation: { observed: true, covered_barrier_ids: ["visible-line"], learning_state: "learning" } } };
  const calls = [];
  const page = await mount("AutomaticPassageProfile", status, (route, url) => { calls.push(url.pathname); return route.abort(); });
  try {
    await expect(page.getByText(/Observing, no crossing notices yet/)).toBeVisible();
    await expect(page.getByText(/Mapped lines 3/)).toContainText("With recent coverage 1");
    await expect(page.getByText(/Learning passage times/)).toBeVisible();
    await page.evaluate(status => window.updateStatus({ ...status, parameters: { learning_enabled: false } }), status);
    await expect(page.getByText(/Learning passage times/)).toHaveCount(0);
    await page.evaluate(status => window.updateStatus({ ...status, preview: true, diagnostics: {}, state: "unavailable",
      blocking_reasons: ["vision_model_artifact_missing", "camera_ingest_disabled"], model_id: "model-A" }), status);
    await expect(page.getByText(/Prepare the detector on the local processing server \(model-A\)/)).toBeVisible();
    await expect(page.getByText(/Enable the streaming engine/)).toBeVisible();
    await expect(page.getByText("Local passage history")).toHaveCount(0);
    assert.deepEqual(calls, []);
  } finally { await page.close(); }
});

test("wall editor overlays only the chosen gate and qualified aggregates, then drops them on access revocation", async () => {
  const scope = "1".repeat(64);
  const requests = [];
  let denied = false;
  const config = {
    compositionId: "yard",
    element: { id: "wall-a", name: "West wall", props: { a: {x: 1, z: 1}, b: {x: 7, z: 9}, drawing_tolerance_m: 0.3, openings: [{ id: "gate-a", name: "Lane gate", kind: "door", center_m: 4, width_m: 2 }] } },
    elements: [{ type: "com.toposync.cameras.camera", props: { camera_id: "front" } }],
  };
  const page = await mount("WallPassageReviews", config, async (route, url) => {
    const path = url.pathname.split("/ingress/api/cameras/")[1];
    requests.push(path);
    if (path === "index") return route.fulfill({ json: { cameras: [{ id: "front", name: "Front" }, { id: "private", name: "Other camera" }] } });
    assert.equal(url.searchParams.get("composition_id"), "yard");
    assert.equal(url.searchParams.get("camera_id"), "front");
    if (path === "passage-profile") return route.fulfill({ json: { geometry_suggestions: [
      { barrier_id: "other", scope_id: "2".repeat(64), opening_id: "wrong", days: 8, passages: 15 },
      { barrier_id: "wall-a", scope_id: scope, opening_id: "gate-a", days: 4, passages: 8 },
    ] } });
    assert.equal(url.searchParams.get("scope_id"), scope);
    assert.equal(url.searchParams.get("barrier_id"), "wall-a");
    assert.equal(url.searchParams.get("opening_id"), "gate-a");
    if (denied) return route.fulfill({ status: 403, json: { detail: "Forbidden" } });
    if (path === "passage-profile/review/test") return route.fulfill({ json: { token: "t".repeat(32), seconds: 90 } });
    if (path === "passage-profile/review/test/finish") return route.fulfill({ json: { result: "in_opening" } });
    assert.equal(path, "passage-profile/review");
    return route.fulfill({ json: { ...config.element, barrier_id: "wall-a", barrier_name: "West wall", opening_name: "Lane gate",
      opening_id: "gate-a", scope_id: scope, days: 4, passages: 8, length_m: 10, start_m: 3, end_m: 5,
      drawing_tolerance_m: 0.3, source_id: "main", view_id: "fixed", category: "person", can_test: true,
      geometry_revision: "fixture", drawing_source: [[1,1],[7,9],0.3,[["gate-a","door",null,4,2,null]]], vertices: [{ x: 1, z: 1 }, { x: 7, z: 9 }],
      bins: [{ kind: "situated", start_m: 3, end_m: 5, passages: 14 }, { kind: "ambiguous", start_m: 2.5, end_m: 3.5, passages: 8 }],
    } });
  });
  try {
    assert.deepEqual(requests, []);
    await page.getByText("Review observed passages").click();
    await expect(page.getByText("Review the opening Lane gate in West wall.", { exact: false })).toBeVisible();
    await expect(page.getByText("wrong", { exact: false })).toHaveCount(0);
    await page.getByText("Review on the drawing").click();
    const plot = page.getByRole("img", { name: "Observed passages along West wall at Lane gate" });
    await expect(plot).toBeVisible();
    const band = await plot.locator('line[stroke="#25984b"]').evaluate(line => ["x1","x2","y1","y2"].map(k => Number(line.getAttribute(k))));
    assert.ok(band[1] > band[0] && band[3] > band[2]);
    assert.equal(await plot.locator('line[stroke-dasharray="3 2"]').count(), 1);
    await page.getByText("Counts by distance along the wall").click();
    await expect(page.getByText("2.5–3.5 m · Uncertain opening edge · 8 passages")).toBeVisible();
    if (process.env.TOPOSYNC_REVIEW_SCREENSHOT) await page.locator("figure").screenshot({ path: process.env.TOPOSYNC_REVIEW_SCREENSHOT });
    await page.getByRole("button", { name: "Start a test passage" }).click();
    await page.getByRole("button", { name: "Finish and compare" }).click();
    await expect(page.getByText("One qualified passage was located in this opening.")).toBeVisible();
    await page.evaluate(() => window.moveReviewEndpoint(2));
    await expect(plot).toHaveCount(0);
    await expect(page.getByText("The editor drawing differs", { exact: false })).toBeVisible();
    await page.evaluate(() => window.moveReviewEndpoint(1));
    await expect(plot).toBeVisible();
    denied = true;
    await page.evaluate(() => window.dispatchEvent(new Event("focus")));
    await expect(plot).toHaveCount(0);
    await expect(page.getByText("Access unavailable.")).toBeVisible();
  } finally { await page.close(); }
});
