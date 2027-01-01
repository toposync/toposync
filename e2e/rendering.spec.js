const { test, expect } = require("@playwright/test");

const LIVE_VIEWS = [
  {
    id: "camera-a",
    owner_kind: "camera_source",
    camera_id: "front",
    name: "Front Door",
    enabled: true,
    host_server_id: "local",
    defaults: {
      thumbnail_variant_id: "sub",
      pip_variant_id: "sub",
      large_variant_id: "main",
      fullscreen_variant_id: "main",
    },
    variants: [
      {
        id: "main",
        label: "Main",
        role: "main",
        camera_source_id: "main",
        transmission_id: "tx-camera-a",
        enabled: true,
      },
    ],
  },
  {
    id: "camera-b",
    owner_kind: "camera_source",
    camera_id: "back",
    name: "Back Yard",
    enabled: true,
    host_server_id: "local",
    defaults: {
      thumbnail_variant_id: "sub",
      pip_variant_id: "sub",
      large_variant_id: "main",
      fullscreen_variant_id: "main",
    },
    variants: [
      {
        id: "main",
        label: "Main",
        role: "main",
        camera_source_id: "main",
        transmission_id: "tx-camera-b",
        enabled: true,
      },
    ],
  },
];

async function selectRenderMode(page, title) {
  await page.getByRole("button", { name: /^View:/ }).click();
  const dialog = page.getByRole("dialog", { name: "Visualization" });
  await expect(dialog).toBeVisible();
  await dialog.getByText(title, { exact: true }).click();
  await expect(dialog).toBeHidden();
}

async function mockLiveViews(page) {
  await page.route(/\/api\/streams\/live-views$/, async (route) => {
    await route.fulfill({
      contentType: "application/json",
      body: JSON.stringify(LIVE_VIEWS),
    });
  });
  await page.route(/\/api\/streams\/live-views\/[^/]+\/playback(?:\?.*)?$/, async (route) => {
    const url = new URL(route.request().url());
    const liveViewId = decodeURIComponent(url.pathname.split("/").at(-2) || "");
    const liveView = LIVE_VIEWS.find((item) => item.id === liveViewId) || LIVE_VIEWS[0];
    const transmissionId = liveView.variants[0].transmission_id;
    await route.fulfill({
      contentType: "application/json",
      body: JSON.stringify({
        live_view: liveView,
        context: url.searchParams.get("context") || "large",
        variant: liveView.variants[0],
        camera_id: liveView.camera_id,
        camera_name: liveView.name,
        camera_source_id: "main",
        camera_source_name: "Main",
        transmission: {
          id: transmissionId,
          name: liveView.name,
          enabled: true,
          outputs: [],
          camera_controls: { enabled: false },
        },
        urls: {
          transmission_id: transmissionId,
          engine_running: false,
          outputs: [],
          warnings: [],
          hls_warnings: [],
          webrtc_warnings: [],
          blocking_errors: [],
        },
        blocking_errors: [],
        warnings: [],
      }),
    });
  });
  await page.route(/\/api\/streams\/runtime\/health$/, async (route) => {
    await route.fulfill({
      contentType: "application/json",
      body: JSON.stringify({ transmissions: [] }),
    });
  });
}

test.beforeEach(async ({ page }) => {
  const composition = { id: "rendering-fixture", name: "Rendering fixture", elements: [] };
  await page.route(/\/api\/composition$/, route => route.fulfill({ json: composition }));
  await page.route(/\/api\/compositions$/, route => route.fulfill({ json: {
    active_composition_id: composition.id,
    compositions: [{ id: composition.id, name: composition.name }],
  } }));
  await mockLiveViews(page);
  await page.addInitScript(() => {
    localStorage.setItem("toposync.locale", "en");
    localStorage.setItem("toposync.theme", "default");
  });
});

test("render mode selector switches between spatial views, camera grid, and live camera", async ({ page }) => {
  await page.goto("/", { waitUntil: "domcontentloaded" });

  await expect(page.getByRole("button", { name: /^View: 3D$/ })).toBeVisible();

  await selectRenderMode(page, "2D (Image)");
  await expect(page.locator(".main2dRoot")).toBeVisible();
  await expect(page.getByRole("button", { name: /^View: 2D \(Image\)$/ })).toBeVisible();

  await selectRenderMode(page, "2D (Plan)");
  await expect(page.locator(".mainVector2dRoot")).toBeVisible();
  await expect(page.getByRole("button", { name: /^View: 2D \(Plan\)$/ })).toBeVisible();

  await selectRenderMode(page, "Camera Grid");
  await expect(page.locator(".streamsRoot")).toBeVisible();
  await expect(page.getByRole("button", { name: /^View: Camera Grid$/ })).toBeVisible();
  await expect(page.getByRole("button", { name: "1x1" })).toHaveCount(0);
  await expect(page.getByRole("button", { name: "2x2" })).toBeVisible();
  await expect(page.getByRole("button", { name: "3x3" })).toBeVisible();

  await selectRenderMode(page, "Live Camera");
  await expect(page).toHaveURL(/\/cameras\/live\/camera-a$/);
  await expect(page.getByRole("button", { name: /^View: Live Camera$/ })).toBeVisible();
  await expect(page.getByRole("button", { name: /^Camera: Front Door$/ })).toBeVisible();

  await selectRenderMode(page, "3D");
  await expect(page).toHaveURL(/\/$/);
  await expect(page.getByRole("button", { name: /^View: 3D$/ })).toBeVisible();
});

