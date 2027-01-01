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
    if (aggregate) {
      await page.goto("/settings/pipelines");
      await page.getByTestId("pipelines-metrics").click();
    } else await openPipelineEditor(page);
    const risk = page.locator(".pipelinesTelemetryLegendItem").filter({ hasText: "Risk score" });
    const threshold = page.locator(".pipelinesTelemetryLegendItem").filter({ hasText: "Risk threshold" });
    await expect(risk).toHaveText(/Risk score.*0[.,]82/);
    await expect(threshold).toHaveText(/Risk threshold.*0[.,]5/);
    await expect(risk).toHaveAttribute("title", /0[.,]72.*0[.,]92/);
    if (aggregate) {
      await expect(page.locator(".metricsExplanation")).toContainText(/Highest average per minute|Maior média por minuto/);
    } else await expect(page.locator(".metricsExplanation")).not.toContainText(/Highest average|Maior média/);
    const dots = page.locator("svg.pipelinesTelemetryTimeline circle");
    await expect(dots).toHaveCount(2);
    const ys = await dots.evaluateAll(items => items.map(item => Number(item.getAttribute("cy"))));
    expect(ys.every(Number.isFinite)).toBe(true);
    expect(ys[0]).toBeLessThan(ys[1]);
    score = .37;
    await page.locator(".metricsCard").filter({ has: risk }).getByRole("button", { name: /^(Refresh|Atualizar)$/ }).click();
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

async function openMetrics(page, numeric, includeAlerts = false, metrics) {
  const fixture = await installPipelineEditorFixture(page);
  if (numeric) await page.route("**/api/pipelines/operators", route => route.fulfill({ json: { operators: [{
    id: "external.vision", inputs: [], outputs: [], defaults: {}, config_schema: {},
    telemetry_metrics: metrics ?? [{ id: "external.score", label: "Fixture metric", minimum: 0, maximum: 1 }],
  }] } }));
  if (numeric) await page.route("**/telemetry/all/numeric?*", numeric);
  const now = new Date("2026-10-18T17:00:00Z");
  await page.clock.setFixedTime(now);
  await page.addInitScript(() => localStorage.setItem("toposync.render_mode.v1", "metrics"));
  const markers = [196, 197, 198, 199, 200, 1998, 1999, 2000, 3200].map((offset, i) => ({
    ts: now.getTime() / 1000 - offset, node_id: "store", rel_path: "fixture/" + i + ".jpg",
    pipeline_name: fixture.pipeline.name, camera_name: "Gate", notification_id: "notice" + i,
  }));
  if (includeAlerts) {
    // A fixture response with a closed SSE connection would repeatedly clear selection.
    await page.addInitScript(() => { window.EventSource = class { addEventListener() {} close() {} }; });
    markers.push(...[7200.1, 7200.2, 7200.3].map((offset, i) => ({
      ...markers[5], ts: now.getTime() / 1000 - offset, pipeline_name: "other", rel_path: "fixture/old-" + i + ".jpg",
    })));
    const notifications = ["notice5", "noticeEmpty", "notice0"].map(id => ({
      id, type: "test", title: id, createdAt: new Date(now.getTime() - 30000).toISOString(),
      updatedAt: now.toISOString(), priority: "high", payload: {}, viewed: true,
    }));
    await page.route(/\/api\/notifications(?:\?.*)?$/, route => route.fulfill({ json: { notifications, next_cursor: null } }));
  }
  const requests = [];
  await page.route("**/telemetry/all/captures?*", route => {
    const query = new URL(route.request().url()).searchParams;
    requests.push(query);
    const start = Number(query.get("created_after")), end = Number(query.get("created_before") ?? Infinity);
    const hits = markers.filter(item => item.ts >= start && item.ts < end &&
      (!query.has("notification_id") || item.notification_id === query.get("notification_id")));
    const bins = Array(Number(query.get("bins"))).fill(0);
    if (bins.length) for (const item of hits) bins[Math.floor((item.ts - start) / (end - start) * bins.length)]++;
    return route.fulfill({ json: { bins, total: hits.length, group_count: 0, groups: [],
      partial: false, next_cursor: null, markers: bins.length ? [] : hits.slice(0, Number(query.get("limit") ?? 60)), earliest_ts: hits.at(-1)?.ts ?? null } });
  });
  await page.route("**/files/fixture/*", route => route.fulfill({
    contentType: "image/svg+xml", body: '<svg xmlns="http://www.w3.org/2000/svg" width="80" height="60"/>',
  }));
  await page.route("**/api/pipeline-image-evidence?*", route => route.fulfill({ json: {} }));
  await page.route("**/api/notifications/notice*/stream*", route => route.fulfill({ contentType: "text/event-stream", body: "" }));
  await page.route("**/api/notifications/notice*", route => route.fulfill({ json: {
    id: new URL(route.request().url()).pathname.split("/").at(-1), type: "test", title: "Fixture alert",
    createdAt: now.toISOString(), updatedAt: now.toISOString(), priority: "high", payload: {},
  } }));
  await page.route("**/api/notifications/viewed/selection?*", route => route.fulfill({ json: {} }));
  await page.goto("/");
  await expect(page.locator(".metricsDot")).toHaveText(["1", "3", "5"]);
  return { fixture, requests, markers };
}

