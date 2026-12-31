const { test, expect } = require("@playwright/test");
const { deferred } = require("./fixtures/composition");

const notice = page => page.locator(".extensionActivationNotice");
const retry = page => notice(page).getByRole("button", { name: /^(Retry|Tentar novamente)$/ });
const panel = (page, name) => page.getByRole("button", { name: new RegExp("^" + name + "\\b") });
const ingress = "/ingress/isolated";

function extension(scope, file = scope + ".js") {
  return {
    id: "com.toposync." + scope, name: scope, version: "1",
    frontend: {
      kind: "module-federation", remote_entry_url: "/activation-assets/" + file,
      scope, module: "./activate",
    },
  };
}

function container(scope, activate, init = "") {
  return "window." + scope + " = {" +
    "async init() { window.initCalls.push('" + scope + "');" + init + "}," +
    "async get() { window.modules.push('" + scope + "'); return () => ({" +
      "async activate(host) { window.activations.push('" + scope + "');" + activate + "}" +
    "}); }};";
}

function registerPanel(name) {
  return "host.registerSettingsPanel({ id: '" + name + "', name: '" + name + "', render: () => null });";
}

async function open(page, catalog, scripts, { locale = "en", prefix = "", critical = [] } = {}) {
  const state = { catalogReads: 0, requests: [], errors: [], outside: [], probe: 0 };
  page.on("pageerror", error => state.errors.push(error.message));
  await page.addInitScript(({ prefix, locale }) => {
    localStorage.setItem("toposync.locale", locale);
    localStorage.setItem("toposync.render_mode.v1", "2d");
    window.__TOPOSYNC_PUBLIC_BASE_PATH__ = prefix;
    window.activations = [];
    window.modules = [];
    window.initCalls = [];
  }, { prefix, locale });
  const space = { id: "fixture", name: "Fixture", elements: critical.map(name => ({
    id: name, name, type: "com.toposync." + name + ".fixture",
    props: {}, position: { x: 0, y: 0, z: 0 }, rotation: { x: 0, y: 0, z: 0 },
  })) };
  const reads = {
    "/api/auth/status": { mode: "bypass", authenticated: true },
    "/api/settings/diagnostics": { state: "ok", can_manage: true },
    "/api/settings": { core: {}, extensions: {} },
    "/api/compositions": { active_composition_id: space.id, compositions: [space] },
    "/api/composition": space,
    "/api/notifications/count": { total: 0, by_priority: {}, unread_total: 0, unread_by_priority: {} },
  };
  if (prefix) {
    // Simulate the proxy stripping the public prefix for the document and
    // all subsequent chunks. API and remote scripts are intercepted below.
    await page.setExtraHTTPHeaders({ "x-ingress-path": prefix });
    await page.route("**" + prefix + "/**", async route => {
      const url = new URL(route.request().url());
      url.pathname = url.pathname.slice(prefix.length);
      await route.fulfill({ response: await route.fetch({ url: url.href }) });
    });
  }
  await page.route("**/api/**", async route => {
    const pathname = new URL(route.request().url()).pathname;
    if (!pathname.startsWith(prefix + "/api/")) state.outside.push(pathname);
    const path = pathname.slice(prefix.length);
    if (path === "/api/extensions") {
      state.catalogReads++;
      if (typeof catalog === "function") return catalog(route, state.catalogReads);
      return route.fulfill({ json: catalog });
    }
    if (path === "/api/probe") state.probe++;
    if (path === "/api/notifications/stream") return route.fulfill({ status: 204 });
    return route.fulfill({ json: reads[path] ?? {} });
  });
  await page.route("**/activation-assets/**", async route => {
    const pathname = new URL(route.request().url()).pathname;
    state.requests.push(pathname);
    const response = scripts[pathname.split("/").pop()];
    if (typeof response === "function") return response(route, state.requests.filter(path => path === pathname).length);
    return route.fulfill({ contentType: "application/javascript", body: response });
  });
  await page.goto(prefix + "/settings");
  await expect(page.locator(".settingsRoot")).toBeVisible();
  return state;
}

