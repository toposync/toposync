const { test, expect } = require("@playwright/test");

const { editAndDraw, compositionFixture, deferred, selector, otherSpace } = require("./fixtures/composition");

test("opening settings does not write the composition loaded from the server", async ({ page }) => {
  const fixture = await compositionFixture(page);
  await page.goto("/settings");
  await expect(page.getByText("Settings", { exact: true })).toBeVisible();
  await page.getByRole("button", { name: /^Spaces\b/ }).click();
  await expect(page.locator(".compositionsSettingsPanel").getByText(fixture.composition.name, { exact: true })).toBeVisible();
  // Observe beyond the 400 ms autosave debounce after the hydrated value is visible.
  await page.waitForTimeout(1200);
  expect(fixture.writes).toEqual([]);
  expect(fixture.unexpectedWrites).toEqual([]);
});

test("measurement edits, undo and redo still save after composition hydration", async ({ page }, testInfo) => {
  const fixture = await compositionFixture(page);
  const canvas = await editAndDraw(page);
  await expect.poll(() => fixture.writes.at(-1)?.elements.length).toBe(1);
  expect(fixture.writes).toHaveLength(1);
  expect(fixture.writes[0].id).toBe(fixture.composition.id);
  expect(fixture.writes[0].elements).toHaveLength(1);
  expect(fixture.writes[0].elements[0].type).toBe("com.toposync.core.measurement.line");
  await page.keyboard.press("Control+z");
  await expect.poll(() => fixture.writes.length).toBe(2);
  expect(fixture.writes[1].elements).toEqual([]);
  await page.keyboard.press("Control+Shift+z");
  await expect.poll(() => fixture.writes.length).toBe(3);
  expect(fixture.writes[2].elements).toEqual(fixture.writes[0].elements);
  expect(fixture.unexpectedWrites).toEqual([]);
  for (const width of [1280, 390]) {
    await page.setViewportSize({ width, height: 900 });
    await page.getByRole("button", { name: /^Tools and layers:/ }).focus();
    await page.keyboard.press("Shift+Tab");
    await expect(page.getByLabel("Space drawing area", { exact: true })).toBeFocused();
    expect(await canvas.evaluate(element => element.matches(":focus-visible"))).toBe(true);
    expect(await page.evaluate(() => document.documentElement.scrollWidth > innerWidth + 1)).toBe(false);
    await page.screenshot({ path: testInfo.outputPath(`canvas-focus-${width}.png`), animations: "disabled" });
  }
});

for (const action of ["activate", "create"]) {
  test(`${action} waits for the same save and retains the draft, focus and retry on failure`, async ({ page }) => {
    const fixture = await compositionFixture(page);
    const held = deferred();
    fixture.put = async route => {
      await held.promise;
      await route.fulfill({ status: 500, json: { detail: "private-backend-error" } });
      return true;
    };
    await editAndDraw(page);
    await expect.poll(() => fixture.writes.length).toBe(1);
    await selector(page).click();
    const dialog = page.getByRole("dialog");
    const create = dialog.getByRole("button", { name: "Create space", exact: true });
    const target = action === "activate" ? otherSpace(page) : create;
    if (action === "create") await dialog.locator(".compositionCreateRow input").fill("New space");
    await target.click();
    held.resolve();
    await expect(dialog.getByRole("alert")).toHaveText("Could not save. Your changes are still in this editor.");
    await expect(dialog).not.toContainText("private-backend-error");
    await expect(target).toBeFocused();
    expect(fixture.actions).toEqual([]);
    expect(fixture.writes).toHaveLength(1);
    expect(fixture.writes[0].elements).toHaveLength(1);
    fixture.put = null;
    await target.press("Enter");
    await expect(dialog).toHaveCount(0);
    const name = action === "activate" ? "Other space" : "New space";
    await expect(page.getByRole("button", { name: "Space: " + name, exact: true })).toBeVisible();
    await page.waitForTimeout(650);
    expect(fixture.writes).toEqual([fixture.writes[0], fixture.writes[0]]);
    expect(fixture.actions).toHaveLength(1);
    expect(fixture.unexpectedWrites).toEqual([]);
  });
}

test("a newer edit during the save cancels the switch and remains undoable", async ({ page }) => {
  const fixture = await compositionFixture(page);
  const held = deferred();
  fixture.put = async () => { await held.promise; };
  const canvas = await editAndDraw(page);
  await expect.poll(() => fixture.writes.length).toBe(1);
  await selector(page).click();
  await otherSpace(page).click();
  await page.keyboard.press("Escape");
  await canvas.focus();
  await page.keyboard.press("Control+z");
  await expect(page.getByRole("dialog")).toHaveCount(0);
  held.resolve();
  await expect(selector(page)).toBeVisible();
  await expect.poll(() => fixture.writes.length).toBe(2);
  expect(fixture.writes[1].elements).toEqual([]);
  expect(fixture.actions).toEqual([]);
  await page.keyboard.press("Control+Shift+z");
  await expect.poll(() => fixture.writes.length).toBe(3);
  expect(fixture.writes[2].elements).toEqual(fixture.writes[0].elements);
  expect(fixture.actions).toEqual([]);
});

