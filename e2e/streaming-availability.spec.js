const { test, expect } = require("@playwright/test");

test("returning to a tab keeps the dashboard mounted while its catalog refreshes", async ({ page }) => {
  await page.addInitScript(() => {
    localStorage.setItem("toposync.locale", "en");
    localStorage.setItem("toposync.render_mode.v1", "streams");
  });
  await page.route("**/api/extensions", route => route.fulfill({ json: [
    { id: "external.streaming", api_prefixes: ["/api/streams"] },
  ] }));
  let hold = false, requested = false, release;
  const pending = new Promise(resolve => { release = resolve; });
  await page.route("**/api/streams/live-views", async route => {
    if (hold) { requested = true; await pending; }
    await route.fulfill({ json: [] });
  });
  await page.goto("/");
  const empty = page.getByText("No live cameras", { exact: true });
  await expect(empty).toBeVisible();
  // Synthetic events isolate refresh behavior; physical hiding is covered by installed-browser validation.
  await page.evaluate(() => {
    Object.defineProperty(document, "visibilityState", { configurable: true, value: "hidden" });
    document.dispatchEvent(new Event("visibilitychange"));
  });
  hold = true;
  await page.evaluate(() => {
    Object.defineProperty(document, "visibilityState", { configurable: true, value: "visible" });
    document.dispatchEvent(new Event("visibilitychange"));
  });
  try {
    await expect.poll(() => requested).toBe(true);
    await expect(empty).toBeVisible();
  } finally { release(); }
  await expect(empty).toBeVisible();
});

test("missing streaming waits for the catalog and never polls or mounts a player", async ({ page }) => {
  await page.addInitScript(() => {
    localStorage.setItem("toposync.locale", "en");
    localStorage.setItem("toposync.render_mode.v1", "streams");
  });
  let release;
  const catalog = new Promise(resolve => { release = resolve; });
  let streamRequests = 0;
  await page.route("**/api/extensions", async route => { await catalog; await route.fulfill({ json: [] }); });
  await page.route("**/api/streams/**", route => { streamRequests++; return route.fulfill({ json: [] }); });
  await page.clock.install();
  await page.goto("/");
  await expect(page.getByRole("status").filter({ hasText: "Loading…" })).toBeVisible();
  expect(streamRequests).toBe(0);
  release();
  await expect(page.locator(".streamsRoot").getByRole("status")).toHaveText("Streaming extension unavailable.");
  await page.clock.runFor(16000);
  expect(streamRequests).toBe(0);
  await expect(page.getByRole("button", { name: "View: Camera Grid", exact: true })).toBeVisible();
  await expect(page.locator("video")).toHaveCount(0);
  await page.goto("/streams/debug");
  await expect(page.locator(".streamsRoot").getByRole("status")).toHaveText("Streaming extension unavailable.");
  expect(streamRequests).toBe(0);
});

for (const catalogStatus of [200, 403]) {
  test(`streaming keeps its own authorization when catalog responds ${catalogStatus}`, async ({ page }) => {
    await page.addInitScript(() => {
      localStorage.setItem("toposync.locale", "en");
      localStorage.setItem("toposync.render_mode.v1", "streams");
    });
    await page.route("**/api/extensions", route => route.fulfill({ status: catalogStatus,
      json: catalogStatus === 200 ? [{ id: "external.streaming", api_prefixes: ["/api/streams"] }] : { detail: "catalog forbidden" } }));
    let streamStatus = 200;
    let requests = 0;
    await page.route("**/api/streams/live-views", route => {
      requests++;
      return route.fulfill({ status: streamStatus, json: streamStatus === 200 ? [] : { detail: "stream access revoked" } });
    });
    await page.clock.install();
    await page.goto("/");
    await expect.poll(() => requests).toBeGreaterThan(0);
    await expect(page.getByText("No live cameras", { exact: true })).toBeVisible();
    streamStatus = 403;
    await page.clock.runFor(16000);
    await expect(page.getByText(/stream access revoked/)).toBeVisible();
  });
}