test("live camera render mode reopens the remembered selected camera", async ({ page }) => {
  await page.addInitScript(() => {
    localStorage.setItem("toposync.streams.last_live_view_id.v1", "camera-b");
  });
  await page.goto("/", { waitUntil: "domcontentloaded" });

  await selectRenderMode(page, "Live Camera");
  await expect(page).toHaveURL(/\/cameras\/live\/camera-b$/);
  await expect(page.getByRole("button", { name: /^Camera: Back Yard$/ })).toBeVisible();

  await selectRenderMode(page, "3D");
  await expect(page).toHaveURL(/\/$/);
  await selectRenderMode(page, "Live Camera");
  await expect(page).toHaveURL(/\/cameras\/live\/camera-b$/);
  await expect(page.getByRole("button", { name: /^Camera: Back Yard$/ })).toBeVisible();
});

test("direct live camera links do not overwrite the remembered camera", async ({ page }) => {
  await page.addInitScript(() => {
    localStorage.setItem("toposync.streams.last_live_view_id.v1", "camera-b");
  });
  await page.goto("/cameras/live/camera-a", { waitUntil: "domcontentloaded" });

  await expect(page.getByRole("button", { name: /^View: Live Camera$/ })).toBeVisible();
  await expect(page.getByRole("button", { name: /^Camera: Front Door$/ })).toBeVisible();
  await expect(page).toHaveURL(/\/cameras\/live\/camera-a$/);
  const rememberedLiveViewId = await page.evaluate(() => localStorage.getItem("toposync.streams.last_live_view_id.v1"));
  expect(rememberedLiveViewId).toBe("camera-b");
});

test("the same fixed interval reaches each activity view, the bell and the selected live camera", async ({ page }) => {
  await page.setViewportSize({ width: 390, height: 768 });
  const requests = [];
  const reads = [];
  await page.route("**/api/pipelines/telemetry/all/captures?*", route => {
    const params = new URL(route.request().url()).searchParams;
    requests.push(Object.fromEntries(params));
    return route.fulfill({ json: {
      markers: [], groups: [], bins: Array(Number(params.get("bins"))).fill(0),
      group_count: 0, earliest_ts: null, total: 0, next_cursor: null, partial: false,
    } });
  });
  page.on("request", request => {
    const url = new URL(request.url());
    if (url.pathname.endsWith("/api/notifications/count")) reads.push(Object.fromEntries(url.searchParams));
  });
  await page.goto("/");
  await selectRenderMode(page, "Captures");
  const period = page.locator(".activityPeriod");
  await period.click();
  const dialog = page.getByRole("dialog", { name: "Period" });
  await dialog.getByRole("combobox").selectOption("custom");
  const dates = dialog.locator("input[type=date]");
  const clocks = dialog.locator("input[type=time]");
  for (const date of await dates.all()) await date.fill("2026-12-16");
  await clocks.first().fill("12:00");
  await clocks.last().fill("11:00");
  await dialog.locator(".primaryButton").click();
  await expect(dialog.getByRole("alert")).toBeVisible();
  await clocks.last().fill("13:00");
  const start = await page.evaluate(() => new Date(2026, 11, 16, 12).getTime() / 1000);
  await dialog.locator(".primaryButton").click();
  await expect(period).toBeFocused();
  const interval = { created_after: String(start), created_before: String(start + 3600) };
  await expect.poll(() => reads.at(-1)).toMatchObject(interval);
  const check = async extra => expect.poll(() => requests).toContainEqual(expect.objectContaining({ ...interval, ...extra }));
  await check({ mode: "items" });
  await selectRenderMode(page, "Timeline");
  await check({ mode: "groups" });
  await selectRenderMode(page, "Metrics");
  await check({ mode: "bins" });
  await selectRenderMode(page, "2D (Plan)");
  await check({ mode: "spatial" });
  await selectRenderMode(page, "Camera Grid");
  await expect(page.getByText("Live video", { exact: true })).toBeVisible();
  await check({ mode: "cameras" });
  requests.length = 0;
  await selectRenderMode(page, "Live Camera");
  await check({ mode: "cameras", camera_id: "front" });
  await page.getByRole("button", { name: "Capture history" }).click();
  await check({ mode: "groups", camera_id: "front" });
  expect(requests.every(item => item.camera_id === "front")).toBe(true);
  await page.keyboard.press("Escape");
  await expect(page).toHaveURL(/\/cameras\/live\/camera-a$/);
  await selectRenderMode(page, "Timeline");
  await page.reload();
  await expect(page.getByRole("button", { name: "View: Timeline" })).toBeVisible();
  await expect(period).toHaveAccessibleName("Period · 1 h");
  await expect(period).toHaveAttribute("title", "Last hour");
});

