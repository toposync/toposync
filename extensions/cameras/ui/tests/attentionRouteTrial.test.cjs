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
for (const filename of [
  "api/camerasApi.ts", "parsing.ts", "elements/CameraPanoramaMappingModal.tsx", "elements/cameraPanoramaStyles.ts",
  "elements/panoramaCoverage.ts", "elements/panoramaProjection.ts", "elements/PanoramaRouteTrial.tsx", "elements/useAttentionRouteTrial.ts",
  "settings/MappingRecovery.tsx",
]) {
  modules[path.parse(filename).name] = ts.transpileModule(fs.readFileSync(path.join(__dirname, "../src", filename), "utf8"), {
    compilerOptions: { module: ts.ModuleKind.CommonJS, target: ts.ScriptTarget.ES2022, jsx: ts.JsxEmit.React, esModuleInterop: true },
  }).outputText;
}

async function fixture(t, flags = {}) {
  const page = await browser.newPage({ viewport: { width: 380, height: 760 } });
  t.after(() => page.close());
  page.setDefaultTimeout(3500);
  await page.route("**/*", route => {
    if (route.request().isNavigationRequest()) return route.fulfill({ contentType: "text/html", body: '<div id="root"></div>' });
    if (flags.broken && route.request().url().endsWith("9arrival-zoom")) return route.fulfill({ status: 403 });
    if (new URL(route.request().url()).pathname.startsWith("/ingress/image/")) return route.fulfill({
      contentType: "image/svg+xml", body: '<svg xmlns="http://www.w3.org/2000/svg" width="128" height="72"/>',
    });
    return route.abort();
  });
  await page.goto("https://attention-route.test/");
  for (const name of ["react", "react-dom"]) {
    await page.addScriptTag({ path: path.join(path.dirname(require.resolve(name)), `umd/${name}.development.js`) });
  }
  await page.evaluate(({ modules, flags }) => {
    const cache = {
      react: React,
      "plugin-api": {
        resolveToposyncUrl: path => "/ingress" + path,
        fetchToposync: (path, init) => window.fetch("/ingress" + path, init),
      },
      SubModal: { SubModal: ({ children }) => React.createElement("div", { role: "dialog" }, children) },
    };
    const load = name => {
      name = name.split("/").pop();
      if (cache[name]) return cache[name];
      const exports = {};
      new Function("require", "exports", modules[name])(load, exports);
      return cache[name] = exports;
    };
    const { CameraPanoramaMappingModal } = load("CameraPanoramaMappingModal");
    const root = ReactDOM.createRoot(document.getElementById("root"));
    const artifact = { id: "artifact", revision: 1, compatible: true };
    const job = { id: "map", revision: 3, state: "ready", active: true, camera_id: "front", source_id: "wide",
      composition_id: "floor", element_id: "camera", points: [], updated_at: 1, source_panorama: artifact,
      solution: { type: "panorama_ray_plane_v1", quality: { status: "ready", reasons: [] }, support_polygon: [[0,0],[5,0],[5,5],[0,5]] },
      permissions: { map_validated: true, can_verify_aim: true } };
    const points = [{ id: "a", name: "A", revision: 2 }, { id: "b", name: "B", revision: 1 }];
    const catalog = { points, routes: [], running: false, recovery_required: false };
    const trials = Array.from({ length: 10 }, (_, i) => ({ id: String(i), status: "passed", outbound_seconds: 2 + i / 10,
      stages: ["home", "arrival", "return"].map(stage => ({ stage, elapsed_seconds: 2, commands: 1, center_error_pixels: 4, image_url: "/image/" + i + stage })) }));
    const route = { id: "first", revision: 10, home: points[0], sector: points[1],
      region: [{ x: 1, z: 1 }, { x: 2, z: 1 }, { x: 1, z: 2 }], status: "passed", consecutive_passes: 10, required_passes: 10, trials };
    if (flags.zoom) {
      catalog.zoom_sources = [{ id: "tele", name: "Tele" }];
      if (flags.several) catalog.zoom_sources.push({ id: "second", name: "Second" }, { id: "wide", name: "Wide" });
      route.zoom_source_id = "tele";
      for (const trial of trials) {
        trial.mechanical_passed = true;
        for (const stage of trial.stages) {
          stage.sector_bounds = { x: .25, y: .1, width: .3, height: .2 };
          stage.zoom = { source_id: "tele", status: "captured", elapsed_seconds: .75, person_visible: null,
            image_url: stage.image_url + "-zoom" };
          if (stage.stage === "arrival") Object.assign(stage.zoom, {
            candidate_confirmed: true, candidate_seconds: 1.3, usable_seconds: 2, candidate_image_url: stage.image_url + "-early",
          });
        }
      }
      if (flags.failedPhoto) trials.at(-1).stages[1].zoom = { source_id: "tele", status: "failed", reason: "zoom_capture_failed" };
      if (flags.wrongSource) trials.at(-1).stages[1].zoom.source_id = "other";
      if (flags.noSource) catalog.zoom_sources = [];
      if (flags.reference) {
        route.consecutive_passes = 2;
        route.trials = trials.slice(0, 2);
      }
    }
    if (flags.approve) catalog.routes.push(route);
    if (flags.running) {
      route.trials = [{ id: "existing-trial", status: "running", stages: [trials[0].stages[0]] }];
      route.status = "running";
      catalog.running = true;
      catalog.routes.push(route);
    }
    window.posts = [];
    window.fetch = async (url, options) => {
      const reply = (data, status = 200) => new Response(JSON.stringify(data), { status });
      if (url.endsWith("?element_id=camera")) return reply({ job, composition_id: "floor", active: { job_id: "map", revision: 3 },
        blockers: [], sources: [{ id: "wide", label: "Wide", panorama: artifact }] });
      if (flags.denied) return reply({}, 403);
      if (flags.recover) {
        if (!options.method) return reply({ ...job, stop_confirmed: Boolean(flags.stopped),
          navigation: { phase: "interrupted", physical_state: flags.stopped ? "stopped" : "unknown",
            can_return: true, verify_only: flags.verifyOnly } });
        window.posts.push({ url, body: JSON.parse(options.body) });
        return reply({ ...job, stop_confirmed: true, navigation: { phase: "complete", physical_state: "restored", can_return: false } });
      }
      if (!options.method) return reply(catalog);
      const body = JSON.parse(options.body);
      window.posts.push({ url, body });
      if (url.endsWith("/approve")) {
        route.status = "approved";
        if (body.zoom_gain_confirmed) route.zoom_gain_confirmed = true;
        return reply(route);
      }
      if (url.endsWith("/stop")) {
        catalog.running = false;
        route.status = route.trials[0].status = "interrupted";
        catalog.recovery_required = true;
        window.finish?.();
        return reply({ ok: true });
      }
      route.status = "running";
      route.trials = [{ id: body.idempotency_key, status: "running", stages: [] }];
      catalog.running = true;
      catalog.routes = [route];
      if (flags.disconnect) throw new Error("Lost response");
      await new Promise(resolve => { window.finish = resolve; });
      return reply(route);
    };
    const host = { ui: { NavigableViewport: () => null, Viewport2DReplica: ({ session }) => { window.session = session; return null; } } };
    window.render = (locale = "en") => root.render(React.createElement(CameraPanoramaMappingModal, {
      open: true, host, cameraId: "front", compositionId: "floor", element: { id: "camera", position: { x: 0, z: 0 } },
      onOpenSettings: (...args) => { window.recovery = args; },
      onClose: () => { window.closedAttempt = true; },
      i18n: { useI18n: () => ({ locale, t: (key, values) => key.endsWith("route_outbound_summary")
        ? [values.median, values.worst].join(" / ") : key.split(".").pop() }) },
    }));
    if (flags.recover) {
      root.render(React.createElement(load("MappingRecovery").MappingRecovery, {
        cameraId: "front", sourceId: "wide", target: { jobId: "map", compositionId: "floor", elementId: "camera" },
        disabled: false, onBusy: () => {}, i18n: { useI18n: () => ({ t: key => key.split(".").pop() }) },
      }));
    } else window.render();
  }, { modules, flags });
  if (!flags.recover) await page.getByText("route_title", { exact: true }).click();
  return page;
}

