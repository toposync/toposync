const { test, expect } = require("@playwright/test");
const { compositionFixture, deferred, editAndDraw, selector } = require("./fixtures/composition");

const firstSpaceUrl = "/settings?panel=__compositions__";
const editor = page => page.getByLabel("Space drawing area", { exact: true });
const field = page => page.getByRole("textbox", { name: "Space name" });
const create = page => page.getByRole("button", { name: "Create space", exact: true });

async function newProfile(page, { canManage = true, canEdit = true, locale = "en" } = {}) {
  const fixture = await compositionFixture(page, { locale });
  const state = {
    pending: true,
    current: { id: "ground", name: "Térreo", meta: { default_name_key: "ground" }, elements: [] },
    requests: [], submit: null,
    commit(name) {
      this.pending = false;
      this.current = { ...this.current, name, meta: {} };
    },
  };
  await page.route("**/api/auth/status", route => route.fulfill({ json: {
    mode: "enforced", authenticated: true, requires_setup: false,
    user: { id: "local", username: "test", role: canManage ? "owner" : "member" },
    editor_access: { composition: canEdit, settings_panels: [] },
  } }));
  await page.route("**/api/compositions", route => route.fulfill({ json: {
    active_composition_id: state.current.id, compositions: [state.current],
    first_space_pending: state.pending, can_manage: canManage,
  } }));
  fixture.read = route => route.fulfill({ json: state.current });
  await page.route("**/api/compositions/ground", async route => {
    const request = route.request();
    state.requests.push({ method: request.method(), ...request.postDataJSON() });
    if (state.submit) return state.submit(route);
    state.commit(request.postDataJSON().name);
    return route.fulfill({ json: state.current });
  });
  return state;
}

test("the first space uses one conditional rename, opens its editor and returns home", async ({ page }, testInfo) => {
  const state = await newProfile(page);
  const held = deferred();
  state.submit = async route => {
    await held.promise;
    state.commit("Térreo");
    return route.fulfill({ json: state.current });
  };
  await page.goto("/settings/pipelines");
  await expect(page).toHaveURL(firstSpaceUrl);
  await expect(page.getByRole("heading", { name: "Create your first space" })).toBeVisible();
  await expect(page.locator(".compositionsSettingsList")).toHaveCount(0);
  await expect(page.getByText("Térreo")).toHaveCount(0);
  const input = field(page);
  await expect(input).toHaveValue("");
  const inputBox = await input.boundingBox();
  const buttonBox = await create(page).boundingBox();
  expect(Math.abs(inputBox.y - buttonBox.y)).toBeLessThan(1);
  await page.screenshot({ path: testInfo.outputPath("first-space.png"), animations: "disabled" });
  await input.fill("   ");
  await expect(create(page)).toBeDisabled();
  await input.fill("  Térreo  ");
  await input.press("Enter");
  await input.press("Enter");
  await expect.poll(() => state.requests).toEqual([{ method: "PATCH", name: "Térreo", first_space: true }]);
  await expect(create(page)).toBeDisabled();
  expect(await input.boundingBox()).toEqual(inputBox);
  expect(await create(page).boundingBox()).toEqual(buttonBox);
  held.resolve();
  await expect(editor(page)).toBeVisible();
  await page.getByRole("button", { name: "Back", exact: true }).click();
  await expect(page).toHaveURL("/");
  await expect(page.getByRole("button", { name: "Space: Térreo" })).toBeVisible();
  await page.reload();
  await expect(page.getByRole("button", { name: "Space: Térreo" })).toBeVisible();
  await expect(editor(page)).toHaveCount(0);
  expect(state.requests).toHaveLength(1);
});