test("a device clock running behind does not silently drop new captures", async ({ page }) => {
  const now = Date.parse("2026-12-16T12:15:00Z");
  await page.clock.setFixedTime(new Date(now - 600_000));
  await page.route("**/api/auth/status", route => route.fulfill({ json: {
    mode: "bypass", authenticated: true, requires_setup: false, server_time: now / 1000,
  } }));
  await page.addInitScript(() => localStorage.setItem("toposync.render_mode.v1", "captures"));
  const query = page.waitForRequest("**/api/pipelines/telemetry/all/captures?*");
  await page.goto("/");
  const params = new URL((await query).url()).searchParams;
  expect(Number(params.get("created_after"))).toBe(now / 1000 - 3600);
  expect(Number(params.get("created_before"))).toBe(now / 1000);
});

test("multiple flows follow captures through the timeline, metrics and spatial layer until cleared", async ({ page }) => {
  await page.setViewportSize({ width: 360, height: 740 });
  const options = [
    { name: "front", display_name: "Front entrance" },
    { name: "rear", display_name: "Rear entrance" },
    { name: "other", display_name: "Garage" },
  ];
  await page.route("**/api/pipelines", route => route.fulfill({ json: { pipelines: options } }));
  const requests = [];
  await page.route("**/api/pipelines/telemetry/all/captures?*", route => {
    const params = new URL(route.request().url()).searchParams;
    requests.push([params.get("mode"), params.getAll("pipeline_name")]);
    return route.fulfill({ json: {
      markers: [], groups: [], bins: Array(Number(params.get("bins"))).fill(0),
      group_count: 0, earliest_ts: null, total: 0, next_cursor: null, partial: false,
    } });
  });
  await page.goto("/");
  await selectRenderMode(page, "Captures");
  const pair = ["front", "rear"];
  await page.getByRole("button", { name: "Filters", exact: true }).click();
  await page.getByRole("button", { name: "Flows", exact: true }).click();
  const search = page.getByRole("searchbox");
  await search.fill("Front");
  await page.getByRole("checkbox", { name: /Front entrance/ }).check();
  await search.fill("rear");
  await page.getByRole("checkbox", { name: /Rear entrance/ }).check();
  expect(requests.some(([, names]) => names.length)).toBe(false);
  await page.getByRole("button", { name: "Apply filters" }).click();
  await expect.poll(() => requests.at(-1)).toEqual(["items", pair]);
  await expect(page.locator(".captureTotals")).toContainText("2 flows");
  await selectRenderMode(page, "Timeline");
  await expect.poll(() => requests.at(-1)).toEqual(["groups", pair]);
  await page.getByRole("button", { name: "Filters", exact: true }).click();
  await expect.poll(() => requests.at(-1)).toEqual(["cameras", pair]);
  await page.getByRole("button", { name: "Flows (2)" }).click();
  await page.getByRole("checkbox", { name: /Garage/ }).check();
  await page.keyboard.press("Escape");
  await selectRenderMode(page, "Metrics");
  await expect(page.locator(".metricsFilter")).toContainText("2 flows");
  await expect.poll(() => requests.at(-1)).toEqual(["bins", pair]);
  await selectRenderMode(page, "2D (Plan)");
  await expect.poll(() => requests.at(-1)).toEqual(["spatial", pair]);
  await page.locator(".spatialActivityButton").click();
  await page.locator(".spatialOptions .metricsFilter").click();
  await page.getByRole("checkbox", { name: /All flows/ }).check();
  await page.locator(".metricsFilterPanel button").click();
  await expect.poll(() => requests.at(-1)).toEqual(["spatial", []]);
  await page.keyboard.press("Escape");
  await selectRenderMode(page, "Captures");
  await expect.poll(() => requests.at(-1)).toEqual(["items", []]);
});