for (const disconnect of [false, true]) test(`one manual cycle, stop by original key, response ${disconnect ? "lost" : "pending"}`, async t => {
  const page = await fixture(t, { disconnect });
  const start = page.getByText("route_run", { exact: true });
  await page.getByLabel("route_home").selectOption("a");
  await page.getByLabel("route_sector").selectOption("b");
  await page.evaluate(() => {
    for (const [x, z] of [[1,1],[2,1],[1,2]]) window.session.onPointerEvent({ kind: "down", button: 0, world: { x, z } });
  });
  assert.equal(await start.isEnabled(), false);
  await page.getByRole("checkbox").check();
  await start.evaluate(button => { button.click(); button.click(); });
  await page.evaluate(() => window.render("pt-BR"));
  await page.getByLabel("route_images").waitFor();
  const [post] = await page.evaluate(() => window.posts);
  assert.equal(post.url, "/ingress/api/cameras/cameras/front/panorama/map/attention-routes/trials");
  assert.deepEqual(post.body.home, { id: "a", revision: 2 });
  assert.deepEqual(post.body.region, [{ x: 1, z: 1 }, { x: 2, z: 1 }, { x: 1, z: 2 }]);
  assert.equal(post.body.manual_check_confirmed, true);
  assert.equal("zoom_source_id" in post.body, false);
  assert.equal("zoom_reference" in post.body, false);
  await page.keyboard.press("Escape");
  assert.equal(await page.evaluate(() => Boolean(window.closedAttempt)), false);
  await page.getByText("stop_camera", { exact: true }).click();
  await page.getByText("open_recovery", { exact: true }).click();
  assert.deepEqual(await page.evaluate(() => window.recovery), ["wide", "map"]);
  const posts = await page.evaluate(() => window.posts);
  assert.equal(posts.length, 2);
  assert.equal(posts[1].url, post.url + "/" + post.body.idempotency_key + "/stop");
  assert.equal(await start.isEnabled(), false);
});