test("durations share one visible scale independent of histograms and confidence", async ({ page }) => {
  const metrics = [
    { id: "external.wait", label: "Wait", unit: "ms", minimum: 0, maximum: 1000 },
    { id: "external.prepare", label: "Prepare", unit: "ms", minimum: 0, maximum: 128 },
    { id: "external.run", label: "Run", unit: "ms", minimum: 0, maximum: 512 },
    { id: "external.score", label: "Confidence", unit: "", minimum: 0, maximum: 1 },
  ];
  await openMetrics(page, route => {
    const end = Number(new URL(route.request().url()).searchParams.get("created_before"));
    const series = metrics.map(({ id }, index) => ({
      metric_id: id, bucket_seconds: 60,
      points: [{ bucket_start_s: end - 60, count: 40, min: 0,
        avg: index === 3 ? .5 : 100, max: [2000, 120, 1250, .8][index] }],
    }));
    return route.fulfill({ json: { series } });
  }, false, metrics);
  const plot = page.locator(".metricsPlot");
  const dots = plot.locator("svg circle");
  await expect(dots).toHaveCount(4);
  const [wait, prepare, run, confidence] = await dots.evaluateAll(items => items.map(item => item.cy.baseVal.value));
  expect(wait).toEqual(prepare);
  expect(wait).toEqual(run);
  expect(confidence).toBeLessThan(wait);
  const peaks = await plot.locator("svg g line").evaluateAll(items => items.map(item => item.y2.baseVal.value));
  expect(peaks[0]).toBeLessThan(peaks[2]);
  await expect(plot).toContainText(/2[.,\s]?000 ms/);
  await expect(plot).toContainText("100%");
  await expect(page.locator(".metricsExplanation")).toContainText(/different flows|fluxos diferentes/);
  const toggle = label => page.locator(".pipelinesTelemetryLegendItem").filter({ hasText: label }).click();
  await toggle("Confidence");
  await expect(plot).not.toContainText("100%");
  await toggle("Wait");
  await toggle("Run");
  await expect(plot).toContainText("120 ms");
  await toggle("Confidence");
  await toggle("Prepare");
  await expect(plot).not.toContainText(" ms");
  await expect(plot).toContainText("100%");
  await page.locator(".metricsFilter").click();
  await page.locator('.metricsFilterList input[value="layout_fixture"]').check();
  await page.locator(".metricsFilterPanel button").click();
  await expect(page.locator(".metricsExplanation")).toContainText(/Highest average|Maior média/);
  await expect(page.locator(".metricsExplanation")).not.toContainText(/different flows|fluxos diferentes/);
});

test("refresh reloads the pinned images even when the bounds stay fixed", async ({ page }) => {
  const { markers, requests } = await openMetrics(page);
  const dot = page.locator(".metricsDot").first();
  const gallery = page.locator(".metricsGallery");
  await dot.click();
  await expect(gallery.locator(".captureTile")).toHaveCount(1);
  const first = requests.filter(query => query.get("mode") === "items").at(-1);
  markers.push({ ...markers.at(-1), rel_path: "fixture/new.jpg" });
  await page.locator(".metricsCard").getByRole("button", { name: /^(Refresh|Atualizar)$/ }).click();
  await expect(dot).toHaveText("2");
  await expect(dot).toHaveAttribute("aria-pressed", "true");
  await expect(gallery.locator(".captureTile")).toHaveCount(2);
  await expect(gallery.locator('img[src*="new.jpg"]')).toHaveCount(1);
  const last = requests.filter(query => query.get("mode") === "items").at(-1);
  expect(last).not.toBe(first);
  expect(last.get("created_after")).toEqual(first.get("created_after"));
  expect(last.get("created_before")).toEqual(first.get("created_before"));
});