test("concurrent extensions share a failed request, then one keyboard retry under ingress", async ({ page }, testInfo) => {
  const gate = deferred();
  const shared = container("first", registerPanel("FirstPanel")) + container("second", registerPanel("SecondPanel"));
  const state = await open(page, [extension("first", "shared.js"), extension("second", "shared.js"), extension("other")], {
    "shared.js": async (route, number) => {
      if (number === 1) return route.abort();
      await gate.promise;
      return route.fulfill({ contentType: "application/javascript", body: shared });
    },
    "other.js": container("other", registerPanel("OtherPanel")),
  }, { prefix: ingress, locale: "pt-BR", critical: ["first", "second"] });
  await expect(notice(page).getByRole("alert")).toContainText("Esta extensão não carregou. As demais continuam disponíveis.");
  await expect(panel(page, "OtherPanel")).toBeVisible();
  await expect(page.locator('script[src$="/shared.js"]')).toHaveCount(0);
  expect(state.requests.filter(path => path.endsWith("shared.js"))).toEqual([ingress + "/activation-assets/shared.js"]);
  await page.screenshot({ path: testInfo.outputPath("falha-transporte.png") });
  await retry(page).press("Enter");
  await expect(notice(page).getByRole("status")).toHaveText("Carregando as extensões novamente…");
  await expect(retry(page)).toBeDisabled();
  await expect(panel(page, "OtherPanel")).toBeVisible();
  gate.resolve();
  await expect(notice(page).getByRole("status")).toHaveText("Extensões carregadas.");
  await expect(panel(page, "FirstPanel")).toBeVisible();
  await expect(panel(page, "SecondPanel")).toBeVisible();
  await expect(page.locator('script[src$="/shared.js"]')).toHaveCount(1);
  expect(await page.evaluate(() => window.activations.sort())).toEqual(["first", "other", "second"]);
  expect(state.requests.filter(path => path.endsWith("shared.js"))).toHaveLength(2);
  expect(state.catalogReads).toBe(1);
  expect(state.errors).toEqual([]);
  expect(state.outside).toEqual([]);
});

test("a transient catalog error can be retried without reloading the page", async ({ page }) => {
  const state = await open(page, (route, number) => number === 1
    ? route.fulfill({ status: 503, json: { detail: "private marker" } })
    : route.fulfill({ json: [extension("valid")] }), { "valid.js": container("valid", registerPanel("ValidPanel")) }, { prefix: ingress });
  await expect(notice(page)).toContainText("The extension list could not be loaded.");
  await expect(page.locator("body")).not.toContainText("private marker");
  await retry(page).click();
  await expect(panel(page, "ValidPanel")).toBeVisible();
  await expect(notice(page)).toContainText("Extensions loaded.");
  expect(state.catalogReads).toBe(2);
  expect(state.outside).toEqual([]);
  expect(state.errors).toEqual([]);
});

test("a forbidden catalog is never retried", async ({ page }) => {
  const state = await open(page, route => route.fulfill({ status: 403, json: { detail: "private marker" } }), {});
  await expect(notice(page)).toContainText("You do not have permission");
  await expect(retry(page)).toHaveCount(0);
  await expect(page.locator("body")).not.toContainText("private marker");
  expect(state.catalogReads).toBe(1);
  expect(state.errors).toEqual([]);
});

test("a true init failure never runs the factory or retries through the deferred phase", async ({ page }) => {
  const state = await open(page, [extension("bad"), extension("other")], {
    "bad.js": container("bad", registerPanel("Unexpected"), "throw new Error('private marker');"),
    "other.js": container("other", registerPanel("OtherPanel")),
  }, { critical: ["bad"] });
  await expect(panel(page, "OtherPanel")).toBeVisible();
  await expect(notice(page)).toContainText("Save your work and reload the page.");
  await expect(retry(page)).toHaveCount(0);
  await expect(page.locator("body")).not.toContainText("private marker");
  await expect(panel(page, "Unexpected")).toHaveCount(0);
  expect(await page.evaluate(() => window.modules)).toEqual(["other"]);
  expect(await page.evaluate(() => window.initCalls)).toEqual(["bad", "other"]);
  expect(state.errors).toEqual([]);
});

test("a late rejection publishes neither panels nor translations and leaves a concurrent extension intact", async ({ page }) => {
  const state = await open(page, [extension("delayed"), extension("healthy")], {
    "delayed.js": container("delayed", [
      registerPanel("HiddenPanel"),
      "host.i18n.registerTranslations({ en: { 'trial.name': 'Leaked' } });",
      "window.denied = 0; window.failedHost = host;",
      "try { await host.api.fetch('/api/probe'); } catch { window.denied++; }",
      "try { host.ui.openNotificationHistory({}); } catch { window.denied++; }",
      "try { host.i18n.setLocale('pt-BR'); } catch { window.denied++; }",
      "await new Promise(resolve => { window.failPending = resolve; });",
      "throw new Error('private marker');",
    ].join("\n")),
    "healthy.js": container("healthy", [
      "window.liveHost = host;",
      "host.registerSettingsPanel({ id: 'healthy', name: { key:'trial.name', fallback:'Healthy' }, render: () => null });",
    ].join("\n")),
  });
  await page.waitForFunction(() => window.failPending !== undefined);
  await expect(panel(page, "Healthy")).toBeVisible();
  await expect(panel(page, "HiddenPanel")).toHaveCount(0);
  expect(await page.evaluate(() => window.denied)).toBe(3);
  expect(state.probe).toBe(0);
  await page.evaluate(() => window.failPending());
  await expect(notice(page)).toContainText("Save your work and reload the page.");
  await page.evaluate(async () => {
    window.failedHost.registerSettingsPanel({ id: "late", name: "LatePanel", render: () => null });
    window.failedHost.i18n.registerTranslations({ en: { "trial.name": "Leaked" } });
    try { await window.failedHost.api.fetch("/api/probe"); } catch { window.denied++; }
    await window.liveHost.api.fetch("/api/probe");
  });
  await expect(panel(page, "LatePanel")).toHaveCount(0);
  await expect(panel(page, "Healthy")).toBeVisible();
  await expect(page.locator("body")).not.toContainText("private marker");
  await expect(retry(page)).toHaveCount(0);
  expect(await page.evaluate(() => window.denied)).toBe(4);
  expect(state.probe).toBe(1);
  expect(state.errors).toEqual([]);
});