test("approval requires separate confirmation and uses the certified route revision", async t => {
  const page = await fixture(t, { approve: true });
  await page.getByLabel("route_choice").selectOption("first");
  await page.getByLabel("route_images").selectOption("2");
  assert.equal(await page.getByText("2.45 / 2.9", { exact: true }).count(), 1);
  assert.equal(await page.locator(".cameraRouteImages img").first().getAttribute("src"), "/ingress/image/2home");
  const approve = page.getByText("route_approve", { exact: true });
  assert.equal(await approve.isEnabled(), false);
  await page.getByRole("checkbox").check();
  await approve.click();
  await page.getByText("route_approved", { exact: true }).waitFor();
  assert.deepEqual(await page.evaluate(() => window.posts), [{
    url: "/ingress/api/cameras/cameras/front/panorama/map/attention-routes/first/approve",
    body: { revision: 10, coverage_confirmed: true },
  }]);
});

test("telephoto comparison requires a selected source and fresh manual confirmation after a change", async t => {
  const page = await fixture(t, { zoom: true, several: true });
  await page.getByLabel("route_home").selectOption("a");
  await page.getByLabel("route_sector").selectOption("b");
  await page.evaluate(() => {
    for (const [x, z] of [[1,1],[2,1],[1,2]]) window.session.onPointerEvent({ kind: "down", button: 0, world: { x, z } });
  });
  const manual = page.getByLabel("route_manual_check");
  await manual.check();
  await page.getByLabel("route_compare_zoom").check();
  assert.equal(await manual.isEnabled(), false);
  const source = page.getByLabel("route_zoom_source");
  assert.equal(await source.inputValue(), "");
  assert.equal(await source.locator("option").count(), 3);
  await source.selectOption("tele");
  await manual.check();
  await source.selectOption("second");
  assert.equal(await manual.isChecked(), false);
  await manual.check();
  const start = page.getByText("route_run", { exact: true });
  await start.click();
  const [post] = await page.evaluate(() => window.posts);
  assert.equal(post.body.zoom_source_id, "second");
  assert.equal("zoom_reference" in post.body, false);
  await page.getByText("stop_camera", { exact: true }).click();
});

