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
for (const file of [
  "api.ts", "translations.ts", "styles.ts", "settings/PtzAttentionWizard.tsx",
  "settings/PanoramaAttentionFields.tsx", "settings/SubModal.tsx", "settings/ArrivalFramingNotice.tsx",
  "settings/PhysicalStatusNotice.tsx", "settings/PtzAttentionSettingsPanel.tsx", "operators/PtzAttentionRequestPanel.tsx",
]) {
  const source = fs.readFileSync(path.join(__dirname, "../src", file), "utf8");
  const expose = file.endsWith("SettingsPanel.tsx") ? "\nexport { DecisionReview, SessionCockpit, latestStatus };" : "";
  modules[path.parse(file).name] = ts.transpileModule(source + expose, {
    compilerOptions: { target: ts.ScriptTarget.ES2022, module: ts.ModuleKind.CommonJS, jsx: ts.JsxEmit.React, esModuleInterop: true },
  }).outputText;
}

const binding = { job_id: "map/1", route_id: "main", route_revision: 11 };
async function fixture(t, flags = {}) {
  const page = await browser.newPage({ viewport: { width: 375, height: 750 } });
  t.after(() => page.close());
  page.setDefaultTimeout(3500);
  await page.route("**/*", route => route.abort());
  await page.setContent('<div id="root"></div>');
  for (const name of ["react", "react-dom"]) {
    await page.addScriptTag({ path: path.join(path.dirname(require.resolve(name)), "umd/" + name + ".development.js") });
  }
  await page.evaluate(({ modules, flags, binding }) => {
    const cache = { react: React, "react-dom": ReactDOM };
    function load(request) {
      const id = request.split("/").pop();
      if (cache[id]) return cache[id];
      const exports = {};
      new Function("require", "exports", modules[id])(load, exports);
      return cache[id] = exports;
    }
    load("styles").installPtzAttentionStyles();
    const locale = flags.locale || "en";
    const translations = load("translations").ptzAttentionTranslations[locale];
    const t = (key, args, fallback) => (translations[key] || fallback || key)
      .replace(/{{(\w+)}}/g, (_, key) => args?.[key] ?? "");
    const root = ReactDOM.createRoot(document.querySelector("#root"));
    if (flags.decisions) {
      root.render(React.createElement(load("PtzAttentionSettingsPanel").DecisionReview, {
        t, locale, camera: null, decisions: flags.decisions.map((value, id) => ({
          id, created_at: 1700000000, state: "IDLE", ...value,
        })),
      }));
      return;
    }
    const [home, sector] = [{ id: "a", revision: 3, name: "Home A" }, { id: "b", revision: 4, name: "<img> South" }];
    const route = { id: "main", status: "approved", home, sector, zoom_source_id: "tele", zoom_gain_confirmed: true, revision: 11 };
    const catalog = {
      running: false, recovery_required: !!flags.pending, points: [home, sector], zoom_sources: [{ id: "tele", name: "Zoom" }],
      routes: [route, { ...route, id: "old", status: "stale" }, { ...route, id: "pending", status: "passed" },
        { ...route, id: "unproven", zoom_gain_confirmed: false }, { ...route, id: "wrong", home: { ...home, revision: 1 } }],
    };
    window.requests = [];
    window.validated = [];
    const api = { fetch: async (url, options) => {
      window.requests.push([options.method || "GET", "/ingress" + url]);
      if (flags.operator) {
        if (url.endsWith("/catalog")) return new Response(JSON.stringify({ services }));
        if (url.endsWith("/profiles")) return new Response(JSON.stringify({ profiles: [initialProfile,
          { id: "legacy", name: "Old preset" }, { id: "floor", panorama_element_id: "id", name: "Floor" }] }));
        if (url.endsWith("/status")) return new Response(JSON.stringify({ devices: [] }));
      }
      if (url.endsWith("/optical-points")) {
        if (flags.delay) await new Promise(resolve => { window.release = resolve; });
        const point = { binding_id: "a", revision: 3, zoom_source_id: "tele", camera_id: "front/camera",
          areas: [{ id: "street", name: "Street <img>" }], source_id: "wide", recovery_required: false,
          qualified: !flags.unqualified };
        return new Response(JSON.stringify({ running: false, recovery_required: !!flags.pending,
          bindings: [point, { ...point, source_id: "other" }, { ...point, areas: [] }, { ...point, revision: 0 },
            { ...point, zoom_source_id: "wide" }, { ...point, zoom_source_id: "offline" }] }),
          { status: flags.denied ? 403 : 200 });
      }
      if (flags.delay && url.includes("map%2F1")) await new Promise(resolve => { window.release = resolve; });
      return new Response(JSON.stringify(catalog), { status: flags.denied || url.includes("map%2F2") ? 403 : 200 });
    } };
    const camera = { id: "front/camera", enabled: true, actuator_id: "front/camera", name: "Front", views: [],
      permissions: { configure: true, control: true }, sources: [{ id: "wide", kind: "video", has_ptz: true, enabled: true }],
      panorama_mappings: [1, 2].map(n => ({
        composition_id: "floor" + n, composition_name: "Floor " + n, element_id: "camera", source_id: "wide",
        ready: true, applies: true, job_id: "map/" + n, revision: 5,
      })),
    };
    if (flags.optical) camera.sources.push({ id: "tele", kind: "video", name: "Zoom", enabled: true });
    const initialProfile = { id: "front", name: "Profile", camera_id: camera.id, source_id: "wide", ptz_device_id: camera.id,
      composition_id: "floor1", panorama_element_id: "camera", home_target: { x: 1, z: 1 }, eligible_view_ids: [],
      attention_region: [{ x: 0, z: 0 }, { x: 4, z: 0 }, { x: 0, z: 4 }], operator_managed: !!flags.managed,
      mode: "live_panorama", follow_view_updates: true, equal_priority_policy: "newest_confirmed",
      same_head_observer_acknowledged: false, candidate_confirm_seconds: 2, stale_timeout_seconds: 12,
      min_focus_seconds: 3, max_focus_seconds: 60,
      event_policies: ["person", "car"].map(event_type => ({ event_type, enabled: true, priority: 0,
        route: flags.stale ? { ...binding, route_revision: 10 } : null })),
    };
    if (flags.opticalProfile) Object.assign(initialProfile, {
      optical_point: { binding_id: "a", revision: flags.validBinding ? 3 : 2, zoom_source_id: "tele" },
      composition_id: "", panorama_element_id: "", home_target: null, attention_region: [],
      follow_view_updates: false, equal_priority_policy: "keep_current", same_head_observer_acknowledged: true,
    });
    if (flags.existingFocus) initialProfile.event_focus = { min_redirect_seconds: 30 };
    const services = { "cameras.panorama.check_optical_point": !!flags.optical,
      "cameras.panorama.adopt_optical_focus": !!flags.supportsFocus,
      "cameras.panorama.abandon_optical_focus": !!flags.supportsFocus,
      "cameras.panorama.return_optical_focus": !!flags.supportsFocus };
    if (flags.missingService) delete services["cameras.panorama." + flags.missingService + "_optical_focus"];
    if (flags.operator) {
      const panel = load("PtzAttentionRequestPanel").createPtzAttentionRequestOperatorPanel(api);
      const updateConfig = patch => {
        window.config = { ...window.config, ...patch };
        root.render(panel.render({ config: window.config, i18n: { useI18n: () => ({ t, locale }) },
          showAdvanced: true, updateConfig }));
      };
      updateConfig({ target_member_role: "legacy", composition_id: "floor", hold_after_close_seconds: 0 });
      return;
    }
    if (flags.cockpit) {
      const { SessionCockpit, latestStatus } = load("PtzAttentionSettingsPanel");
      const focus = { camera_id: camera.id, source_id: "wide", event_key: "event:A", event_id: "A", subject_id: "person-2",
        area_id: "Rua", panorama_point: { x: .6, y: .4 }, last_confirmed_at: 1700000000,
        stale: false, reason: "optical_point_ready", observed_seconds: 3.25, redirect_remaining_seconds: 7.2 };
      let status = null;
      window.showSession = (generated_at, patch = {}) => {
        status = latestStatus(status, { generated_at, devices: [{ profile_id: "front", state: "FOCUSED", movements_last_minute: 0,
          active_event_key: "event:A", event_focus: { ...focus, ...patch } }] });
        root.render(React.createElement(SessionCockpit, {
          t, locale, camera, profile: { ...initialProfile, max_movements_per_minute: 6 }, bindingReady: true,
          session: status.devices[0], latestDecision: { action: "route_blocked", created_at: 1700000001,
            event_key: "event:B", details: { kind: "optical_point", subject_id: "car-246" } },
        }));
      };
      showSession(2);
      return;
    }
    root.render(React.createElement(load("PtzAttentionWizard").PtzAttentionWizard, {
      api, open: true, catalog: { cameras: [camera], permissions: { configure: true }, services },
      i18n: { useI18n: () => ({ t, locale }) }, existingProfiles: [initialProfile], initialProfile,
      onClose: () => {}, onValidate: async profile => { window.validated.push(profile); return { ok: true, issues: [] }; },
      onSave: async profile => { window.saved = JSON.parse(JSON.stringify(profile)); },
    }));
  }, { modules, binding, flags });
  if (!flags.decisions && !flags.cockpit && !flags.operator) await page.getByRole("button", { name: "Next" }).click();
  return page;
}

