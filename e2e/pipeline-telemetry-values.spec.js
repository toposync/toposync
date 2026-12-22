const { test, expect } = require("@playwright/test");
const { installPipelineEditorFixture, openPipelineEditor } = require("./fixtures/pipeline-editor");

for (const aggregate of [false, true]) {
  test(`external metric values are visible in ${aggregate ? "aggregate" : "pipeline"} chart`, async ({ page }) => {
    const fixture = await installPipelineEditorFixture(page);
    fixture.pipeline.graph.nodes[1] = { id: "store", operator: "external.privacy", config: {} };
    const metrics = [
      { id: "external.risk", label: "Risk score", minimum: 0, maximum: 1 },
      { id: "external.threshold", label: "Risk threshold", minimum: 0, maximum: 1 },
    ];
    await page.route("**/api/pipelines/operators", route => route.fulfill({ json: { operators: [
      { id: "camera.source", inputs: [], outputs: [{ name: "out" }], defaults: {}, config_schema: {} },
      { id: "external.privacy", inputs: [{ name: "in", required: true }], outputs: [{ name: "out" }],
        defaults: {}, config_schema: {}, telemetry_metrics: metrics },
    ] } }));
    let score = .82;
    const snapshot = metric => ({
      metric_id: metric, node_id: "store", bucket_seconds: 60, histogram_min: 0, histogram_max: 1,
      points: [{ bucket_start_s: Math.floor(Date.now() / 60000) * 60, count: 4,
        avg: metric === "external.risk" ? score : .5,
        min: metric === "external.risk" ? score - .1 : .5,
        max: metric === "external.risk" ? score + .1 : .5 }],
    });
    await page.route("**/telemetry/numeric?*", route => {
      const query = new URL(route.request().url()).searchParams;
      return route.fulfill({ json: snapshot(query.get("metric_id")) });
    });
    await page.route("**/telemetry/all/numeric?*", route => route.fulfill({ json: {
      series: new URL(route.request().url()).searchParams.getAll("metric_id").map(snapshot),
    } }));
    await page.route("**/telemetry/all/image-markers?*", route => route.fulfill({ json: { markers: [] } }));
    if (aggregate) await page.goto("/settings/pipelines");
    else await openPipelineEditor(page);
    const risk = page.locator(".pipelinesTelemetryLegendItem").filter({ hasText: "Risk score" });
    const threshold = page.locator(".pipelinesTelemetryLegendItem").filter({ hasText: "Risk threshold" });
    await expect(risk).toHaveText(/Risk score.*0[.,]82/);
    await expect(threshold).toHaveText(/Risk threshold.*0[.,]5/);
    await expect(risk).toHaveAttribute("title", /0[.,]72.*0[.,]92/);
    const dots = page.locator("svg.pipelinesTelemetryTimeline circle");
    await expect(dots).toHaveCount(2);
    const ys = await dots.evaluateAll(items => items.map(item => Number(item.getAttribute("cy"))));
    expect(ys.every(Number.isFinite)).toBe(true);
    expect(ys[0]).toBeLessThan(ys[1]);
    score = .37;
    await page.locator(".card").filter({ has: risk }).getByRole("button", { name: /^(Refresh|Atualizar)$/ }).click();
    await expect(risk).toHaveText(/Risk score.*0[.,]37/);
    await risk.click();
    await expect(risk).toHaveAttribute("aria-pressed", "false");
    await expect(dots).toHaveCount(1);
    expect(fixture.unexpected).toEqual([]);
  });
}


test("operator panel opens a metric with the host step identity", async ({ page }) => {
  const { openComponent } = require("./fixtures/openComponent");
  await openComponent(page, "operator-panel");
  await page.getByRole("button", { name: "Score history" }).click();
  expect(JSON.parse(await page.locator("#metric").textContent())).toEqual({
    stepUid: "uid_first", nodeId: "first", operatorId: "external.analyze",
    metricId: "external.score", configKey: "limit", label: "Score", value: 3,
  });
});