test("one telephoto source stays opt-in and can be removed without changing the legacy payload", async t => {
  const page = await fixture(t, { zoom: true });
  const compare = page.getByLabel("route_compare_zoom");
  assert.equal(await compare.isChecked(), false);
  await compare.check();
  assert.equal(await page.getByLabel("route_zoom_source").inputValue(), "tele");
  await compare.uncheck();
  assert.equal(await page.getByLabel("route_zoom_source").count(), 0);
  assert.deepEqual(await page.evaluate(() => window.posts), []);
});

test("telephoto review displays paired photos, optional early evidence and a separate gain decision", async t => {
  const page = await fixture(t, { zoom: true, approve: true });
  await page.getByLabel("route_choice").selectOption("first");
  await page.getByLabel("route_images").selectOption("3");
  const figures = page.locator(".cameraRouteImages figure");
  assert.equal(await figures.count(), 3);
  for (const [index, stage] of ["home", "arrival", "return"].entries()) {
    const images = figures.nth(index).locator("img");
    assert.equal(await images.count(), 2);
    assert.equal(await images.first().getAttribute("src"), "/ingress/image/3" + stage);
    assert.equal(await images.last().getAttribute("src"), "/ingress/image/3" + stage + "-zoom");
  }
  await page.waitForFunction(() => document.querySelector(".cameraRouteImages img").style.transform.includes("scale"));
  assert.equal(await figures.first().locator("img").last().evaluate(image => image.style.transform), "");
  for (const width of [380, 1280]) {
    await page.setViewportSize({ width, height: 760 });
    assert.equal(await page.locator(".cameraRoutePanel").evaluate(panel => panel.scrollWidth - panel.clientWidth), 0);
    const sizes = await page.locator(".cameraRoutePhoto").evaluateAll(photos =>
      photos.map(photo => [photo.clientWidth, photo.clientHeight]));
    assert.ok(sizes[0][0] > 0 && sizes[0][1] > 0);
    assert.deepEqual(sizes, Array(6).fill(sizes[0]));
  }
  await page.getByLabel("route_zoom_crop").uncheck();
  assert.equal(await figures.first().locator("img").first().evaluate(image => image.style.transform), "");
  assert.equal(await page.getByText("route_zoom_early").getAttribute("href"), "/ingress/image/3arrival-early");
  const approve = page.getByText("route_approve", { exact: true });
  await page.getByLabel("route_coverage_check").check();
  assert.equal(await approve.isEnabled(), false);
  await page.getByLabel("route_zoom_gain_check").check();
  await approve.click();
  await page.getByText("route_approved", { exact: true }).waitFor();
  await page.getByText("route_zoom_gain_confirmed", { exact: true }).waitFor();
  assert.deepEqual(await page.evaluate(() => window.posts), [{
    url: "/ingress/api/cameras/cameras/front/panorama/map/attention-routes/first/approve",
    body: { revision: 10, coverage_confirmed: true, zoom_gain_confirmed: true },
  }]);
});

test("reviewed reference is bound to the chosen trial only on explicit submission", async t => {
  const page = await fixture(t, { zoom: true, approve: true, reference: true });
  await page.getByLabel("route_choice").selectOption("first");
  const reference = page.getByLabel("route_zoom_reference");
  await reference.check();
  await page.getByLabel("route_images").selectOption("0");
  assert.equal(await reference.isChecked(), false);
  await reference.check();
  assert.deepEqual(await page.evaluate(() => window.posts), []);
  await page.getByLabel("route_manual_check").check();
  await page.getByText("route_run", { exact: true }).click();
  const [post] = await page.evaluate(() => window.posts);
  assert.equal(post.body.zoom_source_id, "tele");
  assert.deepEqual(post.body.zoom_reference, { revision: 10, trial_id: "0" });
  await page.getByText("stop_camera", { exact: true }).click();
});

