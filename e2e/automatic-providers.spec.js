const { test, expect } = require("@playwright/test");
const { openAutomaticComponent } = require("./fixtures/automatic");
const { deferred } = require("./fixtures/composition");

function snapshot(reasons = {}, revision = 4) {
  const scope = { kind: "camera", camera_ids: ["front"], excluded_camera_ids: [], composition_id: "", area_id: "" };
  const intent = {
    id: "saved", name: "Garage", revision: 1, requested: false, capability: "fixture.presence",
    scope, condition: {}, customizations: {}, consents: [],
    consequence: { capability: "core.record", parameters: { notice: "none", captures_enabled: false } },
  };
  return {
    provider_errors: Object.keys(reasons), provider_error_reasons: reasons,
    configuration: { enabled: false, revision, intents: [intent], defaults: {}, blocked_camera_ids: [], denied_features: {} },
    catalog: [{ id: "fixture.presence", kind: "observation", available: true, title: { en: "Presence", "pt-BR": "Presença" },
      required_consents: [], scopes: ["camera"], missing_operators: [] }],
    targets: [{ name: "Garage", id: "front", scope, sources: [] }],
    activities: { saved: { state: "paused", sources: [] } },
  };
}

async function openAutomatic(page, { locale = "en", prefix = "", allowed = true, initial } = {}) {
  const fixture = {
    current: initial ?? snapshot({ "private.catalog": "invalid_descriptor", "private.targets": "provider_unavailable" }),
    requests: [], reads: 0,
  };
  const composition = { id: "home", name: "Home", elements: [] };
  const data = {
    "/api/auth/status": { mode: "enforced", authenticated: true, user: {
      id: "fixture", username: "fixture", display_name: "Fixture", role: allowed ? "owner" : "member", grants: [],
    } },
    "/api/extensions": [],
    "/api/composition": composition,
    "/api/compositions": { active_composition_id: composition.id, compositions: [composition] },
    "/api/settings/diagnostics": { state: "ok", can_manage: allowed },
    "/api/settings": { core: {}, extensions: {} },
    "/api/notifications/count": { total: 0, by_priority: {}, unread_total: 0, unread_by_priority: {} },
  };
  await page.addInitScript(({ locale, prefix }) => {
    localStorage.setItem("toposync.locale", locale);
    window.__TOPOSYNC_PUBLIC_BASE_PATH__ = prefix;
  }, { locale, prefix });
  await page.route("**/api/**", async route => {
    const request = route.request();
    const pathname = new URL(request.url()).pathname;
    expect(pathname.startsWith(prefix + "/api/")).toBe(true);
    const path = pathname.slice(prefix.length);
    if (request.method() === "GET") {
      if (path === "/api/notifications/stream") return route.fulfill({ status: 204 });
      if (path === "/api/automatic") {
        fixture.reads++;
        if (!allowed) return route.fulfill({ status: 403, json: { detail: "private.denied" } });
        const current = fixture.current;
        await fixture.holdRead;
        return route.fulfill({ json: current });
      }
      return route.fulfill({ json: data[path] ?? {} });
    }
    fixture.requests.push({ method: request.method(), pathname, body: request.postData() });
    if (initial && path === "/api/automatic/preview" && request.method() === "POST") {
      return route.fulfill({ json: { activities: { saved: { state: "active", sources: [], issues: [] } },
        preparations: {}, pipelines: [] } });
    }
    if (initial && path === "/api/automatic" && request.method() === "PUT") {
      const { configuration, expected_revision } = request.postDataJSON();
      expect(expected_revision).toEqual(fixture.current.configuration.revision);
      fixture.current = { ...fixture.current, configuration: { ...configuration, revision: expected_revision + 1 } };
      return route.fulfill({ json: fixture.current });
    }
    if (path !== "/api/automatic/providers/retry") return route.abort();
    return route.fulfill(await fixture.response);
  });
  await openAutomaticComponent(page, prefix);
  return fixture;
}

for (const [locale, waiting, pause, resume] of [
  ["pt-BR", "Aguardando câmeras", "Pausar Automático", "Ativar Automático"],
  ["en", "Waiting for cameras", "Pause Automatic", "Activate Automatic"],
]) {
  test(`Automatic can pause and resume before the first camera in ${locale}`, async ({ page }) => {
    await page.setViewportSize({ width: 390, height: 844 });
    const initial = snapshot({}, 0);
    initial.configuration = { ...initial.configuration, enabled: true, intents: [],
      defaults: { "core.live_observation": { enabled: true } } };
    initial.activities = {};
    initial.targets = [];
    const fixture = await openAutomatic(page, { locale, prefix: "/ingress", initial });
    await expect(page.getByText(waiting, { exact: false })).toBeVisible();
    await page.getByRole("button", { name: pause, exact: true }).click();
    await expect(page.getByRole("button", { name: resume, exact: true })).toBeVisible();
    await page.reload();
    await page.getByRole("button", { name: resume, exact: true }).click();
    await expect(page.getByText(waiting, { exact: false })).toBeVisible();
    expect(fixture.requests.map(item => JSON.parse(item.body).configuration.enabled)).toEqual([false, true]);
    expect(fixture.current.configuration.defaults).toEqual(initial.configuration.defaults);
  });
}