test("one approved revision per event, explicit acknowledgement and safe execution defaults", async t => {
  const page = await fixture(t);
  const policy = page.locator("fieldset select");
  await policy.first().selectOption({ index: 1 });
  assert.equal(await policy.first().locator("option").count(), 2);
  assert.equal(await page.locator("img").count(), 0);
  assert.equal(await page.getByLabel(/Follow updates/).isDisabled(), true);
  const next = page.getByRole("button", { name: "Next" });
  await next.click();
  await page.getByRole("alert").getByText(/Review the routes/).waitFor();
  await policy.last().selectOption({ index: 1 });
  await next.click();
  await page.getByText(/Acknowledge the shared observer/).waitFor();
  await page.getByLabel(/I confirm the same camera/).check();
  await next.click();
  const priority = page.getByLabel(/When priorities are equal/);
  assert.equal(await priority.inputValue(), "keep_current");
  assert.equal(await priority.isDisabled(), true);
  await next.click();
  assert.equal(await page.getByRole("radio", { name: /Disabled/ }).isDisabled(), true);
  await page.getByRole("button", { name: "Save profile" }).click();
  await page.waitForFunction(() => window.saved);
  const saved = await page.evaluate(() => window.saved);
  assert.deepEqual(saved.event_policies.map(item => item.route), [binding, binding]);
  assert.equal(saved.mode, "shadow");
  assert.equal(saved.follow_view_updates, false);
  assert.equal("event_focus" in saved, false);
  assert.equal(saved.same_head_observer_acknowledged, true);
  assert.deepEqual(await page.evaluate(() => window.requests),
    [["GET", "/ingress/api/cameras/cameras/front%2Fcamera/panorama/map%2F1/attention-routes"]]);
});

