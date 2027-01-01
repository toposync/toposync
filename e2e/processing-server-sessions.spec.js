const { expect, test } = require("@playwright/test");
const { installPipelineEditorFixture } = require("./fixtures/pipeline-editor");

test("detector sessions include custom models and distinguish missing counts from zero", async ({ page }) => {
  const state = await installPipelineEditorFixture(page);
  await page.addInitScript(() => localStorage.setItem("toposync.locale", "en"));
  const model = { model_id: "custom_detector", task: "detection", artifact_exists: true };
  const vision = {
    models_installed: [
      { ...model, loaded_sessions: [{ consumer_count: 14 }, { consumer_count: 2 }] },
      { ...model, model_id: "standby", loaded_sessions: [] },
      { ...model, model_id: "legacy", loaded_sessions: [{ session_providers: ["CPUExecutionProvider"] }] },
      { ...model, model_id: "unknown" },
      { ...model, model_id: "missing_weights", artifact_exists: false, loaded_sessions: [] },
      { ...model, model_id: "classifier", task: "classification", loaded_sessions: [{}] },
    ],
  };
  await page.route("**/api/processing-servers/local/status", route => route.fulfill({ json: { ok: true, status: { vision } } }));
  await page.goto("/settings/processing-servers?server=local");
  await page.getByText("Technical details", { exact: true }).click();
  await expect(page.getByText("custom_detector • Detection sessions (2) • Consumers (16)")).toBeVisible();
  await expect(page.getByText("standby • Detection sessions (0) • Consumers (0)")).toBeVisible();
  await expect(page.getByText("legacy • Detection sessions (1) • Consumers (—)")).toBeVisible();
  await expect(page.getByText("unknown • Detection sessions (—) • Consumers (—)")).toBeVisible();
  await expect(page.getByText(/missing_weights|classifier/)).toHaveCount(0);

  vision.models_installed = [{ ...model, loaded_sessions: [{ consumer_count: 0 }] }];
  await page.getByTitle("Test connection").click();
  await expect(page.getByText("custom_detector • Detection sessions (1) • Consumers (0)")).toBeVisible();
  await expect(page.getByText("standby", { exact: false })).toHaveCount(0);
  expect(state.unexpected).toEqual([]);
});