test("one grid action recovers a stopped engine, including a failed first start", async ({ page }) => {
  await page.addInitScript(() => {
    localStorage.setItem("toposync.locale", "en");
    localStorage.setItem("toposync.render_mode.v1", "streams");
  });
  await page.route("**/api/extensions", route => route.fulfill({ json: [
    { id: "com.toposync.streaming", api_prefixes: ["/api/streams"] },
  ] }));
  await page.route("**/api/streams/live-views", route => route.fulfill({ json: [] }));
  let starts = 0;
  await page.route("**/api/streams/engine/readiness", route => route.fulfill({
    json: { enabled: starts > 0, running: starts >= 2, can_start: true, ffmpeg_available: true },
  }));
  await page.route("**/api/streams/engine/start", route => {
    expect(route.request().method()).toBe("POST");
    starts++;
    return starts === 1
      ? route.fulfill({ status: 500, json: { detail: "Streaming engine permission denied" } })
      : route.fulfill({ json: { running: true } });
  });
  await page.goto("/");
  await page.getByRole("button", { name: "Enable streaming" }).click();
  await expect(page.getByRole("alert")).toContainText("service account");
  await page.getByRole("button", { name: "Retry startup" }).click();
  await expect(page.locator(".streamSetupNotice")).toHaveCount(0);
  expect(starts).toBe(2);
});

test("a configured camera presents fresh frames on both grid visits", async ({ page }) => {
  const url = process.env.TOPOSYNC_TEST_CAMERA_GRID_URL;
  test.skip(!url, "Requires an isolated installation with one synthetic camera.");
  test.setTimeout(120_000);
  await page.addInitScript(() => {
    localStorage.setItem("toposync.locale", "en");
    localStorage.setItem("toposync.render_mode.v1", "streams");
  });
  for (let visit = 1; visit <= 2; visit++) {
    const started = Date.now();
    await page.goto(url);
    const tile = page.locator(".streamsPlayerFrame").first();
    await expect(tile).toBeVisible();
    await expect.poll(() => tile.locator("video").evaluate(video =>
      video.videoWidth > 0 && video.getVideoPlaybackQuality().totalVideoFrames >= 2
    ), { timeout: 35_000 }).toBe(true);
    await expect(tile.locator(".streamsTileOverlayMeta")).not.toHaveText(/^offline$/i);
    test.info().annotations.push({ type: "decoded", description: `Visit ${visit}, ${Date.now() - started} ms` });
    await page.goto("about:blank");
    if (visit === 1) await page.waitForTimeout(15_000);
  }
});

