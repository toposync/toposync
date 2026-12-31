const { test, expect } = require("@playwright/test");
const { installPipelineEditorFixture } = require("./fixtures/pipeline-editor");

test.beforeEach(async ({ page }) => {
  await page.addInitScript(() => { if (!localStorage.getItem("toposync.locale")) localStorage.setItem("toposync.locale", "en"); });
});

test("the flow list filters by camera, name and status without requesting aggregate telemetry", async ({ page }) => {
  const fixture = await installPipelineEditorFixture(page);
  const telemetry = [];
  page.on("request", request => {
    if (request.url().includes("/telemetry/")) telemetry.push(request.url());
  });
  await page.goto("/settings/pipelines");
  const search = page.getByRole("searchbox", { name: "Flow or camera" });
  const status = page.getByRole("combobox", { name: "Status" });
  const editable = page.locator('[data-flow-action="open:layout_fixture"]');
  const generated = page.locator('[data-flow-action="open:implicit__fixture"]');
  await expect(editable).toContainText("Câmera simulada");
  await expect(generated).toBeHidden();
  await page.getByRole("button", { name: /System flows/ }).click();
  await expect(generated).toBeVisible();
  await expect(generated).toContainText("Read-only");
  await search.fill("camera VALIDACAO");
  await expect(editable).toBeVisible();
  await expect(generated).toBeHidden();
  await status.selectOption("enabled");
  await expect(editable).toBeHidden();
  await page.getByRole("button", { name: "Clear filters" }).click();
  await expect(search).toHaveValue("");
  await expect(status).toHaveValue("all");
  await search.fill("generated");
  expect(telemetry).toEqual([]);
  await generated.click();
  await expect(page.locator("#pipeline-enabled")).toBeDisabled();
  await page.locator(".pipelinesMoreActions summary").click();
  await expect(page.locator(".pipelinesMoreActions .pillButtonDanger")).toBeDisabled();
  await page.goBack();
  await expect(search).toHaveValue("generated");
  await expect(generated).toBeFocused();
  await expect(page.getByRole("alert")).toHaveCount(0);
  expect(fixture.unexpected).toEqual([]);
});

test.describe("mobile flow list", () => {
  test.use({ hasTouch: true, viewport: { width: 320, height: 640 } });

  test("long labels fit and returning from the editor restores the camera filter, scroll and focus", async ({ page }) => {
    const { pipeline } = await installPipelineEditorFixture(page);
    const pipelines = Array.from({ length: 35 }, (_, index) => ({
      ...pipeline, name: "flow_" + index, display_name: pipeline.display_name + " " + index,
    }));
    await page.route("**/api/pipelines", route => route.fulfill({ json: { pipelines } }));
    await page.addInitScript(() => localStorage.setItem("toposync.locale", "pt-BR"));
    await page.goto("/settings/pipelines");
    const search = page.getByRole("searchbox");
    const status = page.locator(".pipelineCatalog select");
    await search.fill("camera");
    await status.selectOption("disabled");
    const list = page.locator(".pipelineCatalogScroll");
    const target = page.locator('[data-flow-action="open:flow_30"]');
    await target.scrollIntoViewIfNeeded();
    const scrollTop = await list.evaluate(element => element.scrollTop);
    expect(scrollTop).toBeGreaterThan(0);
    expect(await list.evaluate(element => element.scrollWidth - element.clientWidth)).toBeLessThanOrEqual(1);
    await target.tap();
    await expect(page.locator("#pipeline-enabled")).toBeVisible();
    await page.locator(".pipelinesTopbar > button").tap();
    await expect(search).toHaveValue("camera");
    await expect(status).toHaveValue("disabled");
    await expect(target).toBeFocused();
    await expect.poll(() => list.evaluate(element => element.scrollTop)).toBeCloseTo(scrollTop, 0);
  });
});