test("rotating with a pinned group preserves its interval and keeps the gallery reachable", async ({ page }) => {
  await page.setViewportSize({ width: 390, height: 723 });
  const { requests } = await openMetrics(page);
  await page.locator(".metricsDot").nth(1).click();
  const gallery = page.locator(".metricsGallery");
  const tiles = gallery.locator(".captureTile");
  await expect(tiles).toHaveCount(3);
  const interval = await gallery.locator(".metricsTimes").textContent();
  await expect(gallery.locator(".captureScroller")).toBeInViewport({ ratio: 0.9 });
  const before = requests.length;
  for (const [width, height] of [[750, 329], [390, 723]]) {
    await page.setViewportSize({ width, height });
    await expect(gallery.locator(".metricsGalleryBar")).toBeInViewport({ ratio: 0.95 });
    await expect(gallery.locator(".captureScroller")).toBeInViewport({ ratio: 0.9 });
    await expect(gallery.locator(".metricsTimes")).toHaveText(interval);
    await expect(tiles).toHaveCount(3);
    await expect(page.locator('.metricsDot[aria-pressed="true"]')).toHaveText("3");
  }
  expect(requests).toHaveLength(before);
  await tiles.first().press("ArrowRight");
  await expect(tiles.nth(1)).toBeFocused();
  await expect(gallery.locator(".metricsTimes")).toHaveText(interval);
  await expect(tiles).toHaveCount(3);
});

test("an alert with partial coverage and no indexed photos keeps its details action", async ({ page }) => {
  await openMetrics(page, undefined, true);
  await page.route("**/telemetry/all/captures?*", route => {
    const query = new URL(route.request().url()).searchParams;
    if (!query.has("notification_id")) return route.fallback();
    return route.fulfill({ json: { total: 0, partial: true, markers: [], groups: [],
      bins: [], group_count: 0, next_cursor: null, earliest_ts: null } });
  });
  await page.locator(".notificationCard").filter({ hasText: "noticeEmpty" }).click();
  const panel = page.locator(".metricsEmpty");
  await expect(panel).toContainText(/incomplete|incompleto/i);
  await expect(panel).not.toContainText(/No chart captures|não tem capturas/);
  await panel.getByRole("button").click();
  await expect(page.locator(".notificationDetailsModalPanel")).toContainText("Fixture alert");
});

test("capture counts use the visible scale and keep the selected gallery through viewer and notice navigation", async ({ page }) => {
  const { fixture, requests } = await openMetrics(page, undefined, true);
  const dots = page.locator(".metricsDot");
  const tiles = page.locator(".metricsGallery .captureTile");
  await expect(tiles).toHaveCount(5);
  const colors = await dots.locator("span").evaluateAll(items => items.map(item => getComputedStyle(item).backgroundColor));
  expect(colors[0]).toBe("rgb(32, 68, 91)");
  expect(colors[2]).toBe("rgb(95, 255, 205)");
  expect(new Set(colors).size).toBe(3);
  await dots.first().hover();
  await expect(tiles).toHaveCount(1);
  await dots.first().click();
  await page.keyboard.press("ArrowRight");
  await expect(tiles).toHaveCount(3);
  await dots.last().hover();
  await expect(dots.nth(1)).toHaveAttribute("aria-pressed", "true");
  await tiles.first().click();
  const viewer = page.locator(".fullscreenImageViewerBackdrop");
  await expect(viewer).toBeVisible();
  await page.keyboard.press("ArrowRight");
  await expect(viewer.locator(".fullscreenImageViewerCounter")).toContainText("2");
  await page.keyboard.press("Escape");
  await expect(viewer).toHaveCount(0);
  await page.locator(".metricsGallery .captureNotice").first().click();
  await expect(page.locator(".notificationDetailsModalPanel")).toContainText("Fixture alert");
  await page.keyboard.press("Escape");
  await expect(page.locator(".notificationDetailsModalPanel")).toHaveCount(0);
  await expect(page.locator(".metricsCaptureBar").first()).toBeVisible();
  await expect(page.locator(".metricsFilter")).toHaveCount(0);
  await page.locator("button.clearNotificationFocus").click();
  await expect(tiles).toHaveCount(3);
  await expect(dots.nth(1)).toHaveAttribute("aria-pressed", "true");
  expect(requests.filter(query => query.get("mode") === "items").every(query => +query.get("limit") <= 60)).toBe(true);
  expect(fixture.unexpected).toEqual([]);
});

