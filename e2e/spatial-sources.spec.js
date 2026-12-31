const { test, expect } = require("@playwright/test");
const { openComponent } = require("./fixtures/openComponent");
const { deferred } = require("./fixtures/composition");

const variants = ["a", "b"].map(id => ({ id, camera_source_id: id, transmission_id: "video-" + id, role: id === "a" ? "sub" : "main" }));

function playback(url) {
  const variant = variants.find(item => item.id === url.searchParams.get("variant_id"));
  return { variant, live_view: { id: "live" }, camera_id: "cam", camera_source_id: variant.camera_source_id,
    transmission: { id: variant.transmission_id }, urls: { outputs: [{ protocol: "mse", output_id: "media", url: "/synthetic" }] } };
}

for (const dimension of ["2", "3"]) {
  test("spatial " + dimension + "D releases old sources and ignores a late pose", async ({ page }) => {
    const errors = [], unexpected = [];
    page.on("pageerror", error => errors.push(error.message));
    await page.addInitScript(value => localStorage.setItem("dimension", value), dimension);
    let single = false, pan = 0, block = false;
    const pending = deferred(), release = deferred();
    await page.route("**/api/**", async route => {
      const url = new URL(route.request().url()), path = url.pathname;
      const json = value => route.fulfill({ json: value });
      if (path === "/api/streams/live-views") return json([{ id: "live", camera_id: "cam", variants: single ? variants.slice(1) : variants }]);
      if (path === "/api/cameras/index") return json({ cameras: [{ id: "cam", control: { has_ptz: true } }] });
      const source = { camera_id: "cam", camera_source_id: url.searchParams.get("source_id") };
      if (path.endsWith("/ptz/presets")) return json({ ...source, presets: [] });
      if (path.endsWith("/ptz/status")) {
        if (block && url.searchParams.get("source_id") === "a") {
          pending.resolve();
          await release.promise;
          return json({ ...source, status: { pan: 0, tilt: 0 } });
        }
        return json({ ...source, status: { pan, tilt: 0, move_status: "moving" } });
      }
      if (path.endsWith("/playback")) return json(playback(url));
      if (path.includes("/demand/")) return route.fulfill({ status: 204 });
      unexpected.push(path);
      return route.abort();
    });
    const trace = () => page.evaluate(() => window.events);
    await openComponent(page, "spatialSources");
    try {
      await expect.poll(async () => ({ events: await trace(), errors, unexpected })).toEqual({ events: ["start:a:a"], errors: [], unexpected: [] });
      pan = 0.5;
      await expect.poll(trace).toEqual(["start:a:a", "dispose:a:0", "start:b:b"]);
      block = true;
      await pending.promise;
      single = true;
      await page.evaluate(() => window.show("replacement"));
      await expect.poll(trace).toEqual(["start:a:a", "dispose:a:0", "start:b:b", "dispose:b:0", "start:b:b"]);
      release.resolve();
      await page.evaluate(() => window.show("replacement", false));
      await expect(page.getByText(/No active video source matches/)).toBeVisible();
      await expect.poll(trace).toEqual(["start:a:a", "dispose:a:0", "start:b:b", "dispose:b:0", "start:b:b", "dispose:b:0"]);
      expect(errors).toEqual([]);
      expect(unexpected).toEqual([]);
    } finally {
      release.resolve();
    }
  });

  test("spatial " + dimension + "D projects only the alert origins until cleared", async ({ page }) => {
    const errors = [], unexpected = [];
    page.on("pageerror", error => errors.push(error.message));
    await page.addInitScript(value => localStorage.setItem("dimension", value), dimension);
    const identity = [[1, 0, 0], [0, 1, 0], [0, 0, 1]];
    let panoramaRequests = 0;
    await page.route("**/api/**", route => {
      const url = new URL(route.request().url()), path = url.pathname;
      const json = value => route.fulfill({ json: value });
      if (path === "/api/streams/live-views") return json([
        { id: "derived", owner_kind: "pipeline_output", camera_id: "cam", variants: [variants[1]] },
        { id: "live", camera_id: "cam", variants },
      ]);
      if (path === "/api/cameras/index") return json({ cameras: [{ id: "cam", control: { has_ptz: false } }] });
      if (path === "/api/streams/live-views/live/playback") return json(playback(url));
      if (path.includes("/demand/")) return route.fulfill({ status: 204 });
      if (path === "/api/cameras/cameras/other/panorama/saved") {
        panoramaRequests++;
        return json({ active: true, id: "saved", source_id: "b", revision: 1,
          panorama_url: "/api/texture", coverage_url: "/api/texture",
          source_panorama: { compatible: true, id: "image", revision: 1, width: 2, height: 2 },
          solution: { type: "panorama_image_plane_v1", matrix: identity, inverse_matrix: identity,
            support_polygon: [[0, 0], [1, 0], [1, 1], [0, 1]], preview: { eligible: true, reasons: [] },
            quality: { status: "ready", reasons: [], number_of_fit_points: 4 } } });
      }
      if (path === "/api/cameras/panorama-artifacts/image") return json({ artifact: { id: "image", revision: 1 } });
      if (path === "/api/texture") return route.fulfill({ contentType: "image/svg+xml",
        body: '<svg xmlns="http://www.w3.org/2000/svg" width="2" height="2"><rect width="2" height="2" fill="white"/></svg>' });
      unexpected.push(path);
      return route.abort();
    });
    await openComponent(page, "spatialSources");
    const expected = [];
    const expectChanges = async (...changes) => {
      expected.push(...changes);
      await expect.poll(() => page.evaluate(() => window.events)).toEqual(expected);
    };
    const select = origins => page.evaluate(value => window.showNotification(value), origins);
    const saved = page.getByTestId("panorama-ground-status");
    await select();
    await expect(saved).toBeVisible();
    await expectChanges("start:a:a");

    await page.evaluate(() => window.showNotification([["cam", ["b"]]], "missing"));
    await expectChanges("dispose:a:0", "start:b:b");
    await expect(saved).toHaveCount(0);
    await expect(page.locator(".spatialProjectionNotice")).toHaveCount(0);
    const frameCamera = page.getByRole("button", { name: "Frame camera", exact: true });
    await frameCamera.click();
    await expectChanges();
    await select([["other", ["a"]]]);
    await expectChanges("dispose:b:0");
    await expect(frameCamera).toHaveCount(0);
    await expect(page.locator(".notificationFrameButton")).toBeVisible();
    await expect(page.locator(".spatialProjectionNotice")).toHaveCount(0);
    expect(panoramaRequests).toBe(1);

    await select([["other", ["b"]], ["cam", []]]);
    await expect(saved).toBeVisible();
    await expectChanges("start:a:a");
    await select([]);
    await expectChanges("dispose:a:0");
    await expect(saved).toHaveCount(0);
    await expect(page.locator(".notificationFrameButton")).toBeVisible();
    await expect(page.locator(".spatialProjectionNotice")).toHaveCount(0);

    if (dimension === "2") {
      const path = page.locator(".notification2dTrail path");
      // Disconnected subjects stay separate and a solitary point never bridges them.
      await expect(path).toHaveAttribute("d", /^M [^ML]+L [^ML]+M [^ML]+L [^ML]+$/);
      await page.evaluate(() => window.showNotification([], "legacy"));
      await expect(path).toHaveAttribute("d", /^M [^ML]+L [^ML]+$/);
    }

    await select([["cam", ["unmapped"]]]);
    const diagnostic = page.locator(".spatialProjectionNotice > summary");
    await expect(diagnostic).toBeVisible();
    await expect(page.locator(".notificationFrameButton")).toBeVisible();
    const problem = page.getByText(/No active video source matches/);
    await expect(problem).toBeHidden();
    await diagnostic.click();
    await expect(problem).toBeVisible();
    await diagnostic.click();
    await expect(problem).toBeHidden();

    await page.evaluate(() => window.showNotification([], "missing"));
    const empty = page.locator(".spatialProjectionNotice");
    await expect(empty).toContainText("No location in this view");
    await expect(page.locator(".notificationFrameButton, .notification2dPin, .notification2dTrail")).toHaveCount(0);
    // A failed player is not a valid projection. A working panorama still is.
    await page.route("**/api/streams/live-views/live/playback?*", route =>
      route.fulfill({ status: 503, json: { detail: "Unavailable" } }), { times: 1 });
    await page.evaluate(() => window.showNotification([["cam", ["b"]], ["other", ["b"]]], "missing"));
    await expect(saved).toBeVisible();
    await expect(empty).toHaveCount(0);
    await page.evaluate(() => window.showNotification([["cam", ["b"]]], "missing"));
    await expect(saved).toHaveCount(0);
    await expect(empty).toContainText("No location in this view");
    await empty.getByRole("button").click();
    await expect(empty).toHaveCount(0);
    await expect(saved).toBeVisible();
    await expectChanges("start:a:a");
    await expect(page.locator(".notificationFrameButton")).toHaveCount(0);
    expect(panoramaRequests).toBe(4);
    expect(errors).toEqual([]);
    expect(unexpected).toEqual([]);
  });
  test("spatial " + dimension + "D separates coincident controls and never toggles a device on a drag", async ({ page }) => {
    const errors = [];
    page.on("pageerror", error => errors.push(error.message));
    await page.addInitScript(value => localStorage.setItem("dimension", value), dimension);
    await page.route("**/api/**", route => route.fulfill({ json: [] }));
    await openComponent(page, "spatialSources");
    await page.evaluate(() => window.showControls());
    const group = page.locator(".main2dMarkerCluster");
    const dialog = page.getByRole("dialog");
    const activations = () => page.evaluate(() => window.activations);
    const drag = async target => {
      const area = await target.boundingBox();
      const x = area.x + area.width / 2, y = area.y + area.height / 2;
      await page.mouse.move(x, y);
      await page.mouse.down();
      await page.mouse.move(x + 13, y, { steps: 4 });
      await page.mouse.move(x, y, { steps: 4 });
      await page.mouse.up();
    };
    await expect(group).toBeVisible();
    await expect(group).toHaveAccessibleName(/Washer.*Yard/);
    await drag(group);
    await expect(dialog).toHaveCount(0);
    await group.focus();
    await page.keyboard.press("Space");
    await expect(dialog).toBeVisible();
    await expect(dialog.locator(".main2dClusterTitle")).toHaveText(["Washer", "Yard"]);
    await page.keyboard.press("Escape");
    await expect(group).toBeFocused();
    await page.keyboard.press("Enter");
    const washer = dialog.locator(".main2dClusterPrimary").filter({ hasText: "Washer" });
    await drag(washer);
    await expect(dialog).toBeVisible();
    expect(await activations()).toEqual([]);
    await dialog.getByRole("button", { name: "Zoom to Washer" }).click();
    await expect(dialog).toHaveCount(0);
    await expect(group).toBeFocused();
    expect(await activations()).toEqual([]);
    await group.click();
    await washer.click();
    await expect(dialog).toHaveCount(0);
    expect(await activations()).toEqual([{ id: "Washer", intent: "longpress" }]);
    await group.click();
    await page.evaluate(() => window.showControls("other"));
    await expect(dialog).toHaveCount(0);
    expect(await activations()).toHaveLength(1);
    expect(errors).toEqual([]);
  });
}