test("a failed confirmation keeps the name, selection and focus, and a lost success is reconciled", async ({ page }, testInfo) => {
  await page.setViewportSize({ width: 390, height: 844 });
  await page.emulateMedia({ reducedMotion: "reduce" });
  const state = await newProfile(page);
  state.submit = route => route.fulfill({ status: 503, json: {} });
  await page.goto("/");
  const input = field(page);
  await expect(input).toBeVisible();
  await expect(page.locator(".compositionsSettingsCreate")).toHaveCSS("animation-name", "none");
  await page.screenshot({ path: testInfo.outputPath("first-space-mobile.png"), animations: "disabled" });
  await input.fill("Studio");
  await input.evaluate(target => target.setSelectionRange(1, 3));
  const box = await input.boundingBox();
  await input.press("Enter");
  await expect(page.getByRole("alert")).toContainText("Failed to create space");
  await expect(input).toBeFocused();
  await expect(input).toHaveValue("Studio");
  expect(await input.evaluate(target => [target.selectionStart, target.selectionEnd])).toEqual([1, 3]);
  expect(await input.boundingBox()).toEqual(box);
  state.submit = route => { state.commit("Studio"); return route.abort(); };
  await page.getByRole("button", { name: "Retry" }).click();
  await expect(editor(page)).toBeVisible();
  expect(state.requests).toHaveLength(2);
});

test("a second tab sees the winner and cannot overwrite the space", async ({ page }) => {
  const state = await newProfile(page);
  await page.goto("/");
  await field(page).fill("Garage");
  state.commit("Office");
  state.submit = route => route.fulfill({ status: 409, json: { detail: "first_space_changed" } });
  await create(page).click();
  await expect(page.locator(".compositionsSettingsList")).toContainText("Office");
  await expect(page.getByText(/This space has already changed/)).toBeVisible();
  await expect(field(page)).toHaveValue("");
  await expect(editor(page)).toHaveCount(0);
  expect(state.requests).toHaveLength(1);
});

test("users without management skip the first-space form", async ({ page }) => {
  const state = await newProfile(page, { canManage: false, canEdit: false });
  await page.goto("/");
  await expect(page.locator(".mainSelectorButton").last()).toBeVisible();
  await expect(page).toHaveURL("/");
  await expect(field(page)).toHaveCount(0);
  await expect(page.getByRole("button", { name: "Edit", exact: true })).toHaveCount(0);
  expect(state.requests).toHaveLength(0);
});

test("a manager without drawing access returns to the viewer", async ({ page }) => {
  await newProfile(page, { canEdit: false });
  await page.goto("/");
  await field(page).fill("Studio");
  await create(page).click();
  await expect(page.getByRole("button", { name: "Space: Studio" })).toBeVisible();
  await expect(editor(page)).toHaveCount(0);
});

test("a legacy profile skips setup and creating another space opens it after POST", async ({ page }) => {
  const fixture = await compositionFixture(page);
  await page.goto("/");
  await expect(selector(page)).toBeVisible();
  await page.goto(firstSpaceUrl);
  await field(page).fill("Garage");
  await create(page).click();
  await expect(editor(page)).toBeVisible();
  await expect(page.getByRole("button", { name: "Space: Garage" })).toBeVisible();
  await page.getByRole("button", { name: "Back", exact: true }).click();
  await expect(page).toHaveURL(firstSpaceUrl);
  await expect(page.locator(".compositionsSettingsList")).toContainText("Garage");
  expect(fixture.actions).toEqual(["POST /api/compositions"]);
});

test("a missing initial index offers a retry without inventing a space", async ({ page }) => {
  const state = await newProfile(page);
  let offline = true;
  await page.route("**/api/compositions", route => offline ? route.abort() : route.fallback());
  await page.goto("/");
  const retry = page.getByRole("button", { name: "Retry" });
  await expect(retry).toBeVisible();
  await expect(field(page)).toHaveCount(0);
  offline = false;
  await retry.click();
  await expect(field(page)).toBeVisible();
  await expect(page).toHaveURL(firstSpaceUrl);
  expect(state.requests).toHaveLength(0);
});

test("naming a space does not wait for unrelated settings or start notice subscriptions", async ({ page }) => {
  await newProfile(page);
  const held = deferred();
  const notices = [];
  await page.route("**/api/settings", async route => {
    await held.promise;
    await route.fallback();
  });
  page.on("request", request => {
    if (new URL(request.url()).pathname.startsWith("/api/notifications")) notices.push(request.url());
  });
  await page.goto("/");
  try {
    await field(page).fill("Studio");
    await expect(create(page)).toBeEnabled();
    expect(notices).toEqual([]);
  } finally {
    held.resolve();
  }
  await create(page).click();
  await expect(editor(page)).toBeVisible();
});