test("a collision discards the full batch and a malformed manifest leaves the healthy panel available", async ({ page }) => {
  const state = await open(page, [null, extension("healthy"), extension("conflict")], {
    "healthy.js": container("healthy", registerPanel("Existing")),
    "conflict.js": container("conflict", [
      registerPanel("Unexpected"),
      "await new Promise(resolve => { window.continueConflict = resolve; });",
      "host.registerSettingsPanel({ id: 'Existing', name: 'Overwrite', render: () => null });",
    ].join("\n")),
  });
  await expect(panel(page, "Existing")).toBeVisible();
  await page.waitForFunction(() => window.continueConflict !== undefined);
  await page.evaluate(() => window.continueConflict());
  await expect(notice(page)).toContainText("Some entries in the extension list are invalid.");
  await expect(notice(page)).toContainText("Save your work and reload the page.");
  await expect(panel(page, "Existing")).toBeVisible();
  await expect(panel(page, "Unexpected")).toHaveCount(0);
  await expect(panel(page, "Overwrite")).toHaveCount(0);
  expect(state.errors).toEqual([]);
});

test("a translation collision cannot overwrite the host or leak earlier keys in the same batch", async ({ page }) => {
  const state = await open(page, [extension("existing"), extension("collision")], {
    "existing.js": container("existing", "window.existing = host; " + registerPanel("ExistingPanel")),
    "collision.js": container("collision", [
      registerPanel("Invisible"),
      "host.i18n.registerTranslations({ en: { 'trial.early': 'Leaked', 'core.actions.retry': 'Overwrite' } });",
    ].join("\n")),
  });
  await expect(panel(page, "ExistingPanel")).toBeVisible();
  await expect(notice(page)).toContainText("Save your work and reload the page.");
  await expect(panel(page, "Invisible")).toHaveCount(0);
  expect(await page.evaluate(() => window.existing.i18n.t("trial.early"))).toBe("trial.early");
  expect(await page.evaluate(() => window.existing.i18n.t("core.actions.retry"))).toBe("Retry");
  expect(state.errors).toEqual([]);
});

test("an activation that times out cannot publish later or perform delayed host actions", async ({ page }) => {
  await page.clock.install();
  const state = await open(page, [extension("slow"), extension("existing")], {
    "slow.js": container("slow", [
      "const get = host.api.fetch;",
      registerPanel("HiddenPanel"),
      "await new Promise(resolve => { window.resolveSlow = resolve; });",
      registerPanel("LatePanel"),
      "try { await get('/api/probe'); } catch { window.lateBlocked = true; }",
    ].join("\n")),
    "existing.js": container("existing", registerPanel("ExistingPanel")),
  });
  await expect(panel(page, "ExistingPanel")).toBeVisible();
  await page.waitForFunction(() => window.resolveSlow !== undefined);
  await page.clock.fastForward(31000);
  await expect(notice(page)).toContainText("Save your work and reload the page.");
  await page.evaluate(() => window.resolveSlow());
  await page.waitForFunction(() => window.lateBlocked);
  await expect(panel(page, "HiddenPanel")).toHaveCount(0);
  await expect(panel(page, "LatePanel")).toHaveCount(0);
  await expect(panel(page, "ExistingPanel")).toBeVisible();
  expect(state.probe).toBe(0);
  expect(state.errors).toEqual([]);
});

test("a network error loading the remote module retries get without running init twice", async ({ page }) => {
  const state = await open(page, [extension("lazy")], {
    "lazy.js": [
      "window.lazy = {",
      "async init() { window.initCalls.push('lazy'); },",
      "async get() {",
      "window.modules.push('lazy');",
      "if (window.modules.length === 1) throw Object.assign(new Error('private marker'), { name: 'ChunkLoadError', type: 'error' });",
      "return () => ({ activate(host) { " + registerPanel("LazyPanel") + " } });",
      "}};",
    ].join("\n"),
  });
  await expect(notice(page)).toContainText("This extension did not load. The others remain available.");
  await retry(page).click();
  await expect(panel(page, "LazyPanel")).toBeVisible();
  expect(await page.evaluate(() => window.initCalls)).toEqual(["lazy"]);
  expect(await page.evaluate(() => window.modules)).toEqual(["lazy", "lazy"]);
  expect(state.requests).toHaveLength(1);
  expect(state.errors).toEqual([]);
});
