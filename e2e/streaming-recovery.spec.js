const { test, expect } = require("@playwright/test");
const { compositionFixture, deferred } = require("./fixtures/composition");

async function openStreams(page, { mode = "streams", failure = 0, mobile = false } = {}) {
  await compositionFixture(page, { renderMode: mode });
  await page.addInitScript(open => {
    localStorage.setItem("toposync.notifications_open.v1", open ? "1" : "0");
    localStorage.setItem("toposync.streams.grid_mode.v1", "3x3");
    localStorage.setItem("toposync.streams.last_live_view_id.v1", "view-1");
  }, !mobile);
  const views = Array.from({ length: 18 }, (_, index) => ({
    id: `view-${index + 1}`, camera_id: `camera-${index + 1}`, name: `Camera ${index + 1}`,
    enabled: true, owner_kind: "camera_source",
    defaults: { thumbnail_variant_id: "sub", large_variant_id: "main" },
    variants: ["main", "sub"].map(role => ({ id: role, role, camera_source_id: role, transmission_id: role + index })),
  }));
  const notifications = [
    { id: "camera", title: "Entrance alert", data: { camera_id: "camera-2", camera_source_id: "main" } },
    { id: "empty", title: "Unknown origin", data: {} },
  ].map(({ data, ...item }, index) => ({
    ...item, payload: { data }, type: "pipelines.tracking", priority: "high", viewed: true,
    createdAt: new Date(Date.now() - (index + 1) * 180000).toISOString(),
  }));
  const state = { requests: 0, failure, pending: null, commands: [] };
  await page.route("**/api/extensions", route => route.fulfill({ json: [
    { id: "external.streaming", api_prefixes: ["/api/streams"] },
  ] }));
  await page.route("**/api/streams/engine/readiness", route => route.fulfill({
    json: { enabled: true, running: true, ffmpeg_available: true },
  }));
  await page.route("**/api/streams/live-views", route => route.fulfill({ json: views }));
  await page.route("**/api/streams/live-views/*/playback?*", async route => {
    const url = new URL(route.request().url());
    const view = views.find(item => item.id === url.pathname.split("/").at(-2));
    const role = url.searchParams.get("variant_id") || view.defaults[url.searchParams.get("context") + "_variant_id"];
    const variant = view.variants.find(item => item.id === role);
    if (view.id === "view-2" && role === "main") {
      state.requests++;
      const status = state.failure;
      if (state.pending) await state.pending.promise;
      if (status) return route.fulfill({ status, json: { detail: "Camera source not available" } });
    }
    return route.fulfill({ json: {
      live_view: view, variant, camera_id: view.camera_id, camera_source_id: role,
      transmission: { id: variant.transmission_id }, urls: { outputs: [] },
    } });
  });
  await page.route("**/api/streams/transmissions/*/camera/*", route => {
    state.commands.push(route.request().method());
    return route.abort();
  });
  await page.route(/\/api\/notifications(?:\?.*)?$/, route => route.fulfill({ json: { notifications, next_cursor: null } }));
  await page.route("**/api/notifications/*", route => {
    const found = notifications.find(item => route.request().url().endsWith("/" + item.id));
    return found ? route.fulfill({ json: found }) : route.fallback();
  });
  await page.route("**/api/notifications/*/stream?*", route => route.fulfill({ status: 204 }));
  await page.route("**/api/pipelines/telemetry/all/captures?*", route => route.fulfill({
    json: { total: 0, group_count: 0, partial: false, groups: [], markers: [], bins: [], next_cursor: null },
  }));
  await page.goto(mode === "camera-live" ? "/cameras/live/view-1" : "/");
  await expect(page.locator(".streamsPlayerFrame")).toHaveCount(mode === "camera-live" ? 1 : 9);
  return state;
}

async function visibility(page, hidden) {
  await page.evaluate(hidden => {
    Object.defineProperty(document, "hidden", { configurable: true, value: hidden });
    Object.defineProperty(document, "visibilityState", { configurable: true, value: hidden ? "hidden" : "visible" });
    document.dispatchEvent(new Event("visibilitychange"));
  }, hidden);
}