test("one explicit check under ingress preserves an edited activity through partial recovery and failure", async ({ page }) => {
  await page.setViewportSize({ width: 390, height: 844 });
  const fixture = await openAutomatic(page, { locale: "pt-BR", prefix: "/ingress" });
  const panel = page.getByRole("region", { name: "Automático", exact: true });
  const retry = panel.getByRole("button", { name: "Verificar extensões novamente" });
  await expect(panel.getByText("Garage", { exact: true })).toBeVisible();
  await expect(panel).toContainText("Uma extensão enviou dados inválidos.");
  await expect(panel).toContainText("Uma extensão não respondeu.");
  await expect(panel).not.toContainText(/private\.|invalid_descriptor|provider_unavailable/);
  expect(await panel.evaluate(node => node.scrollWidth <= node.clientWidth + 1)).toBe(true);
  await panel.getByRole("button", { name: "Editar atividade", exact: true }).click();
  const name = panel.getByLabel("Nome da atividade");
  await name.fill("Rascunho");
  const held = deferred();
  fixture.response = held.promise;
  await retry.focus();
  await page.keyboard.press("Enter");
  const checking = panel.getByRole("button", { name: "Verificando extensões…" });
  await expect(checking).toBeDisabled();
  await page.keyboard.press("Enter");
  await expect.poll(() => fixture.requests.length).toBe(1);
  expect(fixture.requests).toEqual([{ method: "POST", pathname: "/ingress/api/automatic/providers/retry", body: null }]);
  fixture.current = snapshot({ "private.targets": "provider_unavailable" });
  held.resolve({ json: fixture.current });
  await expect(retry).toBeEnabled();
  await expect(retry).toBeFocused();
  await expect(panel).toContainText("Algumas extensões continuam indisponíveis.");
  await expect(panel).not.toContainText("dados inválidos");
  await expect(panel).toContainText("Uma extensão não respondeu.");
  await expect(name).toHaveValue("Rascunho");

  fixture.response = { status: 503, json: { detail: "private.failure" } };
  await retry.click();
  await expect(panel.getByRole("alert")).toContainText("Não foi possível verificar as extensões.");
  await expect(name).toHaveValue("Rascunho");
  await expect(panel).not.toContainText(/private\.|provider_unavailable/);
  fixture.current = snapshot();
  fixture.response = { json: fixture.current };
  await retry.press("Enter");
  await expect(panel.getByRole("status").filter({ hasText: "As extensões estão disponíveis novamente." })).toBeFocused();
  await expect(retry).toHaveCount(0);
  await expect(name).toHaveValue("Rascunho");
  expect(fixture.requests).toHaveLength(3);
});

test("an older poll cannot undo recovery, and scheduled refreshes only read the snapshot", async ({ page }) => {
  const fixture = await openAutomatic(page);
  const retry = page.getByRole("button", { name: "Check extensions again" });
  await expect(retry).toBeVisible();
  const held = deferred();
  const readsBeforePoll = fixture.reads;
  fixture.holdRead = held.promise;
  await expect.poll(() => fixture.reads, { timeout: 7000 }).toBeGreaterThan(readsBeforePoll);
  fixture.current = snapshot();
  fixture.response = { json: fixture.current };
  await retry.click();
  await expect(page.getByText("Extensions are available again.")).toBeVisible();
  const readsBeforeRecovery = fixture.reads;
  held.resolve();
  await expect.poll(() => fixture.reads, { timeout: 7000 }).toBeGreaterThan(readsBeforeRecovery);
  await expect(retry).toHaveCount(0);
  expect(fixture.requests).toEqual([{ method: "POST", pathname: "/api/automatic/providers/retry", body: null }]);
});

test("an older or incomplete response cannot replace the last confirmed activities", async ({ page }) => {
  const fixture = await openAutomatic(page);
  const retry = page.getByRole("button", { name: "Check extensions again" });
  const older = snapshot({}, 3);
  older.configuration.intents[0].name = "Obsolete";
  fixture.response = { json: older };
  await retry.click();
  await expect(page.getByText(/Could not check extensions/)).toBeVisible();
  await expect(page.getByText("Garage", { exact: true })).toBeVisible();
  await expect(retry).toBeEnabled();
  await expect(page.getByText("Extensions are available again.")).toHaveCount(0);
  const held = deferred();
  fixture.response = held.promise;
  await retry.click();
  await expect(page.getByText(/Could not check extensions/)).toHaveCount(0);
  held.resolve({ json: {} });
  await expect(page.getByText(/Could not check extensions/)).toBeVisible();
  await expect(page.getByText("Garage", { exact: true })).toBeVisible();
  await expect(retry).toBeEnabled();
  expect(fixture.requests).toHaveLength(2);
});