test("loading errors are distinct from an empty list and a failed create preserves the name", async ({ page }) => {
  await installPipelineEditorFixture(page);
  const created = [], deleted = [];
  let failLoading = true;
  await page.route("**/api/pipelines", route => {
    if (route.request().method() === "GET") {
      if (failLoading) return route.fulfill({ status: 503, json: { detail: "List unavailable" } });
      return route.fulfill({ json: { pipelines: [] } });
    }
    if (route.request().method() !== "POST") return route.fallback();
    created.push(route.request().postDataJSON());
    if (created.length === 1) return route.fulfill({ status: 503, json: { detail: "Create rejected" } });
    return route.fulfill({ json: { ...created[1], name: "created_flow" } });
  });
  await page.route("**/api/pipelines/created_flow", route => {
    if (route.request().method() !== "DELETE") return route.fallback();
    deleted.push(route.request().method());
    return route.fulfill({ json: created[1] });
  });
  await page.goto("/settings/pipelines");
  const name = page.locator("#pipeline-create-name");
  await expect(page.getByRole("alert")).toContainText("List unavailable");
  await expect(name).toBeHidden();
  failLoading = false;
  await page.getByRole("button", { name: "Retry" }).click();
  await expect(page.getByText("No flows created yet.")).toBeVisible();
  const create = page.locator(".pipelinesCreate button");
  await expect(create).toBeDisabled();
  await name.fill("North entrance");
  await name.press("Enter");
  await expect(page.getByRole("alert")).toContainText("Create rejected");
  await expect(name).toHaveValue("North entrance");
  await create.click();
  await expect(page).toHaveURL(/\/settings\/pipelines\/created_flow$/);
  await expect(page.locator("#pipeline-enabled")).toBeVisible();
  expect(created.map(flow => flow.display_name)).toEqual(["North entrance", "North entrance"]);
  await page.locator(".pipelinesMoreActions summary").click();
  const remove = page.locator(".pipelinesMoreActions .pillButtonDanger");
  page.once("dialog", dialog => dialog.dismiss());
  await remove.click();
  expect(deleted).toEqual([]);
  page.once("dialog", dialog => dialog.accept());
  await remove.click();
  await expect(page).toHaveURL(/\/settings\/pipelines$/);
  await expect(page.getByText("No flows created yet.")).toBeVisible();
  await expect(name).toBeFocused();
  expect(deleted).toEqual(["DELETE"]);
});

test("the flow shortcut opens its metrics and back restores the filtered list", async ({ page }) => {
  await installPipelineEditorFixture(page);
  await page.goto("/settings/pipelines");
  const search = page.getByRole("searchbox", { name: "Flow or camera" });
  await search.fill("layout_fixture");
  const metrics = page.getByRole("button", { name: /View metrics for Fluxo/ });
  const request = page.waitForRequest("**/api/pipelines/telemetry/all/captures?*");
  await metrics.click();
  await expect(page.locator(".activityMetrics")).toBeVisible();
  expect(new URL((await request).url()).searchParams.getAll("pipeline_name")).toEqual(["layout_fixture"]);
  await page.goBack();
  await expect(search).toHaveValue("layout_fixture");
  await expect(metrics).toBeFocused();
});

test("the camera recipe creates a disabled draft for the linked source", async ({ page }) => {
  await installPipelineEditorFixture(page);
  const created = [];
  await page.route("**/api/pipelines", route => {
    if (route.request().method() !== "POST") return route.fallback();
    created.push(route.request().postDataJSON());
    return route.fulfill({ json: { ...created[0], name: "new_camera" } });
  });
  await page.goto("/settings/pipelines?recipe=observe_human_motion&camera_id=fixture");
  await page.getByRole("button", { name: /Create disabled observation flow for Câmera simulada/ }).click();
  await expect(page).toHaveURL(/\/settings\/pipelines\/new_camera$/);
  await expect(page.locator("#pipeline-enabled")).not.toBeChecked();
  expect(created).toHaveLength(1);
  expect(created[0].enabled).toBe(false);
  expect(created[0].graph.nodes).toMatchObject([
    { operator: "camera.source", config: { camera_id: "fixture", source_id: "main" } },
  ]);
});

test("opening a specific flow from the catalog leaves an unrelated alert behind", async ({ page }) => {
  await installPipelineEditorFixture(page);
  await page.addInitScript(() => localStorage.setItem("toposync.render_mode.v1", "captures"));
  const notice = {id: "unrelated", title: "Different flow", type: "pipelines.event", priority: "high",
    createdAt: new Date().toISOString(), payload: {priority: "high", pipeline_name: "different_flow"}};
  await page.route(/\/api\/notifications(?:\?.*)?$/, route => route.fulfill({json: { notifications: [notice], next_cursor: null }}));
  await page.route("**/api/notifications/unrelated", route => route.fulfill({json: notice}));
  await page.goto("/");
  await page.locator(".notificationCard", {hasText: notice.title}).first().click();
  await expect(page.locator(".clearNotificationFocus")).toBeVisible();
  await page.getByRole("button", {name: "Flows and detections", exact: true}).click();
  const request = page.waitForRequest("**/api/pipelines/telemetry/all/captures?*");
  await page.getByRole("button", {name: /View metrics for Fluxo/}).click();
  const query = new URL((await request).url()).searchParams;
  expect(query.getAll("pipeline_name")).toEqual(["layout_fixture"]);
  expect(query.has("notification_id")).toBe(false);
  await expect(page.locator(".clearNotificationFocus")).toHaveCount(0);
});