test("changed approval is never rebound silently", async t => {
  const page = await fixture(t, { stale: true });
  await page.getByText(/Choose a home/).waitFor();
  const options = page.locator("fieldset select").first();
  assert.match(await options.inputValue(), /,10\]$/);
  await page.getByRole("button", { name: "Next" }).click();
  await page.getByRole("alert").waitFor();
  assert.deepEqual(await page.evaluate(() => window.validated), []);
});

test("late results cannot cross mappings or restore a denied selection", async t => {
  const page = await fixture(t, { delay: true });
  await page.waitForFunction(() => Boolean(window.release));
  await page.getByLabel("Panorama mapping").selectOption({ index: 2 });
  await page.getByText(/do not have access/).waitFor();
  await page.evaluate(() => window.release());
  assert.equal(await page.locator("fieldset select").first().isDisabled(), true);
  assert.equal(await page.locator("fieldset select").first().locator("option").count(), 1);
  assert.equal(await page.evaluate(() => window.requests.length), 2);
});

test("operator-managed profiles never load a route catalog", async t => {
  const page = await fixture(t, { managed: true });
  await page.getByLabel("Panorama mapping").waitFor();
  assert.equal(await page.locator("fieldset select").count(), 0);
  assert.deepEqual(await page.evaluate(() => window.requests), []);
});