test("lost access while checking extensions requires a fresh read before showing the draft again", async ({ page }) => {
  const fixture = await openAutomatic(page);
  const panel = page.getByRole("region", { name: "Automatic", exact: true });
  await panel.getByRole("button", { name: "Edit activity", exact: true }).click();
  const name = panel.getByLabel("Activity name");
  await name.fill("In progress");
  fixture.response = { status: 403, json: { detail: "private.access" } };
  await panel.getByRole("button", { name: "Check extensions again" }).click();
  const error = page.getByRole("alert").filter({ hasText: "no longer have permission" });
  await expect(error).toBeVisible();
  await expect(page.locator("body")).not.toContainText("private.");
  await expect(panel).toHaveCount(0);
  await error.getByRole("button", { name: "Reload" }).click();
  await expect(name).toHaveValue("In progress");
  expect(fixture.requests).toHaveLength(1);
});

test("denied access never offers a provider check or reveals technical details", async ({ page }) => {
  const fixture = await openAutomatic(page, { allowed: false });
  await expect(page.getByText(/no longer have permission to manage these activities/)).toBeVisible();
  await expect(page.getByRole("button", { name: "Check extensions again" })).toHaveCount(0);
  await expect(page.locator("body")).not.toContainText("private.");
  expect(fixture.requests).toEqual([]);
});


function categorySnapshot() {
  const initial = snapshot();
  const [presence] = initial.catalog;
  const people = { value: "person", title: { en: "People", "pt-BR": "Pessoas" } };
  const cars = { value: "car", title: { en: "Cars", "pt-BR": "Carros" } };
  const categories = { name: "categories", title: { en: "Categories" }, type: "multiple", default: ["person"] };
  presence.fields = [{ ...categories, choices: [people, cars] }];
  initial.catalog.push({ ...presence, id: "fixture.gestures", title: { en: "Gestures", "pt-BR": "Gestos" },
    fields: [{ ...categories, choices: [people] }] });
  initial.catalog.push({ id: "core.record", kind: "consequence", title: { en: "Record" }, available: true,
    required_consents: [], missing_operators: [] });
  initial.configuration.enabled = true;
  initial.configuration.defaults["fixture.gestures"] = { categories: ["car"] };
  initial.configuration.intents[0].condition = { categories: ["car"] };
  initial.configuration.intents[0].customizations = { categories: ["person", "car"] };
  return initial;
}

test("Automatic component previews and saves only the categories confirmed under ingress", async ({ page }) => {
  const fixture = await openAutomatic(page, { prefix: "/ingress", initial: categorySnapshot() });
  await page.getByRole("button", { name: "Edit activity", exact: true }).click();
  const choice = page.getByRole("combobox", { name: "What", exact: true });
  await choice.selectOption("fixture.gestures");
  const review = page.getByRole("button", { name: "Review activity", exact: true });
  await expect(review).toBeDisabled();
  await expect(page.getByLabel("People", { exact: true })).toBeChecked();
  const remove = page.getByRole("button", { name: "Remove Cars", exact: true });
  await expect(remove).toBeVisible();
  await choice.selectOption("fixture.presence");
  await expect(page.getByLabel("Cars", { exact: true })).toBeChecked();
  await choice.selectOption("fixture.gestures");
  expect(fixture.requests).toEqual([]);
  await remove.click();
  await review.click();
  await page.getByRole("button", { name: "Save and start observing" }).click();
  await expect.poll(() => fixture.requests.length).toBe(2);
  expect(fixture.requests.map(item => item.pathname)).toEqual(["/ingress/api/automatic/preview", "/ingress/api/automatic"]);
  const [preview, saved] = fixture.requests.map(item => JSON.parse(item.body).configuration.intents[0]);
  await expect(page.getByRole("button", { name: "Edit activity", exact: true })).toBeVisible();
  expect(saved).toEqual(preview);
  expect(saved.condition.categories).toEqual(["person"]);
  expect(saved.customizations).not.toHaveProperty("categories");
});


test("catalog changes invalidate a reviewed selection before either save action", async ({ page }) => {
  const initial = categorySnapshot();
  const fixture = await openAutomatic(page, { initial });
  await page.getByRole("button", { name: "Edit activity", exact: true }).click();
  await page.getByRole("button", { name: "Review activity", exact: true }).click();
  const save = page.getByRole("button", { name: "Save and start observing" });
  await expect(save).toBeEnabled();
  fixture.current.catalog[0].fields[0].choices.pop();
  await expect(save).toBeDisabled({ timeout: 7500 });
  await expect(page.getByRole("button", { name: "Save for later" })).toBeDisabled();
  await page.getByRole("button", { name: "Back to editor", exact: true }).click();
  await expect(page.getByRole("button", { name: "Remove car" })).toBeVisible();
  expect(fixture.requests).toHaveLength(1);
});