for (const failure of ["failedPhoto", "wrongSource", "noSource"]) test(`no telephoto approval with ${failure}`, async t => {
  const page = await fixture(t, { zoom: true, approve: true, [failure]: true });
  await page.getByLabel("route_choice").selectOption("first");
  assert.equal(await page.getByText("route_approve", { exact: true }).isEnabled(), false);
  assert.equal(await page.getByLabel("route_zoom_gain_check").count(), 0);
  assert.equal(await page.getByText("route_mechanical_pass", { exact: true }).count(), 1);
  assert.equal(await page.locator(".cameraRouteImages img").count(), failure === "noSource" ? 6 : 5);
  // Removing a source disables approval, but the previously authorized historical images still belong to the trial.
  assert.equal(await page.getByText("route_zoom_early").count(), failure === "noSource" ? 1 : 0);
  assert.deepEqual(await page.evaluate(() => window.posts), []);
});

test("an unreadable telephoto photo prevents approval even if its metadata passed", async t => {
  const page = await fixture(t, { zoom: true, approve: true, broken: true });
  await page.getByLabel("route_choice").selectOption("first");
  await page.getByText("route_photo_unavailable", { exact: true }).waitFor();
  await page.getByText("error_zoom_review_required", { exact: true }).waitFor();
  assert.equal(await page.getByLabel("route_zoom_gain_check").count(), 0);
  await page.getByLabel("route_images").selectOption("2");
  assert.equal(await page.getByText("route_approve", { exact: true }).isEnabled(), false);
  assert.deepEqual(await page.evaluate(() => window.posts), []);
});

test("an existing trial is observed without submitting it again, and can be stopped by its own key", async t => {
  const page = await fixture(t, { running: true });
  await page.getByText("route_progress_home", { exact: true }).waitFor();
  assert.deepEqual(await page.evaluate(() => window.posts), []);
  assert.equal(await page.getByText("view_active", { exact: true }).isEnabled(), false);
  await page.getByText("stop_camera", { exact: true }).click();
  await page.getByText("open_recovery", { exact: true }).waitFor();
  assert.deepEqual(await page.evaluate(() => window.posts), [{
    url: "/ingress/api/cameras/cameras/front/panorama/map/attention-routes/trials/existing-trial/stop",
    body: { revision: 3 },
  }]);
});

test("access denied exposes neither images nor enabled controls", async t => {
  const page = await fixture(t, { denied: true });
  await page.getByText("error_route_permission", { exact: true }).waitFor();
  assert.equal(await page.getByText("route_run", { exact: true }).isEnabled(), false);
  assert.equal(await page.locator(".cameraRouteImages img").count(), 0);
  assert.deepEqual(await page.evaluate(() => window.posts), []);
});

test("interrupted recovery checks framing only after explicit confirmation and never requests a move", async t => {
  const page = await fixture(t, { recover: true });
  await page.getByText("stop_unconfirmed", { exact: true }).waitFor();
  assert.equal(await page.getByText("return_camera_framing", { exact: true }).count(), 0);
  const verify = page.getByText("verify_return", { exact: true });
  page.once("dialog", dialog => dialog.dismiss());
  await verify.click();
  assert.deepEqual(await page.evaluate(() => window.posts), []);
  page.once("dialog", dialog => dialog.accept());
  await verify.click();
  await page.getByText("camera_framing_restored", { exact: true }).waitFor();
  assert.deepEqual(await page.evaluate(() => window.posts), [{
    url: "/ingress/api/cameras/cameras/front/panorama/map/return-framing?verify_only=true",
    body: { revision: 3 },
  }]);
});

for (const verifyOnly of [true, false]) test(`stopped recovery respects verify_only=${verifyOnly}`, async t => {
  const page = await fixture(t, { recover: true, stopped: true, verifyOnly });
  await page.getByText("verify_return", { exact: true }).waitFor();
  assert.equal(await page.getByText("return_camera_framing", { exact: true }).count(), verifyOnly ? 0 : 1);
  assert.deepEqual(await page.evaluate(() => window.posts), []);
});