test("a failed autosave is visible, does not loop and can be retried without navigating", async ({ page }) => {
  const fixture = await compositionFixture(page);
  fixture.put = async route => {
    await route.fulfill({ status: 500, json: { detail: "private-backend-error" } });
    return true;
  };
  const canvas = await editAndDraw(page);
  const notice = page.locator(".compositionSaveNotice");
  await expect(notice.getByRole("alert")).toHaveText("Could not save. Your changes are still in this editor.");
  await expect(canvas).toBeFocused();
  await page.waitForTimeout(650);
  expect(fixture.writes).toHaveLength(1);
  fixture.put = null;
  await notice.getByRole("button", { name: "Save again" }).click();
  await expect(notice).toHaveCount(0);
  expect(fixture.writes).toEqual([fixture.writes[0], fixture.writes[0]]);
  expect(fixture.actions).toEqual([]);
});

for (const action of ["activate", "create"]) {
  test(`a lost ${action} response is reconciled without replaying the command`, async ({ page }) => {
    const fixture = await compositionFixture(page);
    await page.goto("/");
    await selector(page).click();
    fixture.afterOperation = route => route.abort();
    if (action === "create") {
      await page.locator(".compositionCreateRow input").fill("New space");
      await page.getByRole("button", { name: "Create space", exact: true }).click();
    } else await otherSpace(page).click();
    const name = action === "create" ? "New space" : "Other space";
    await expect(page.getByRole("button", { name: "Space: " + name, exact: true })).toBeVisible();
    await page.waitForTimeout(650);
    expect(fixture.actions).toHaveLength(1);
    expect(fixture.writes).toEqual([]);
  });
}

test("a lost creation and unavailable confirmation survive a second attempt without a second POST", async ({ page }) => {
  const fixture = await compositionFixture(page);
  await page.goto("/");
  await selector(page).click();
  const dialog = page.getByRole("dialog");
  await dialog.locator(".compositionCreateRow input").fill("Studio");
  const create = dialog.getByRole("button", { name: "Create space" });
  fixture.afterOperation = route => route.abort();
  fixture.read = route => route.abort();
  await create.click();
  await expect(dialog.getByRole("alert")).toContainText("Could not confirm the active space");
  await expect(create).toBeFocused();
  fixture.read = null;
  await create.press("Enter");
  await expect(dialog).toHaveCount(0);
  await expect(page.getByRole("button", { name: "Space: Studio" })).toBeVisible();
  expect(fixture.actions).toEqual(["POST /api/compositions"]);
  expect(fixture.writes).toEqual([]);
});

for (const operation of ["rename", "delete"]) {
  test(`${operation} of the current space waits for a saved draft and does not cause a stale PUT`, async ({ page }) => {
    const fixture = await compositionFixture(page);
    const held = deferred();
    fixture.put = async route => {
      await held.promise;
      await route.fulfill({ status: 500, json: { detail: "private-backend-error" } });
      return true;
    };
    await editAndDraw(page);
    await expect.poll(() => fixture.writes.length).toBe(1);
    await selector(page).click();
    const dialog = page.getByRole("dialog");
    const active = dialog.locator(".compositionRow").filter({ has: page.locator(".isActive") });
    if (operation === "rename") {
      await active.getByRole("button", { name: "Rename space" }).click();
      await dialog.locator(".compositionRow input").fill("Studio");
    } else await active.getByRole("button", { name: "Delete space" }).click();
    const apply = dialog.getByRole("button", { name: operation === "rename" ? "Save name" : "Confirm delete" });
    await apply.click();
    held.resolve();
    await expect(dialog.getByRole("alert")).toContainText("Could not save.");
    expect(fixture.actions).toEqual([]);
    fixture.put = null;
    await apply.click();
    const name = operation === "rename" ? "Studio" : "Other space";
    await expect(dialog.locator(".compositionSelectButton.isActive")).toContainText(name);
    await page.keyboard.press("Escape");
    await expect(page.getByRole("button", { name: "Space: " + name })).toBeVisible();
    await page.waitForTimeout(600);
    expect(fixture.writes).toEqual([fixture.writes[0], fixture.writes[0]]);
    expect(fixture.actions).toEqual([(operation === "rename" ? "PATCH" : "DELETE") + " /api/compositions/" + fixture.composition.id]);
    if (operation === "rename") {
      await page.locator("canvas.viewportCanvas").focus();
      await page.keyboard.press("Control+z");
      await expect.poll(() => fixture.writes.length).toBe(3);
      expect(fixture.writes[2].name).toBe("Studio");
      expect(fixture.writes[2].elements).toEqual([]);
    }
  });
}