for (const [mode, failure] of [["streams", 404], ["camera-live", 409]]) {
  test(`${mode} limits failed playback requests, pauses when hidden and supports explicit recovery`, async ({ page }) => {
    await page.clock.install();
    const state = await openStreams(page, { mode, failure });
    await page.locator(".notificationCard").filter({ hasText: "Entrance alert" }).click();
    const retry = page.getByRole("button", { name: "Retry · Camera 2" });
    await expect(retry).toBeEnabled();
    await page.clock.fastForward(1000);
    expect(state.requests).toBe(1);
    await visibility(page, true);
    await page.clock.fastForward(30000);
    expect(state.requests).toBe(1);
    await visibility(page, false);
    await expect.poll(() => state.requests).toBe(2);
    await expect(retry).toBeEnabled();
    for (const [index, delay] of [2100, 5100, 15100].entries()) {
      await page.clock.fastForward(delay);
      await expect.poll(() => state.requests).toBe(3 + index);
      await expect(retry).toBeEnabled();
    }
    // Catalog refreshes must not restart an exhausted retry budget.
    await page.clock.fastForward(60000);
    expect(state.requests).toBe(5);
    state.failure = 0;
    state.pending = deferred();
    try {
      await retry.press("Enter");
      await expect(retry).toBeDisabled();
      await expect.poll(() => state.requests).toBe(6);
      await page.clock.fastForward(30000);
      expect(state.requests).toBe(6);
    } finally {
      state.pending.resolve();
    }
    await expect(retry).toHaveCount(0);
    await expect(page.locator(".streamsFocusedLabel")).toContainText("Camera 2");
    await page.clock.fastForward(30000);
    expect(state.requests).toBe(6);
    expect(state.commands).toEqual([]);
  });
}

test("hiding an in-flight request cancels it and returning loads fresh playback", async ({ page }) => {
  await page.clock.install();
  const state = await openStreams(page, { failure: 404 });
  state.pending = deferred();
  const aborted = page.waitForEvent("requestfailed", request =>
    request.url().includes("/view-2/playback") && request.url().includes("variant_id=main"));
  try {
    await page.locator(".notificationCard").filter({ hasText: "Entrance alert" }).click();
    await expect.poll(() => state.requests).toBe(1);
    await visibility(page, true);
  } finally {
    state.pending.resolve();
  }
  await aborted;
  await page.clock.fastForward(30000);
  expect(state.requests).toBe(1);
  state.failure = 0;
  await visibility(page, false);
  await expect.poll(() => state.requests).toBe(2);
  await expect(page.locator(".streamsTileOverlayHint")).toContainText("No WebRTC/HLS output");
  await expect(page.locator(".streamsPlaybackRetry")).toHaveCount(0);
  expect(state.commands).toEqual([]);
});

test("leaving a failed alert cancels its playback retries", async ({ page }) => {
  await page.clock.install();
  const state = await openStreams(page, { failure: 404 });
  const alert = page.locator(".notificationCard").filter({ hasText: "Entrance alert" });
  await alert.click();
  await expect(page.locator(".streamsPlaybackRetry")).toBeVisible();
  await page.locator(".clearNotificationFocus").click();
  await expect(page.locator(".streamsPlayerFrame")).toHaveCount(9);
  await page.clock.fastForward(30000);
  expect(state.requests).toBe(1);
  state.failure = 0;
  await alert.click();
  await expect.poll(() => state.requests).toBe(2);
  await expect(page.locator(".streamsPlaybackRetry")).toHaveCount(0);
  expect(state.commands).toEqual([]);
});

test("mobile grid scroll belongs to each page and survives selection with or without a camera", async ({ page }) => {
  await page.setViewportSize({ width: 390, height: 723 });
  const state = await openStreams(page, { mobile: true });
  const grid = page.locator(".streamsGrid");
  const scroll = () => grid.evaluate(element => element.scrollTop);
  const move = async top => {
    await grid.evaluate((element, top) => { element.scrollTop = top; }, top);
    await expect.poll(scroll).toBe(top);
  };
  const pager = page.locator(".streamsHudNavButton");
  await move(620);
  await pager.last().click();
  await expect(grid.locator(".streamsTileOverlayTitle").first()).toHaveText("Camera 10");
  await expect.poll(scroll).toBe(0);
  await move(315);
  for (const title of ["Entrance alert", "Unknown origin"]) {
    await page.locator(".notificationsToggleButton").click();
    await page.locator(".notificationCard").filter({ hasText: title }).click();
    await page.locator(".notificationDetailsModalPanel .modalHeader .iconButton").first().click();
    await expect(page.locator(".streamsPlayerFrame")).toHaveCount(title === "Entrance alert" ? 1 : 0);
    await page.locator(".clearNotificationFocus").click();
    await expect(grid.locator(".streamsTileOverlayTitle").first()).toHaveText("Camera 10");
    await expect.poll(scroll).toBe(315);
  }
  await pager.first().click();
  await expect.poll(scroll).toBe(620);
  await pager.last().click();
  await expect.poll(scroll).toBe(315);
  expect(state.commands).toEqual([]);
});