test("if both the rename response and the verification fail, retry checks before sending", async ({ page }) => {
  const state = await newProfile(page);
  await page.goto("/");
  await field(page).fill("Studio");
  await page.route("**/api/compositions", route => route.abort(), { times: 1 });
  state.submit = route => { state.commit("Studio"); return route.abort(); };
  await create(page).click();
  await page.getByRole("button", { name: "Retry" }).click();
  await expect(editor(page)).toBeVisible();
  expect(state.requests).toHaveLength(1);
});

test("the former-activity notice is dismissible and scoped to the affected account", async ({ page }, testInfo) => {
  const fixture = await compositionFixture(page, { locale: "pt-BR", renderMode: "vector2d" });
  fixture.composition.name = "Casa";
  fixture.composition.elements.push({
    id: "measurement", type: "com.toposync.core.measurement.line", name: "Largura",
    position: { x: 0, y: 0, z: 0 }, rotation: { x: 0, y: 0, z: 0 }, props: {},
  });
  let id = "owner-one";
  await page.route("**/api/auth/status", route => route.fulfill({ json: {
    mode: "enforced", authenticated: true, suspended_activities: true,
    user: { id, username: "test", role: "owner" },
  } }));
  await page.goto("/");
  const notice = page.locator(".accountNotice");
  await expect(notice).toContainText("As atividades anteriores");
  await expect(notice).toBeInViewport({ ratio: 1 });
  await expect(page.locator(".mainVector2dSvg")).toBeVisible();
  await page.screenshot({ path: testInfo.outputPath("R06.png"), animations: "disabled" });
  await notice.getByRole("button", { name: "Dispensar" }).click();
  await expect(notice).toHaveCount(0);
  await page.reload();
  await expect(page.locator(".mainVector2dSvg")).toBeVisible();
  await expect(notice).toHaveCount(0);
  id = "owner-two";
  await page.reload();
  await expect(notice).toBeVisible();
});

test("a save failure in Portuguese offers a stable retry directly in the form", async ({ page }, testInfo) => {
  const state = await newProfile(page, { locale: "pt-BR" });
  state.submit = route => route.fulfill({ status: 503, json: {} });
  await page.goto("/");
  const input = page.getByRole("textbox", { name: "Nome do espaço" });
  await input.fill("Casa");
  const before = await input.boundingBox();
  await input.press("Enter");
  await expect(page.getByRole("button", { name: "Tentar novamente" })).toBeVisible();
  await expect(input).toBeFocused();
  expect(await input.boundingBox()).toEqual(before);
  await page.screenshot({ path: testInfo.outputPath("R01.png"), animations: "disabled" });
});

// Only the host contract is exercised here. No discovery, actual feed or external credentials.
function registerToolFixture(host, panelId) {
  host.registerEditorTool({
    id: "fixture.place", name: "Fixture device",
    async prepare() {
      return {
        resources: window.fixtureReady ? [
          { id: "other", label: "Other", hint: "Place other" },
          { id: "chosen", label: "Chosen", hint: "Place chosen" },
        ] : [],
        message: "Configure the device",
        settings: { panelId, label: "Add device", params: { section: "add" } },
      };
    },
    createSession: () => ({}),
  });
  host.registerSettingsPanel({
    id: panelId, name: "Device settings", emptyCompositionAction: "camera",
    hasDevices: () => false,
    render: panel => {
      window.fixturePanel = panel;
      return "Fixture settings body";
    },
  });
}

async function registerTool(page, panelId = "fixture") {
  await page.route("**/api/extensions", route => route.fulfill({ json: [{
    id: panelId, name: "Setup", version: "test", frontend: {
      kind: "module-federation", remote_entry_url: "/fixture-tool.js", scope: "fixtureTool", module: "./activate",
    },
  }] }));
  await page.route("**/fixture-tool.js", route => route.fulfill({
    contentType: "application/javascript",
    body: `window.fixtureTool = { init() {}, get: () => () => ({ activate: host => (${registerToolFixture.toString()})(host, ${JSON.stringify(panelId)}) }) };`,
  }));
}