test("a timed out write releases the queue, preserves the draft, and allows an explicit retry", async ({ page }) => {
  // Shorten only the composition request deadline. The real transport must attach an abort signal.
  await page.addInitScript(() => {
    const deadline = AbortSignal.timeout.bind(AbortSignal);
    AbortSignal.timeout = ms => deadline(ms === 30_000 ? 300 : ms);
  });
  const fixture = await compositionFixture(page);
  const held = deferred();
  fixture.put = async route => {
    await held.promise;
    await route.abort();
    return true;
  };
  const canvas = await editAndDraw(page);
  const notice = page.locator(".compositionSaveNotice");
  try {
    await expect(notice.getByRole("alert")).toContainText("Could not save.");
    expect(fixture.writes).toHaveLength(1);
    fixture.put = null;
    await notice.getByRole("button", { name: "Save again" }).click();
    await expect(notice).toHaveCount(0);
    await expect(canvas).toBeFocused();
    expect(fixture.writes).toEqual([fixture.writes[0], fixture.writes[0]]);
  } finally {
    held.resolve();
  }
});

test("an incomplete activation response is checked against the server before entering the new space", async ({ page }) => {
  const fixture = await compositionFixture(page);
  const errors = [];
  page.on("pageerror", error => errors.push(error.message));
  let checks = 0;
  await page.goto("/");
  await selector(page).click();
  fixture.afterOperation = (route, response) => route.fulfill({ json: { id: response.id } });
  fixture.read = (route, current) => {
    checks++;
    return route.fulfill({ json: current });
  };
  await otherSpace(page).click();
  await expect(page.getByRole("button", { name: "Space: Other space" })).toBeVisible();
  expect(checks).toBe(1);
  expect(fixture.actions).toHaveLength(1);
  expect(fixture.writes).toEqual([]);
  expect(errors).toEqual([]);
});

test("cancelled and invalid drags keep the saved measurement and its undo history", async ({ page }) => {
  const fixture = await compositionFixture(page);
  const canvas = await editAndDraw(page);
  await expect.poll(() => fixture.writes.length).toBe(1);
  const original = fixture.writes[0].elements;
  await page.getByRole("button", { name: "Select", exact: true }).click();
  const box = await canvas.boundingBox();
  const a = { x: box.x + box.width * 0.6, y: box.y + box.height * 0.5 };
  const b = { x: box.x + box.width * 0.8, y: box.y + box.height * 0.65 };
  await page.mouse.click((a.x + b.x) / 2, (a.y + b.y) / 2);
  await page.mouse.move(a.x, a.y);
  await page.mouse.down();
  await page.mouse.move(a.x + 60, a.y - 90, { steps: 6 });
  // Keep the preview open beyond the autosave interval.
  await page.waitForTimeout(700);
  await page.keyboard.press("Escape");
  await page.mouse.up();
  expect(fixture.writes).toHaveLength(1);
  await page.mouse.move(a.x, a.y);
  await page.mouse.down();
  await page.mouse.move(b.x, b.y, { steps: 5 });
  await page.mouse.up();
  await expect(page.getByRole("alert").filter({ hasText: "Check the shape" })).toBeVisible();
  await page.waitForTimeout(700);
  expect(fixture.writes).toHaveLength(1);
  await page.keyboard.press("ArrowRight");
  await expect(page.locator(".drawingError")).toHaveCount(0);
  await expect.poll(() => fixture.writes.length).toBe(2);
  expect(fixture.writes[1].elements[0].props.a.x).toBeCloseTo(original[0].props.a.x + 0.1);
  await page.keyboard.press("Control+z");
  await expect.poll(() => fixture.writes.length).toBe(3);
  expect(fixture.writes[2].elements).toEqual(original);
  expect(fixture.unexpectedWrites).toEqual([]);
});

