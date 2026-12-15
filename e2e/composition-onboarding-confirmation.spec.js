const { test, expect } = require("@playwright/test");
const { compositionFixture } = require("./fixtures/composition");

// Drive the real first-steps flow without contacting a camera or starting discovery.
function registerFirstSteps(host) {
  host.registerElementType({ type: "fixture.area", name: "Area", placeable: false });
  host.registerEditorTool({
    id: "fixture.draw", name: "Draw an area",
    createSession(context) {
      return {
        onPointerEvent(event) {
          if (event.kind !== "down") return;
          const id = context.createElement("fixture.area", { position: event.world });
          context.openEditor(id);
        },
      };
    },
  });
  host.registerEditorTool({ id: "fixture.place", name: "Place a camera", createSession: () => ({}) });
  host.registerSettingsPanel({
    id: "fixture", name: "Camera settings",
    firstSteps: {
      areaTool: "fixture.draw", areaType: "fixture.area", placementTool: "fixture.place",
      placementType: "fixture.camera", mappingAction: "map",
      hasDevices: () => false, placement: () => null, matches: () => false, mappingSource: () => undefined,
    },
    render: ({ firstSteps }) => firstSteps ? "Camera setup for " + firstSteps.areaName : "Camera setup",
  });
}

test("first steps stay on the named area until the first edit is confirmed, then advance exactly once", async ({ page }) => {
  const fixture = await compositionFixture(page);
  await page.route("**/api/compositions", route => route.fulfill({ json: {
    active_composition_id: fixture.composition.id, compositions: [fixture.composition],
  } }));
  await page.route("**/api/extensions", route => route.fulfill({ json: [{
    id: "fixture", name: "Setup", version: "test", frontend: {
      kind: "module-federation", remote_entry_url: "/fixture-guide.js", scope: "fixtureGuide", module: "./activate",
    },
  }] }));
  await page.route("**/fixture-guide.js", route => route.fulfill({
    contentType: "application/javascript",
    body: `window.fixtureGuide = { init() {}, get: () => () => ({ activate: ${registerFirstSteps.toString()} }) };`,
  }));
  fixture.put = async route => {
    await route.fulfill({ status: 500, json: { detail: "Save failed" } });
    return true;
  };
  await page.goto("/");
  await page.getByRole("button", { name: "Set up my first notification" }).click();
  await page.getByLabel("Composition drawing area", { exact: true }).click();
  const area = page.getByRole("dialog", { name: "What is this place called?" });
  const field = area.getByLabel("Area name");
  const save = area.getByRole("button", { name: "Save area and connect camera" });
  await field.fill("Garage");
  await save.click();
  await expect(area.getByRole("alert")).toContainText("Could not confirm your changes");
  await expect(field).toHaveValue("Garage");
  expect(new URL(page.url()).pathname).toBe("/");
  expect(fixture.actions).toEqual([]);
  // An explicit confirmation must also cancel the delayed autosave for that revision.
  await page.waitForTimeout(600);
  expect(fixture.writes.filter(write => write.elements[0]?.name === "Garage")).toHaveLength(1);
  const failed = fixture.writes.at(-1);
  expect(failed.elements).toMatchObject([{ type: "fixture.area", name: "Garage" }]);

  fixture.put = null;
  await save.click();
  await expect(page.getByText("Camera setup for Garage", { exact: true })).toBeVisible();
  await expect(page).toHaveURL(/\/settings\?panel=fixture&guided=1/);
  await page.waitForTimeout(600);
  expect(fixture.writes.filter(write => write.elements[0]?.name === "Garage")).toHaveLength(2);
  expect(fixture.writes.at(-1)).toEqual(failed);
  expect(fixture.unexpectedWrites).toEqual([]);
});