test("pending return prevents choosing a route", async t => {
  const page = await fixture(t, { pending: true });
  await page.getByText(/pending return/).waitFor();
  assert.equal(await page.locator("fieldset select").first().isDisabled(), true);
});

for (const unqualified of [false, true]) test(`optical mode keeps identity only, qualification ${!unqualified}`, async t => {
  const page = await fixture(t, { optical: true, stale: true, unqualified });
  await page.getByLabel("How to aim").selectOption("optical");
  const pair = page.getByRole("combobox", { name: "Home and zoom", exact: true });
  await pair.selectOption({ index: 1 });
  assert.equal(await pair.locator("option").count(), 2);
  await page.getByText(/Street <img>/).waitFor();
  assert.equal(await page.locator("img").count(), 0);
  assert.equal(await page.getByLabel("Panorama mapping").count(), 0);
  const next = page.getByRole("button", { name: "Next" });
  await next.click();
  await page.getByText(/Acknowledge the shared observer/).waitFor();
  await page.getByLabel(/I confirm the same camera/).check();
  await next.click();
  assert.equal(await page.getByLabel(/When priorities are equal/).isDisabled(), true);
  await next.click();
  const live = page.getByRole("radio", { name: /Live movement/ });
  assert.equal(await live.isDisabled(), unqualified);
  assert.equal(await page.getByRole("radio", { name: /Disabled/ }).isDisabled(), false);
  if (!unqualified) await live.check();
  await page.getByRole("button", { name: "Save profile" }).click();
  await page.waitForFunction(() => window.saved);
  const saved = await page.evaluate(() => window.saved);
  assert.deepEqual(saved.optical_point, { binding_id: "a", revision: 3, zoom_source_id: "tele" });
  assert.ok(saved.event_policies.every(policy => !policy.route && !policy.preferred_view_id));
  assert.equal(saved.mode, unqualified ? "shadow" : "live_panorama");
  assert.equal("event_focus" in saved, false);
  assert.equal(saved.follow_view_updates, false);
  assert.ok(!saved.home_target && !saved.panorama_element_id && !saved.composition_id && !saved.attention_region.length);
  assert.deepEqual((await page.evaluate(() => window.requests)).at(-1),
    ["GET", "/ingress/api/cameras/cameras/front%2Fcamera/sources/wide/optical-points"]);
});

for (const flag of ["staleBinding", "denied", "pending", "unsupported"]) test(`optical edit never falls back on ${flag}`, async t => {
  const page = await fixture(t, { opticalProfile: true, optical: flag !== "unsupported", [flag]: true });
  await page.getByRole("button", { name: "Next" }).click();
  await page.getByRole("alert").getByText(/current home and zoom/).waitFor();
  assert.equal(await page.getByLabel("Panorama mapping").count(), 0);
  assert.deepEqual(await page.evaluate(() => window.validated), []);
  assert.equal(await page.evaluate(() => window.requests.length), flag === "unsupported" ? 0 : 1);
});

