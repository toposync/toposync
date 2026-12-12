const { test, expect } = require("@playwright/test");
const { compositionFixture, deferred, editAndDraw, selector } = require("./fixtures/composition");

const reference = {
  version: 1, latitude: -27, longitude: -48, rotationDegrees: 0, scale: 1,
  axes: "x-east-z-south", units: "metres",
};

async function mapFixture(page) {
  const fixture = await compositionFixture(page);
  fixture.composition.meta = { georeference: reference, unrelated: "preserved" };
  fixture.patches = [];
  await page.route("**/api/maps/config", route => route.fulfill({ json: {
    background: { id: "fixture", name: "Fixture", url: "/tiles/{z}/{x}/{y}", attribution: "Fixture", nativeZoom: 19 },
    geocoding: { name: "Fixture", host: "fixture.invalid", attribution: "Fixture" },
  } }));
  await page.route("**/api/maps/compositions", route => route.fulfill({ json: [fixture.composition, fixture.other] }));
  await page.route(`**/api/compositions/${fixture.composition.id}/meta`, async route => {
    expect(route.request().method()).toBe("PATCH");
    const body = route.request().postDataJSON();
    fixture.patches.push(body);
    await fixture.holdPatch;
    if (fixture.conflict) return route.fulfill({ status: 409, json: { detail: "Changed" } });
    const current = fixture.writes.at(-1) ?? fixture.composition;
    return route.fulfill({ json: { ...current, meta: { ...current.meta, ...body.changes } } });
  });
  return fixture;
}

async function editPosition(page) {
  await page.getByRole("button", { name: "Position on map", exact: true }).click();
  const dialog = page.getByRole("dialog", { name: "Position on map", exact: true });
  await page.getByRole("button", { name: "Continue without background", exact: true }).click();
  await dialog.getByText("Manual anchor and accuracy", { exact: true }).click();
  await dialog.getByLabel("Latitude", { exact: true }).fill("-27.5");
  await dialog.getByRole("button", { name: "Save position", exact: true }).click();
  return dialog;
}

test("a failed draft save prevents positioning a different composition until the draft is confirmed", async ({ page }) => {
  const fixture = await mapFixture(page);
  const held = deferred();
  fixture.put = async route => {
    await held.promise;
    await route.fulfill({ status: 500, json: { detail: "Write failed" } });
    return true;
  };
  await editAndDraw(page);
  await expect.poll(() => fixture.writes.length).toBe(1);
  await selector(page).click();
  const dialog = page.getByRole("dialog", { name: "Compositions" });
  const position = dialog.getByRole("button", { name: "Position on map: Other space" });
  await position.click();
  held.resolve();
  await expect(dialog.getByRole("alert")).toHaveText("Could not save. Your changes are still in this editor.");
  expect(fixture.actions).toEqual([]);
  expect(fixture.writes[0].elements).toHaveLength(1);
  await expect(page.getByRole("dialog", { name: "Position on map" })).toHaveCount(0);

  fixture.put = null;
  await position.click();
  await expect(page.getByRole("dialog", { name: "Position on map", exact: true })).toBeVisible();
  // An activated snapshot must remain clean beyond the 400 ms autosave interval.
  await page.waitForTimeout(600);
  expect(fixture.actions).toEqual([`POST /api/compositions/${fixture.other.id}/activate`]);
  expect(fixture.writes).toEqual([fixture.writes[0], fixture.writes[0]]);
  expect(fixture.unexpectedWrites).toEqual([]);
});

test("positioning from the main screen opens only the space confirmed after a failed activation", async ({ page }) => {
  const fixture = await mapFixture(page);
  await page.goto("/");
  await selector(page).click();
  const selectorDialog = page.getByRole("dialog", { name: "Compositions" });
  const position = selectorDialog.getByRole("button", { name: "Position on map: Other space" });
  const activeReads = [];
  fixture.read = (route, current) => {
    activeReads.push(current.id);
    return route.fulfill({ json: current });
  };
  await page.route(`**/api/compositions/${fixture.other.id}/activate`, route =>
    route.fulfill({ status: 500, json: { detail: "internal activation error" } }), { times: 1 });
  await position.click();
  await expect(selectorDialog.getByRole("alert")).toHaveText("Could not open this composition. Try again.");
  expect(activeReads).toEqual([fixture.composition.id]);
  expect(fixture.actions).toEqual([]);
  await expect(page.getByRole("dialog", { name: "Position on map" })).toHaveCount(0);

  await position.click();
  const dialog = page.getByRole("dialog", { name: "Position on map", exact: true });
  await page.getByRole("button", { name: "Continue without background", exact: true }).click();
  await dialog.getByText("Manual anchor and accuracy", { exact: true }).click();
  await expect(dialog.getByLabel("Latitude", { exact: true })).toHaveValue("0");
  let request;
  await page.route(`**/api/compositions/${fixture.other.id}/meta`, route => {
    request = route.request();
    return route.fulfill({ json: { ...fixture.other, meta: request.postDataJSON().changes } });
  });
  await dialog.getByLabel("Latitude", { exact: true }).fill("-22");
  await dialog.getByRole("button", { name: "Save position", exact: true }).click();
  await expect(dialog).toBeHidden();
  expect(request.method()).toBe("PATCH");
  expect(request.postDataJSON()).toMatchObject({ changes: { georeference: { latitude: -22 } }, expected: { georeference: null } });
  expect(fixture.patches).toEqual([]);
  expect(fixture.writes).toEqual([]);
  expect(fixture.unexpectedWrites).toEqual([]);
});