test("an empty interval cannot preview another group, and keyboard zoom restores the active control", async ({ page }) => {
  const { fixture } = await openMetrics(page);
  const plot = page.locator(".metricsPlot");
  const dots = page.locator(".metricsDot");
  const tiles = page.locator(".metricsGallery .captureTile");
  await expect(tiles).toHaveCount(5);
  await plot.press("Home");
  await expect(plot).toHaveAttribute("aria-valuetext", /0 captur/);
  await plot.press("Enter");
  await expect(page.locator(".metricsGalleryEmpty")).toBeVisible();
  await expect(tiles).toHaveCount(0);
  await dots.nth(1).press("Enter");
  await expect(tiles).toHaveCount(3);
  await plot.press("Home");
  await expect(tiles).toHaveCount(3);
  const controls = page.locator(".metricsCard");
  await controls.getByRole("button", { name: /^(Zoom in|Aproximar)$/ }).press("Enter");
  await expect(dots).toHaveText(["3"]);
  await controls.getByRole("button", { name: /^(Restore the full period|Restaurar período completo)$/ }).press("Enter");
  await expect(dots.nth(1)).toBeFocused();
  await expect(dots.nth(1)).toHaveAttribute("aria-pressed", "true");
  await page.keyboard.press("Escape");
  await expect(dots.nth(1)).toHaveAttribute("aria-pressed", "false");
  await expect(tiles).toHaveCount(3);
  await page.keyboard.press("ArrowRight");
  await expect(dots.last()).toBeFocused();
  await expect(tiles).toHaveCount(5);
  await controls.getByRole("button", { name: /^(Zoom in|Aproximar)$/ }).press("Enter");
  await controls.getByRole("button", { name: /^(Restore the full period|Restaurar período completo)$/ }).press("Enter");
  await expect(plot).toBeFocused();
  expect(fixture.unexpected).toEqual([]);
});

test("flow selection scopes the gallery and chart zoom only changes the shared interval after confirmation", async ({ page }) => {
  const { fixture, requests } = await openMetrics(page);
  const period = page.locator(".activityPeriod");
  const original = await period.getAttribute("title");
  await page.locator(".metricsFilter").click();
  await page.locator('.metricsFilterList input[value="layout_fixture"]').check();
  await page.locator(".metricsFilterPanel button").click();
  await expect.poll(() => requests.filter(query => query.has("pipeline_name")).map(query => query.get("mode")))
    .toEqual(expect.arrayContaining(["bins", "items"]));
  expect(requests.at(-1).getAll("pipeline_name")).toEqual(["layout_fixture"]);
  const plot = page.locator(".metricsPlot");
  const rect = await plot.boundingBox();
  const middle = rect.y + rect.height * 0.5;
  await page.mouse.move(rect.x + rect.width * .2, middle);
  await page.mouse.down();
  await page.mouse.move(rect.x + rect.width * .7, middle, { steps: 4 });
  await page.mouse.up();
  await expect(page.locator(".metricsDot")).toHaveText(["3"]);
  await expect(period).toHaveAttribute("title", original);
  const zoomStart = Number(await plot.getAttribute("aria-valuemin"));
  const zoomEnd = Number(await plot.getAttribute("aria-valuemax"));
  expect(zoomEnd - zoomStart).toBeGreaterThan(1780);
  expect(zoomEnd - zoomStart).toBeLessThan(1820);
  await page.locator(".metricsSelection button").click();
  await expect(period).not.toHaveAttribute("title", original);
  await expect(page.locator(".metricsSelection")).toHaveCount(0);
  await expect(page.locator(".metricsDot")).toHaveText(["3"]);
  expect(Number(await plot.getAttribute("aria-valuemin"))).toBeCloseTo(zoomStart, 2);
  expect(Number(await plot.getAttribute("aria-valuemax"))).toBeCloseTo(zoomEnd, 2);
  expect(fixture.unexpected).toEqual([]);
});