test("event focus is opt-in and keeps an explicit redirect interval independent from movement budgets", async t => {
  const page = await fixture(t, { optical: true, opticalProfile: true, validBinding: true, supportsFocus: true });
  await page.getByText(/Street <img>/).waitFor();
  const next = page.getByRole("button", { name: "Next" });
  await next.click();
  const toggle = page.getByLabel("Keep the event in view until it ends");
  assert.equal(await toggle.isChecked(), false);
  await toggle.check();
  const interval = page.getByLabel(/Minimum interval between redirects/);
  assert.equal(await interval.inputValue(), "10");
  await interval.fill("4000");
  assert.equal(await interval.inputValue(), "3600");
  await interval.fill("0");
  await next.click();
  await page.getByText("Minimum interval of 0 s").waitFor();
  await page.getByRole("button", { name: "Save profile" }).click();
  await page.waitForFunction(() => window.saved);
  const saved = await page.evaluate(() => window.saved);
  assert.deepEqual(saved.event_focus, { min_redirect_seconds: 0 });
  assert.equal(saved.mode, "shadow");
  assert.equal(saved.equal_priority_policy, "keep_current");
  assert.equal(saved.follow_view_updates, false);
});

for (const missingService of ["return", "abandon", "adopt"]) test(`event focus requires the ${missingService} service`, async t => {
  const page = await fixture(t, { optical: true, opticalProfile: true, validBinding: true, existingFocus: true,
    supportsFocus: true, missingService });
  await page.getByText(/Street <img>/).waitFor();
  const next = page.getByRole("button", { name: "Next" });
  await next.click();
  assert.equal(await page.getByLabel(/Minimum interval between redirects/).isDisabled(), true);
  await next.click();
  await page.getByRole("alert").getByText(/Update Cameras/).waitFor();
  await page.getByLabel("Keep the event in view until it ends").click();
  await page.getByLabel(/Minimum interval between redirects/).waitFor({ state: "detached" });
  await next.click();
  await page.getByRole("button", { name: "Save profile" }).click();
  await page.waitForFunction(() => window.saved);
  assert.equal(await page.evaluate(() => "event_focus" in window.saved), false);
});

test("an optical operator selects the profile without a map, legacy member or implicit hold override", async t => {
  const page = await fixture(t, { operator: true, optical: true, opticalProfile: true, existingFocus: true, supportsFocus: true });
  const selector = page.getByLabel("Attention profile");
  await selector.selectOption("front");
  await page.getByText(/Minimum interval of 30 s/).waitFor();
  assert.equal(await page.getByText("World envelope").count(), 0);
  assert.equal(await page.getByText("Old preset").count(), 0);
  const config = await page.evaluate(() => window.config);
  assert.equal(config.profile_id, "front");
  assert.equal(config.composition_id, "");
  assert.equal(config.target_member_role, "");
  assert.equal(config.hold_after_close_seconds, 0);
  assert.equal(config.hold_after_interior_seconds, undefined);
  assert.equal(await page.evaluate(() => requests.every(([method]) => method === "GET")), true);
});

test("cockpit keeps event A while B is rejected, excludes older status and marks lost confirmation", async t => {
  const page = await fixture(t, { cockpit: true, locale: "pt-BR", opticalProfile: true, existingFocus: true });
  const notice = page.getByRole("status").filter({ hasText: "person-2" });
  await notice.waitFor();
  assert.match(await notice.innerText(), /Foco por evento · A/);
  assert.match(await notice.innerText(), /Observado por 3 s/);
  assert.match(await notice.innerText(), /Intervalo mínimo de 30 s · Restam 8 s/);
  assert.match(await notice.innerText(), /Mira viável/);
  assert.doesNotMatch(await notice.innerText(), /car-246/);
  await page.getByText(/car-246/).waitFor();
  await page.evaluate(() => showSession(1, { subject_id: "car-246" }));
  await page.evaluate(() => showSession(3, { stale: true }));
  await notice.getByText(/Última posição confirmada/).waitFor();
  await page.evaluate(() => showSession(4, { event_key: "event:B" }));
  await notice.waitFor({ state: "detached" });
  assert.deepEqual(await page.evaluate(() => requests), []);
});