test("device setup keeps the same zoomed canvas, selection and undo history", async ({ page }) => {
  const fixture = await compositionFixture(page);
  await registerTool(page);
  const canvas = await editAndDraw(page);
  await page.locator(".layerMainButton").first().click();
  await expect(page.locator(".layerMainButton.isSelected")).toHaveCount(1);
  // Compare the grid in a region away from the gesture, controls and drawn geometry.
  const grid = () => canvas.evaluate(node => node.getContext("2d").getImageData(635, 148, 110, 90).data
    .reduce((hash, value) => (Math.imul(31, hash) + value) | 0, 0));
  const before = await grid();
  await page.mouse.move(760, 280);
  await page.mouse.wheel(0, -400);
  await expect.poll(grid).not.toEqual(before);
  const zoomed = await grid();
  const original = await canvas.elementHandle();
  await page.getByRole("button", { name: "Fixture device", exact: true }).click();
  await page.getByRole("button", { name: "Add device" }).click();
  await expect(page.getByText("Fixture settings body")).toBeVisible();
  expect(new URL(page.url()).searchParams.get("return_composition_id")).toBe(fixture.composition.id);
  expect(new URL(page.url()).searchParams.get("return_tool_id")).toBe("fixture.place");
  expect(fixture.writes).toHaveLength(1);
  await expect(canvas).toBeHidden();
  await page.evaluate(id => {
    window.fixtureReady = true;
    window.dispatchEvent(new CustomEvent("toposync:open-composition-editor", {
      detail: { compositionId: id, toolId: "fixture.place", toolResourceId: "chosen" },
    }));
  }, fixture.composition.id);
  await expect(page.getByText("Place chosen", { exact: true })).toBeVisible();
  expect(await original.evaluate(node => node.isConnected)).toBe(true);
  await expect.poll(grid).toEqual(zoomed);
  await expect(page.locator(".layerMainButton.isSelected")).toHaveCount(1);
  await canvas.focus();
  await page.keyboard.press("Control+z");
  await expect.poll(() => fixture.writes.at(-1)?.elements.length).toBe(0);
});

test("editor return keeps the allowed settings query and discards unknown parameters", async ({ page }) => {
  const fixture = await compositionFixture(page);
  await registerTool(page);
  const path = "/settings?panel=fixture&camera_id=entry&source_id=primary&section=mapping";
  await page.goto(path + "&ignored=remove");
  await expect(page.getByText("Fixture settings body")).toBeVisible();
  await page.evaluate(id => window.dispatchEvent(new CustomEvent("toposync:open-composition-editor", {
    detail: { compositionId: id },
  })), fixture.composition.id);
  await expect(editor(page)).toBeVisible();
  await page.getByRole("button", { name: "Back", exact: true }).click();
  await expect(page).toHaveURL(path);
  await expect(page.getByText("Fixture settings body")).toBeVisible();
});

test("settings let the user keep editing, retry a failed save or discard a single panel", async ({ page }) => {
  await compositionFixture(page);
  await registerTool(page);
  await page.goto("/settings?panel=fixture");
  await expect(page.getByText("Fixture settings body")).toBeVisible();
  const update = () => page.evaluate(() => window.fixturePanel.updateSettings({ name: "Pending" }));
  await update();
  await expect(page.locator(".settingsFooter")).toContainText("Unsaved");
  await page.evaluate(() => window.fixturePanel.discardSettings());
  await expect(page.locator(".settingsFooter")).toContainText("Saved");
  await update();
  const exit = page.getByRole("button", { name: "Back", exact: true });
  const dialog = page.getByRole("dialog");
  await exit.click();
  await dialog.getByRole("button", { name: "Keep editing" }).click();
  await expect(dialog).toHaveCount(0);
  expect(await page.evaluate(() => window.fixturePanel.settings)).toEqual({ name: "Pending" });
  let attempts = 0;
  await page.route("**/api/settings/extensions/fixture", route => ++attempts === 1
    ? route.fulfill({ status: 503, json: { detail: "Temporary issue" } })
    : route.fulfill({ json: { settings: route.request().postDataJSON() } }));
  await exit.click();
  const save = dialog.getByRole("button", { name: "Save changes" });
  await save.click();
  await expect(dialog.getByRole("alert")).toBeVisible();
  expect(await page.evaluate(() => window.fixturePanel.settings)).toEqual({ name: "Pending" });
  await save.click();
  await expect(selector(page)).toBeVisible();
  expect(attempts).toBe(2);
});