test("position changes wait for the previous save and a conflict retains the manual adjustment", async ({ page }) => {
  const fixture = await mapFixture(page);
  const held = deferred();
  fixture.put = async () => { await held.promise; };
  fixture.conflict = true;
  await editAndDraw(page);
  await expect.poll(() => fixture.writes.length).toBe(1);
  const dialog = await editPosition(page);
  try {
    await expect(dialog.getByRole("button", { name: "Saving…" })).toBeDisabled();
    expect(fixture.patches).toHaveLength(0);
  } finally {
    held.resolve();
  }
  await expect(dialog.getByRole("alert")).toContainText("composition changed elsewhere");
  await expect(dialog.getByLabel("Latitude", { exact: true })).toHaveValue("-27.5");
  fixture.conflict = false;
  await dialog.getByRole("button", { name: "Save position", exact: true }).click();
  await expect(dialog).toBeHidden();
  const change = { changes: { georeference: { ...reference, latitude: -27.5 } }, expected: { georeference: reference } };
  expect(fixture.patches).toEqual([change, change]);
  await page.waitForTimeout(600);
  expect(fixture.writes).toHaveLength(1);
  expect(fixture.writes[0].elements).toHaveLength(1);
  expect(fixture.unexpectedWrites).toEqual([]);
});

// Stand in for an extension that started processing before the map dialog opened.
function registerDelayedTool(host) {
  host.registerElementType({ type: "fixture.item", name: "Delayed item", placeable: false });
  host.registerEditorTool({
    id: "fixture.tool", name: "Pending operation",
    createSession(context) {
      return {
        onPointerEvent(event) {
          if (event.kind === "down") {
            window.addEventListener("fixture:complete", () => context.createElement("fixture.item"), { once: true });
          }
        },
      };
    },
  });
}

test("a metadata response cannot acknowledge an extension edit completed while the map is saving", async ({ page }) => {
  const fixture = await mapFixture(page);
  await page.route("**/api/extensions", route => route.fulfill({ json: [{
    id: "fixture", name: "Fixture", version: "test", frontend: {
      kind: "module-federation", remote_entry_url: "/fixture-map.js", scope: "fixtureMap", module: "./activate",
    },
  }] }));
  await page.route("**/fixture-map.js", route => route.fulfill({
    contentType: "application/javascript",
    body: `window.fixtureMap = { init() {}, get: () => () => ({ activate: ${registerDelayedTool.toString()} }) };`,
  }));
  await page.goto("/");
  await expect(selector(page)).toBeVisible();
  await page.locator('button[aria-label="Edit"]').click();
  await page.getByRole("button", { name: "Pending operation", exact: true }).click();
  await page.getByLabel("Composition drawing area", { exact: true }).click();
  const held = deferred();
  fixture.holdPatch = held.promise;
  const dialog = await editPosition(page);
  try {
    await expect.poll(() => fixture.patches.length).toBe(1);
    await page.evaluate(() => window.dispatchEvent(new Event("fixture:complete")));
    // If the autosave were independent it would now send the old geographic position.
    await page.waitForTimeout(600);
    expect(fixture.writes).toHaveLength(0);
  } finally {
    held.resolve();
  }
  await expect(dialog).toBeHidden();
  await expect.poll(() => fixture.writes.length).toBe(1);
  expect(fixture.writes[0].meta).toEqual({ georeference: { ...reference, latitude: -27.5 }, unrelated: "preserved" });
  expect(fixture.writes[0].elements).toMatchObject([{ type: "fixture.item" }]);
  await page.waitForTimeout(600);
  expect(fixture.writes).toHaveLength(1);
  expect(fixture.unexpectedWrites).toEqual([]);
});