test("a held view is not reported as a failed return and a guard photo does not imply a trip", async t => {
  const page = await fixture(t, { locale: "pt-BR", decisions: [
    { action: "focus_acquired", reason: "event_focus_arrived", details: { kind: "optical_point", commands: 1,
      movement_observed: true, arrival_verified: true, photo_verified: false, photo_reason: "zoom_capture_failed",
      return_pending: true, return_verified: false } },
    { action: "focus_acquired", reason: "guard_photo_verified", details: { kind: "optical_point",
      commands: 0, photo_verified: true, return_verified: false } },
    { action: "focus_ended", reason: "route_return_verified", details: { kind: "optical_point",
      commands: 2, return_verified: true, return_pending: false } },
  ] });
  await page.getByText(/Enquadramento mantido até a hora de voltar/).waitFor();
  await page.getByText(/Foto confirmada na Guarda/).waitFor();
  await page.getByText(/Volta à Guarda confirmada/).waitFor();
  assert.equal(await page.getByText(/Volta à Guarda sem confirmação/).count(), 0);
  assert.equal(await page.getByText(/Chegada ao ponto confirmada/).count(), 1);
});

test("optical decision separates prediction, movement, photo and return", async t => {
  const page = await fixture(t, { locale: "pt-BR", decisions: [
    { action: "route_preparing", details: { kind: "optical_point", decision: "move", area_id: "Rua",
      guard_coverage: .66, target_coverage: 1, panorama_point: { x: .5, y: .42 }, subject_category: "person", subject_id: "23" } },
    { action: "route_completed", details: { kind: "optical_point", decision: "guard", commands: 0, photo_verified: true } },
    { action: "route_blocked", details: { kind: "optical_point", commands: 2, movement_observed: false,
      return_verified: false, photo_verified: false, recovery_required: true } },
  ] });
  await page.getByText("Mira solicitada").waitFor();
  await page.getByText(/Rua · Pessoa · 23 · Panorâmica · X 50%, Y 42%/).waitFor();
  await page.getByText(/prevista na Guarda 66%.*prevista na mira 100%/).waitFor();
  await page.getByText(/Nenhum comando de posição.*Foto no zoom confirmada/).waitFor();
  await page.getByText(/Deslocamento sem confirmação.*Foto no zoom sem confirmação/).waitFor();
  assert.equal(await page.getByText(/Volta à Guarda confirmada|Deslocamento observado/).count(), 0);
});

test("decisions separate a kept view, arrival, verified return and no command", async t => {
  const page = await fixture(t, { locale: "pt-BR", decisions: [
    { action: "route_blocked", reason: "manual_view_preserved", details: {} },
    { action: "route_blocked", reason: "route_home_already_covers", details: { commands: 0, return_verified: false } },
    { action: "route_completed", details: { route_id: "route", commands: 2, arrival_verified: true, return_verified: true } },
    { action: "route_blocked", details: { route_id: "<img>", commands: 1, arrival_verified: true, return_verified: false } },
  ] });
  await page.getByText(/Vista manual preservada/).waitFor();
  assert.equal(await page.getByText(/Volta à Guarda confirmada/).count(), 1);
  assert.equal(await page.getByText(/Volta à Guarda sem confirmação/).count(), 1);
  assert.equal(await page.getByText(/Nenhum comando de posição/).count(), 1);
  assert.equal(await page.getByText(/Chegada confirmada/).count(), 2);
  assert.equal(await page.locator("img").count(), 0);
});