test("a drawn space keeps the camera action and Back protects drafts without leaving Settings", async ({ page }, testInfo) => {
  const fixture = await compositionFixture(page, { renderMode: "vector2d" });
  fixture.composition.elements.push({
    id: "measure", type: "com.toposync.core.measurement.line", name: "Width",
    position: { x: 0, y: 0, z: 0 }, rotation: { x: 0, y: 0, z: 0 }, props: {},
  });
  await registerTool(page);
  await page.setViewportSize({ width: 390, height: 844 });
  await page.goto("/");
  await expect(selector(page)).toBeVisible();
  const add = page.getByRole("button", { name: "Add camera" });
  await expect(add).toBeInViewport();
  await expect(page.getByRole("button", { name: "Edit", exact: true })).toBeInViewport();
  await expect(page.locator(".mainVector2dSvg")).toBeVisible();
  await page.screenshot({ path: testInfo.outputPath("main-camera-mobile.png"), animations: "disabled" });
  await add.click();
  await expect(page).toHaveURL("/settings?panel=fixture&section=add");
  await expect(page.getByText("Fixture settings body")).toBeVisible();
  await page.evaluate(() => window.fixturePanel.updateSettings({ name: "Draft" }));
  await expect(page.locator(".settingsFooter")).toContainText("Unsaved");
  await page.goBack();
  const dialog = page.getByRole("dialog");
  await dialog.getByRole("button", { name: "Keep editing" }).click();
  expect(await page.evaluate(() => window.fixturePanel.settings)).toEqual({ name: "Draft" });
  await expect(page).toHaveURL("/settings?panel=fixture&section=add");
  await page.goBack();
  await dialog.getByRole("button", { name: "Discard changes" }).click();
  await expect(selector(page)).toBeVisible();
  expect(fixture.unexpectedWrites).toEqual([]);
});

test("flow notices remain visible while the editor is suspended behind device setup", async ({ page }) => {
  await compositionFixture(page);
  await registerTool(page);
  await page.goto("/");
  await page.locator('button[aria-label="Edit"]').click();
  await page.getByRole("button", { name: "Fixture device", exact: true }).click();
  await page.getByRole("button", { name: "Add device" }).click();
  await expect(page.getByText("Fixture settings body")).toBeVisible();
  await page.evaluate(() => {
    history.pushState(null, "", "/notifications/pipelines/fixture");
    window.dispatchEvent(new Event("popstate"));
  });
  await expect(page.locator(".notificationsCollapseButton")).toBeVisible();
  await expect(editor(page)).toBeHidden();
});

test("camera save errors give a local next step and never display the response body", async ({ page }) => {
  await compositionFixture(page);
  const id = "com.toposync.cameras";
  await registerTool(page, id);
  await page.goto("/settings?panel=" + id + "&section=general");
  await expect(page.getByText("Fixture settings body")).toBeVisible();
  await expect(page.locator(".settingsHeader")).toHaveCount(0);
  await page.evaluate(() => window.fixturePanel.updateSettings({ name: "Unsaved" }));
  await expect(page.locator(".settingsFooter")).toContainText("Unsaved");
  await expect(page.locator(".settingsFooter .primaryButton")).toHaveCount(0);
  for (const [status, message] of [
    [403, "permission"], [409, "conflict"], [422, "video source"], [503, "Try again"],
  ]) {
    await page.route("**/api/settings/extensions/" + id, route => route.fulfill({
      status, json: { detail: "private-validation-data" },
    }), { times: 1 });
    await page.evaluate(() => window.fixturePanel.saveSettings());
    await expect(page.locator(".settingsSaveError")).toContainText(message);
    await expect(page.locator("body")).not.toContainText("private-validation-data");
    expect(await page.evaluate(() => window.fixturePanel.settings)).toEqual({ name: "Unsaved" });
  }
});