test("a transparent initial area leaves rooms selectable and has a single undoable choice", async ({ page }) => {
  const fixture = await compositionFixture(page, { renderMode: "vector2d" });
  const area = (id, extent, opacity) => ({
    id, type: "fixture.area", name: id, position: { x: 0, y: 0, z: 0 }, rotation: { x: 0, y: 0, z: 0 },
    props: { opacity, vertices: [[-1, -1], [-1, 1], [1, 1], [1, -1]].map(([x, z]) => ({ x: x * extent, z: z * extent })) },
  });
  fixture.composition.elements = [area("Room", 1, 1), area("Property", 5, 0)];
  const originalMeta = { source: "synthetic", georeference: { latitude: 1, longitude: 2 } };
  fixture.composition.meta = originalMeta;
  await page.route("**/api/extensions", route => route.fulfill({ json: [{
    id: "fixture", name: "Fixture", version: "test", frontend: {
      kind: "module-federation", remote_entry_url: "/area.js", scope: "areaFixture", module: "./activate",
    },
  }] }));
  await page.route("**/area.js", route => route.fulfill({ contentType: "application/javascript", body: `
    window.areaFixture = { init() {}, get: () => () => ({ activate(host) {
      host.registerElementType({
        type: "fixture.area", name: "Area", layerGroup: "areas", editorPath: "polygon",
        getMain2DBounds(element) {
          const [a,, b] = element.props.vertices;
          return { minX: a.x, minZ: a.z, maxX: b.x, maxZ: b.z };
        },
      });
    } }) };
  ` }));
  const box = page.getByRole("checkbox", { name: "Use as initial view" });
  const layer = name => page.locator(".layerMainButton").filter({ hasText: name });
  const canvas = page.locator("canvas.viewportCanvas");
  const latest = () => fixture.writes.at(-1);
  const currentArea = () => latest()?.meta.initial_view_area_id;
  await page.goto("/");
  await page.getByRole("button", { name: "Edit", exact: true }).click();
  // The fixture is a deferred extension. Its layer moves from the generic
  // list into Areas once registered, which can interrupt a double-click.
  await expect(layer("Room").locator(".layerMainMeta")).toContainText("Area");
  await layer("Room").dblclick();
  await expect(box).not.toBeChecked();
  expect(fixture.writes).toEqual([]);
  fixture.put = async route => {
    await route.fulfill({ status: 500, json: { detail: "failed" } });
    return true;
  };
  await box.check();
  await expect.poll(currentArea).toBe("Room");
  await expect(box).toBeChecked();
  await page.keyboard.press("Escape");
  fixture.put = null;
  await page.getByRole("button", { name: "Save again" }).click();
  await expect(page.locator(".compositionSaveNotice")).toBeHidden();
  expect(fixture.writes).toEqual([fixture.writes[0], fixture.writes[0]]);
  await layer("Property").dblclick();
  await expect(box).toHaveAccessibleDescription(/Room/);
  await box.check();
  await expect.poll(currentArea).toBe("Property");
  expect(latest().meta).toEqual({ ...originalMeta, initial_view_area_id: "Property" });
  expect(latest().elements).toEqual(fixture.composition.elements);
  await page.keyboard.press("Escape");
  await canvas.press("Control+z");
  await expect.poll(currentArea).toBe("Room");
  await canvas.press("Control+Shift+z");
  await expect.poll(currentArea).toBe("Property");

  await page.reload();
  await expect(page.getByRole("button", { name: "Show all", exact: true })).toBeVisible();
  await page.getByRole("button", { name: "Edit", exact: true }).click();
  await expect(layer("Room").locator(".layerMainMeta")).toContainText("Area");
  await canvas.dblclick();
  await expect(page.getByRole("dialog")).toHaveAccessibleName(/Room/);
  await expect(box).not.toBeChecked();
  await page.keyboard.press("Escape");
  await layer("Property").dblclick();
  await expect(box).toBeChecked();
  await page.getByRole("dialog").getByRole("textbox").fill("Plot");
  await expect.poll(() => latest().elements[1].name).toBe("Plot");
  expect(currentArea()).toBe("Property");
  const renamedElements = latest().elements;
  await box.uncheck();
  await expect.poll(() => latest().meta).toEqual(originalMeta);
  await box.check();
  await expect.poll(currentArea).toBe("Property");
  await page.keyboard.press("Escape");
  await canvas.press("Delete");
  await expect.poll(() => latest().elements.length).toBe(1);
  expect(latest().meta).toEqual(originalMeta);
  await canvas.press("Control+z");
  await expect.poll(currentArea).toBe("Property");
  expect(latest().elements).toEqual(renamedElements);

  // Alt-drag the free part of the property. Only the original is the initial area.
  await page.getByRole("button", { name: "Select", exact: true }).click();
  const bounds = await canvas.boundingBox();
  const x = bounds.x + bounds.width / 2 + 140;
  const y = bounds.y + bounds.height / 2;
  await page.keyboard.down("Alt");
  await page.mouse.move(x, y);
  await page.mouse.down();
  await page.mouse.move(x + 50, y, { steps: 5 });
  await page.mouse.up();
  await page.keyboard.up("Alt");
  await expect.poll(() => latest().elements.length).toBe(3);
  expect(latest().elements[2].name).toBe("Plot");
  expect(latest().elements[2].id).not.toBe("Property");
  expect(currentArea()).toBe("Property");
  expect(fixture.unexpectedWrites).toEqual([]);
});