test("partial minute edges explain why numeric samples and captures have different boundaries", async ({ page }) => {
  const { fixture } = await openMetrics(page, route => {
    const end = Number(new URL(route.request().url()).searchParams.get("created_before"));
    const minute = Math.floor(end / 60) * 60;
    const point = (time, value) => ({ bucket_start_s: time, count: 1, min: value, max: value, avg: value });
    return route.fulfill({ json: { series: [{ metric_id: "external.score", bucket_seconds: 60,
      points: [point(minute - 3600, .23), point(minute, .71)] }] } });
  });
  const legend = page.locator(".pipelinesTelemetryLegendItem");
  await expect(legend).toContainText(/0[.,]23/);
  await expect(page.locator(".metricsEdge")).toHaveCount(0);
  await page.clock.setFixedTime(new Date("2026-10-18T17:00:20Z"));
  await page.locator(".metricsCard").getByRole("button", { name: /^(Refresh|Atualizar)$/ }).click();
  await expect(legend).toContainText(/0[.,]71/);
  await expect(page.locator(".metricsEdge")).toHaveCount(2);
  await expect(page.locator(".metricsExplanation")).toContainText(/Partial minutes|Minutos parciais/);
  await page.locator(".metricsPlot").press("Home");
  await expect(page.locator(".metricsPlot")).not.toHaveAttribute("aria-valuetext", /0[.,]23/);
  await expect(page.locator("svg.pipelinesTelemetryTimeline circle")).toHaveCount(1);
  expect(fixture.unexpected).toEqual([]);
});

test("the capture rail survives numeric errors and refresh shows the recovered series", async ({ page }) => {
  let retry = false;
  const numeric = route => {
    const query = new URL(route.request().url()).searchParams;
    const metric = {
      metric_id: "external.score", bucket_seconds: 60, points: [
        { bucket_start_s: +query.get("created_before") - 300, count: 1, min: .5, max: .5, avg: .5 },
      ],
    };
    return retry ? route.fulfill({ json: { series: [metric] } }) : route.fulfill({ status: 503, body: "Unavailable" });
  };
  const { fixture } = await openMetrics(page, numeric);
  await expect(page.locator(".metricsCard [role=alert]")).toBeVisible();
  await expect(page.locator(".metricsGallery .captureTile")).toHaveCount(5);
  retry = true;
  await page.locator(".metricsCard").getByRole("button", { name: /^(Refresh|Atualizar)$/ }).click();
  await expect(page.locator(".pipelinesTelemetryLegendItem")).toHaveText(/Fixture metric.*0[.,]5/);
  await expect(page.locator(".metricsCard [role=alert]")).toHaveCount(0);
  expect(fixture.unexpected).toEqual([]);
});

test("repeated zoom on a phone keeps the pinned capture in view", async ({ page }) => {
  await page.setViewportSize({ width: 390, height: 780 });
  const { fixture } = await openMetrics(page);
  const dots = page.locator(".metricsDot");
  await dots.first().click();
  const image = page.locator(".metricsGallery .captureTile img");
  await expect(image).toHaveAttribute("src", /fixture\/8\.jpg\?preview=1$/);
  const magnify = page.locator(".metricsCard").getByRole("button", { name: /^(Zoom in|Aproximar)$/ });
  for (let i = 0; i < 6; i++) await magnify.click();
  await expect(magnify).toBeDisabled();
  await expect(dots).toHaveText(["1"]);
  await expect(dots).toHaveAttribute("aria-pressed", "true");
  await expect(image).toHaveAttribute("src", /fixture\/8\.jpg\?preview=1$/);
  await page.setViewportSize({ width: 780, height: 390 });
  await expect(image).toHaveAttribute("src", /fixture\/8\.jpg\?preview=1$/);
  expect(fixture.unexpected).toEqual([]);
});

test("wheel zoom, hand panning and restore work within the original period", async ({ page }) => {
  await openMetrics(page);
  const plot = page.locator(".metricsPlot");
  const windowRange = () => plot.evaluate(element => [
    Number(element.getAttribute("aria-valuemin")), Number(element.getAttribute("aria-valuemax")),
  ]);
  const original = await windowRange();
  const bounds = await plot.boundingBox();
  await plot.dispatchEvent("wheel", {
    shiftKey: true, deltaY: -80, clientX: bounds.x + bounds.width / 2, cancelable: true,
  });
  await expect(page.locator(".metricsSelection")).toBeVisible();
  const [left, right] = await windowRange();
  expect(left).toBeGreaterThan(original[0]);
  expect(right).toBeLessThan(original[1]);
  const controls = page.locator(".metricsCard");
  await controls.getByRole("button", { name: /^(Drag to pan|Arrastar para deslocar)$/ }).click();
  const rect = await plot.boundingBox();
  const center = rect.y + rect.height / 2;
  await page.mouse.move(rect.x + rect.width * .3, center);
  await page.mouse.down();
  await page.mouse.move(rect.x + rect.width * .8, center, { steps: 6 });
  await page.mouse.up();
  const shifted = await windowRange();
  expect(shifted[0]).toBe(original[0]);
  expect(shifted[1] - shifted[0]).toBeCloseTo(right - left, 2);
  await controls.getByRole("button", { name: /^(Restore the full period|Restaurar período completo)$/ }).click();
  await expect(page.locator(".metricsSelection")).toHaveCount(0);
  expect(await windowRange()).toEqual(original);
});