for (const mode of ["streams", "camera-live"]) {
  test(`a selected alert limits ${mode} to its own live sources and preserves the preferred camera`, async ({ page }) => {
    const { compositionFixture } = require("./fixtures/composition");
    await compositionFixture(page, { renderMode: mode });
    const errors = [], playbacks = [], captures = [], commands = [];
    page.on("pageerror", error => errors.push(error.message));
    await page.addInitScript(() => {
      localStorage.setItem("toposync.streams.last_live_view_id.v1", "lobby");
      localStorage.setItem("toposync.streams.live_variant_override.v1", JSON.stringify({ entrance: "sub" }));
    });
    const views = ["lobby", "entrance", "garage", "hall", "porch"].map(id => ({
      id, name: id, camera_id: "cam-" + id, enabled: true, owner_kind: "camera_source",
      defaults: { thumbnail_variant_id: "sub", large_variant_id: "main", ptz_variant_id: "main" },
      variants: ["main", "sub"].map(role => ({ id: role, camera_source_id: role + "-source", role, transmission_id: id + role })),
    }));
    const notices = [
      { id: "linked", title: "Two camera alert", payload: { data: {
        camera_id: "cam-entrance", source: { device_id: "cam-entrance", source_id: "main-source", kind: "camera" },
        entity_activity: { origins: [["cam-entrance", "main-source"], ["cam-garage", "sub-source"]] },
      } } },
      { id: "unknown", title: "Unidentified alert", payload: { data: { camera_name: "lobby" },
        access_scope: { camera_ids: ["cam-lobby"] } } },
      { id: "missing", title: "Missing source", payload: { data: { camera_id: "cam-garage", camera_source_id: "missing" } } },
      { id: "mismatch", title: "Incorrect response", payload: { data: { camera_id: "cam-lobby", camera_source_id: "main-source" } } },
      { id: "simple", title: "Camera only", payload: { data: { camera_id: "cam-garage", source_stream_id: "camera:opaque" } } },
    ].map((item, index) => ({ ...item, type: "pipelines.tracking", priority: "high", viewed: true,
      createdAt: new Date(Date.now() - (index + 1) * 180000).toISOString() }));
    await page.route("**/api/extensions", route => route.fulfill({ json: [
      { id: "external.streaming", api_prefixes: ["/api/streams"] },
    ] }));
    await page.route("**/api/streams/live-views", route => route.fulfill({ json: views }));
    await page.route("**/api/streams/live-views/*/playback?*", route => {
      const url = new URL(route.request().url());
      const view = views.find(view => view.id === url.pathname.split("/").at(-2));
      const role = url.searchParams.get("variant_id") || view.defaults[url.searchParams.get("context") + "_variant_id"];
      const variant = view.variants.find(item => item.id === role);
      playbacks.push([view.id, role]);
      const wrongResponse = view.id === "lobby" && url.searchParams.get("variant_id") === "main";
      return route.fulfill({ json: { live_view: view, variant, camera_id: wrongResponse ? "cam-other" : view.camera_id, camera_name: view.name,
        camera_source_id: variant.camera_source_id, transmission: { id: variant.transmission_id, camera_controls: { enabled: true } }, urls: { outputs: [] } } });
    });
    await page.route("**/api/streams/transmissions/*/camera/*", route => {
      if (route.request().method() !== "GET") commands.push(new URL(route.request().url()).pathname);
      return route.fulfill({ json: { presets: [], status: {} } });
    });
    await page.route(/\/api\/notifications(?:\?.*)?$/, route => route.fulfill({ json: { notifications: notices, next_cursor: null } }));
    await page.route("**/api/notifications/*", route => {
      const notice = notices.find(item => route.request().url().endsWith("/" + item.id));
      return notice ? route.fulfill({ json: notice }) : route.fallback();
    });
    await page.route("**/api/notifications/*/stream?*", route => route.fulfill({ status: 204 }));
    await page.route("**/api/pipelines/telemetry/all/captures?*", route => {
      captures.push(new URL(route.request().url()).searchParams);
      return route.fulfill({ json: { total: 0, group_count: 0, partial: false, groups: [], markers: [], bins: [], next_cursor: null } });
    });

    const single = mode === "camera-live";
    await page.goto(single ? "/cameras/live/lobby" : "/");
    const players = page.locator(".streamsPlayerFrame");
    const select = title => page.locator(".notificationCard").filter({ hasText: title }).click();
    await expect(players).toHaveCount(single ? 1 : 4);
    await expect.poll(() => playbacks.length).toBeGreaterThanOrEqual(single ? 1 : 4);
    if (!single) await page.locator(".streamsHudNavButton").last().click();
    const originalCamera = single ? "lobby" : "porch";
    const originalTransmission = single ? "lobbymain" : "porchsub";
    const control = page.locator(".streamsTileOverlayButton:has(.fa-arrows-up-down-left-right)").first();
    await control.click();
    await expect(page.locator(".streamsPtzTitle")).toHaveText(originalCamera);
    const panel = page.locator(".streamsPtzOverlay");
    await expect(panel).toBeFocused();
    await page.locator(".activityPeriod").focus();
    await page.keyboard.press("ArrowDown");
    await panel.focus();
    expect(commands).toEqual([]);
    await page.keyboard.down("ArrowUp");
    await expect.poll(() => commands[0]).toBe("/api/streams/transmissions/" + originalTransmission + "/camera/move");
    playbacks.length = 0;
    await select("Two camera alert");
    await expect(page.locator(".streamsPtzTitle")).toHaveCount(0);
    await expect.poll(() => commands.at(-1)).toBe("/api/streams/transmissions/" + originalTransmission + "/camera/stop");
    const stoppedCount = commands.length;
    await page.keyboard.up("ArrowUp");
    await page.keyboard.press("ArrowRight");
    await expect(players).toHaveCount(single ? 1 : 2);
    await expect(page.locator(".streamsFocusedLabel")).toHaveText(single ? [/Live.*entrance/] : [/Live.*entrance/, /Live.*garage/]);
    const rail = await page.locator(".overlayLeft.isOpen").boundingBox();
    const firstTile = await page.locator(".streamsTile").first().boundingBox();
    expect(firstTile.x).toBeGreaterThanOrEqual(rail.x + rail.width);
    await expect.poll(() => playbacks).toContainEqual(["entrance", "main"]);
    if (!single) await expect.poll(() => playbacks).toContainEqual(["garage", "sub"]);
    expect(playbacks.some(([id]) => id === "lobby")).toBe(false);
    await expect.poll(() => captures.some(query => query.get("notification_id") === "linked" && !query.has("camera_id"))).toBe(true);
    await expect(page.locator(".liveCapturesButton")).toBeVisible();
    await expect(page.locator(".liveCapturesButton")).toHaveText("0");
    await select("Unidentified alert");
    await expect(players).toHaveCount(0);
    await expect(page.getByText("No camera is identified for this alert.")).toBeVisible();
    await expect(page.locator(".liveCapturesButton")).toBeVisible();
    await expect(page.locator(".liveCapturesButton")).toHaveText("0");
    await select("Missing source");
    await expect(page.getByText("Live video is unavailable for this alert’s sources.")).toBeVisible();
    await expect(players).toHaveCount(0);
    await select("Incorrect response");
    await expect.poll(() => playbacks).toContainEqual(["lobby", "main"]);
    await expect(page.locator(".streamsTile[role=status]")).toHaveText("Live video is unavailable for this alert’s sources.");
    await expect(players).toHaveCount(0);
    await select("Camera only");
    await expect(players).toHaveCount(1);
    await expect(page.locator(".streamsFocusedLabel")).toContainText("garage");
    await page.getByRole("button", { name: "Clear selection", exact: true }).click();
    await expect(players).toHaveCount(1);
    await expect(page.locator(".streamsTileOverlayTitle")).toHaveText(originalCamera);
    await expect(page.locator(".streamsPtzTitle")).toHaveCount(0);
    await page.keyboard.press("ArrowLeft");
    expect(commands).toHaveLength(stoppedCount);
    expect(await page.evaluate(() => localStorage.getItem("toposync.streams.last_live_view_id.v1"))).toBe("lobby");
    expect(await page.evaluate(() => JSON.parse(localStorage.getItem("toposync.streams.live_variant_override.v1")))).toEqual({ entrance: "sub" });

    await test.step("a mobile viewer can reach the bell and distinguish live video from historical alerts", async () => {
      await page.setViewportSize({ width: 390, height: 780 });
      await page.addInitScript(() => localStorage.setItem("toposync.notifications_open.v1", "0"));
      await page.route("**/api/streams/engine/readiness", route => route.fulfill({
        json: { enabled: true, running: true, ffmpeg_available: true },
      }));
      await page.route("**/api/auth/status", route => route.fulfill({ json: {
        mode: "local", authenticated: true, user: { id: "viewer", username: "viewer", role: "viewer", grants: [] },
        editor_access: { composition: false, pipelines_read: false, settings_panels: [] },
      } }));
      await page.reload();
      await control.click();
      await expect(panel).toBeVisible();
      await page.locator(".notificationsToggleButton").click();
      await expect(panel).toHaveCount(0);
      await select("Camera only");
      await page.locator(".notificationDetailsModalPanel .modalHeader .iconButton").first().click();
      await expect(page.locator(".streamsFocusedLabel")).toContainText("garage");
      await page.locator(".clearNotificationFocus").click();
      await page.locator(".activityPeriod").click();
      await page.locator(".activityPeriodModal select").selectOption("yesterday");
      await expect(page.locator(".liveVideoLabel")).toHaveText("Live video");
      await expect(page.locator(".liveCapturesButton")).toHaveCount(0);
      expect(commands).toHaveLength(stoppedCount);
    });
    expect(errors).toEqual([]);
  });
}