test("focusing an alert isolates its captures across periods, then restores regular metrics", async ({ page }) => {
  let numericRequests = 0;
  const { fixture, requests } = await openMetrics(page, route => {
    numericRequests++;
    return route.fulfill({ json: { series: [{ metric_id: "external.score", bucket_seconds: 60, points: [
      { bucket_start_s: Date.parse("2026-10-18T16:58:00Z") / 1000, count: 1, min: .5, max: .5, avg: .5 },
    ] }] } });
  }, true);
  const legend = page.locator(".pipelinesTelemetryLegendItem");
  await expect(legend).toBeVisible();
  await page.locator(".metricsFilter").click();
  await page.locator('.metricsFilterList input[value="layout_fixture"]').check();
  await page.locator(".metricsFilterPanel button").click();
  await expect(legend).toBeVisible();
  const dots = page.locator(".metricsDot");
  await dots.nth(1).click();
  const magnify = page.locator(".metricsCard").getByRole("button", { name: /^(Zoom in|Aproximar)$/ });
  await magnify.click();
  await expect(dots).toHaveText(["3"]);
  const zoomStart = await page.locator(".metricsPlot").getAttribute("aria-valuemin");
  await legend.click();
  const initialRequests = numericRequests;
  const select = id => page.locator(".notificationCard").filter({ hasText: id }).click();
  await select("notice5");
  await expect(legend).toHaveCount(0);
  await expect(page.locator(".metricsFilter")).toHaveCount(0);
  await expect(dots).toHaveText(["3", "1"]);
  await expect(page.locator(".metricsCaptureBar")).toHaveCount(2);
  await dots.first().click();
  await expect(page.locator(".metricsGallery .captureTile")).toHaveCount(3);
  const queries = requests.filter(query => query.get("notification_id") === "notice5");
  expect(queries.some(query => query.get("limit") === "1" && !query.has("created_after") && !query.has("created_before"))).toBe(true);
  expect(queries.some(query => query.get("mode") === "bins")).toBe(true);
  expect(queries.at(-1).get("mode")).toBe("items");
  expect(queries.every(query => !query.has("pipeline_name"))).toBe(true);
  await magnify.click();
  await expect(dots).toHaveText(["3"]);
  await expect(page.locator(".metricsSelection button")).toHaveCount(0);
  await select("noticeEmpty");
  await expect(page.locator(".metricsEmpty")).toBeVisible();
  await expect(page.locator(".metricsGallery")).toHaveCount(0);
  await expect(dots).toHaveCount(0);
  await page.locator(".metricsEmpty button").click();
  await expect(page.locator(".notificationDetailsModalPanel")).toContainText("Fixture alert");
  await page.keyboard.press("Escape");
  await expect(page.locator(".notificationDetailsModalPanel")).toHaveCount(0);
  await select("notice0");
  await expect(dots).toHaveText(["1"]);
  await expect(page.locator(".metricsGallery img")).toHaveAttribute("src", /fixture\/0\.jpg\?preview=1$/);
  expect(numericRequests).toBe(initialRequests);
  await page.locator(".mainSelectorButton").first().click();
  await page.locator(".choiceTitle").filter({ hasText: /Captures|Capturas/ }).first().click();
  await expect(page.locator(".activityMetrics")).toHaveCount(0);
  await page.locator(".mainSelectorButton").first().click();
  await page.locator(".choiceTitle").filter({ hasText: /Metrics|Métricas/ }).first().click();
  await expect(page.locator(".metricsCaptureBar")).toHaveCount(1);
  await page.locator("button.clearNotificationFocus").click();
  await expect(legend).toHaveAttribute("aria-pressed", "false");
  await expect(page.locator(".metricsFilter")).toContainText("Fluxo de validação");
  await expect(dots).toHaveText(["3"]);
  await expect(dots).toHaveAttribute("aria-pressed", "true");
  await expect(page.locator(".metricsPlot")).toHaveAttribute("aria-valuemin", zoomStart);
  expect(fixture.unexpected).toEqual([]);
});
