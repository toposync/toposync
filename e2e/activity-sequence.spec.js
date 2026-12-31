const { test, expect } = require("@playwright/test");
const { openAutomaticComponent } = require("./fixtures/automatic");
const { deferred } = require("./fixtures/composition");
const fs = require("node:fs");
const path = require("node:path");

const identifier = "a".repeat(64);
// Two synthetic, transparent 80 × 120 silhouettes keep group overlays and
// their anchors visible in screenshots without requiring any camera footage.
const fallbackImages = [
  "UklGRpAAAABXRUJQVlA4TIMAAAAvT8AdEDVAbBvJkZT4xX87pTrz/kvFjP5PwD4gb/c/AK+XebbI8y0mO8w2mOaZp0l8bjKfmdTnJffb3DB7XoPsmQ2x5zbA8LEVhlYZWWlgvYfWfWD9F/YF3Kttnu0xWWGaZx4mkySVI5cimSGbID0nP2Xjc7EzYevzsPdVs/k1s/sfOQA=",
  "UklGRpAAAABXRUJQVlA4TIQAAAAvT8AdEAaIbSM5kkK/7G+nVGfef6loFe//BOwD8nb/A/B6mWeLPN9issNsg2meeZrE5ybzmUl9XnK/zQ2z5zXIntkQe24DDB9bYWiVkZUG1nto3QfWf2FfwL3a5tkekxWmeeZhMklSOXIpkhmyCdJz8lM2Phc7E7Y+D3tfNZtfM7v/kQM=",
].map(value => Buffer.from(value, "base64"));
const sources = process.env.TOPOSYNC_CAPTURE_FIXTURES ? JSON.parse(fs.readFileSync(process.env.TOPOSYNC_CAPTURE_FIXTURES, "utf8")) : null;

async function fixture(page, rate, group, { locale = "en", partial = false } = {}) {
  const writes = [];
  const expiry = Date.now() / 1000 + 3600;
  const record = { id: "capture-notice", type: "occurrences.activity", title: "Saved event images", createdAt: new Date().toISOString(), viewed: true, priority: "high", updatedAt: new Date().toISOString(), payload: { occurrence_id: identifier } };
  const images = Array.from({ length: rate * 4 }, (_, index) => ({
    id: String(index), sequence: index + 1, evidence_id: String(index), participant_id: "first",
    camera_id: "offline", source_id: "saved", clock_domain: "fixture", observed_at: index / rate,
    capture_instance: "fixture", capture_generation: 1, frame_sequence: index,
    position: [index / rate, 1], coordinate_reference: "spatial-fixture", mapping_revision: "synthetic-position",
    gap: false, kind: "rectangle", width: 160, height: 240, anchor: [0.5, 1], rate,
    expires_at: expiry, available: true, size_bytes: 100, image_href: `images/${index}`,
    members: group ? ["first", "second"] : [],
  }));
  if (group) images.push(...images.map(item => ({ ...item, id: `${item.id}-second`, participant_id: "second", position: [item.position[0], 2], sequence: item.sequence + rate * 4, image_href: `images/${item.id}-second` })));
  images.sort((a, b) => a.observed_at - b.observed_at || a.id.localeCompare(b.id));
  const document = { id: identifier, title: record.title, revision: 1, status: "CLOSE", started_at: 0,
    ended_at: 4, last_observed_at: 4, duration_seconds: 4, duration_status: "observed", clock_domain: "fixture",
    expires_at: expiry, enrichment_allowed: true, participants: Object.fromEntries((group ? ["first", "second"] : ["first"]).map(id => [id, { id, category: "person", identification: { status: "unknown" } }])),
    evidence: {}, artifacts: [], coverage: { gaps: false, continuous_video: false }, enrichments: [],
    retention: Object.fromEntries(["event_text", "images", "private_identity", "diagnostics", "video"].map(kind => [kind, { state: kind === "images" ? "retained" : "not_retained", sample_maximum_age_seconds: 1, session_lease_seconds: 1 }])),
  };
  if (partial) {
    document.coverage = { ...document.coverage, gaps: true, samples_truncated: true };
    document.duration_status = "partial";
    document.duration_seconds = null;
  }
  await page.addInitScript(language => {
    localStorage.setItem("toposync.locale", language); localStorage.setItem("toposync.render_mode.v1", "2d");
    window.EventSource = class { constructor() { this.readyState = 1; } addEventListener() {} removeEventListener() {} close() {} };
  }, locale);
  await page.route("**/api/**", route => {
    if (!["GET", "HEAD"].includes(route.request().method())) { writes.push(route.request().url()); return route.abort(); }
    return route.continue();
  });
  await page.route("**/api/auth/status", route => route.fulfill({ json: { mode: "bypass", authenticated: true } }));
  await page.route("**/api/settings", route => route.fulfill({ json: { core: {}, extensions: {} } }));
  await page.route("**/api/settings/diagnostics", route => route.fulfill({ json: { state: "ok", can_manage: true } }));
  await page.route("**/api/extensions", route => route.fulfill({ json: [] }));
  await page.route("**/api/pipelines/telemetry/all/captures?*", route => route.fulfill({ json: {
    total: 0, group_count: 0, groups: [], markers: [], bins: [], partial: false, next_cursor: null,
  } }));
  await page.route("**/api/files/exists?**", route => route.fulfill({ json: { exists: true } }));
  await page.route(/\/files\/render2d\/.*_manifest.json$/, route => route.fulfill({ json: { version: 9, compositionId: "spatial-fixture", signature: "fixture", widthPx: 1000, heightPx: 1000, bounds: { minX: -5, maxX: 5, minZ: -5, maxZ: 5 }, base: { url: "data:image/svg+xml,%3Csvg xmlns='http://www.w3.org/2000/svg' width='1000' height='1000'%3E%3Crect width='1000' height='1000' fill='%23273543'/%3E%3C/svg%3E" }, overlays: [] } }));
  await page.route("**/api/compositions", route => route.fulfill({ json: { active_composition_id: "spatial-fixture", compositions: [{ id: "spatial-fixture", name: "Offline fixture" }] } }));
  await page.route("**/api/composition", route => route.fulfill({ json: { id: "spatial-fixture", name: "Offline fixture", elements: [{ id: "reference", type: "com.toposync.core.measurement.line", position: { x: 0, y: 0, z: 0 }, rotation: { x: 0, y: 0, z: 0 }, props: { points: [{ x: 0, z: 0 }, { x: 4, z: 0 }] } }] } }));
  await page.route(/\/api\/notifications\/count(?:\?.*)?$/, route => route.fulfill({ json: { total: 1, by_priority: { high: 1, medium: 0, low: 0 }, unread_total: 0, unread_by_priority: { high: 0, medium: 0, low: 0 } } }));
  await page.route(/\/api\/notifications(?:\?.*)?$/, route => route.fulfill({ json: { notifications: [record], next_cursor: null } }));
  await page.route("**/api/notifications/capture-notice", route => route.fulfill({ json: record }));
  await page.route(`**/api/activity/${identifier}`, route => route.fulfill({ json: { occurrence: document, permissions: { manage: false }, revisions: [], deliveries: [], maintenance_error: partial ? "occurrence_retention_unavailable" : null } }));
  await page.route(`**/api/activity/${identifier}/images?*`, route => route.fulfill({ json: { images, next_cursor: null } }));
  await page.route(`**/api/activity/${identifier}/images/*`, route => {
    const [frame, participant] = path.basename(new URL(route.request().url()).pathname).split("-");
    const index = Number(frame);
    const files = sources?.[group ? "referencia_grupo" : "referencia_pessoa"];
    const file = files?.[index * (6 / rate)];
    return route.fulfill({ contentType: "image/webp", body: file ? fs.readFileSync(file) : fallbackImages[participant === "second" ? 1 : 0] });
  });
  return { writes, images, occurrence: document };
}

for (const rate of [1, 2, 3]) for (const group of [false, true]) test(`${group ? "group" : "person"} at ${rate} images per second`, async ({ page }, info) => {
  const { writes, images } = await fixture(page, rate, group);
  await page.goto("/#/main?notification=capture-notice");
  await page.getByRole("button", { name: /Saved event images/ }).click();
  await page.getByRole("button", { name: "Open selected notification details" }).click();
  const sequence = page.getByRole("region", { name: "Event images" });
  await expect(sequence.locator("img")).toHaveCount(1);
  if (group) { await page.getByRole("button", { name: "Group · synchronized images" }).click(); await expect(sequence.locator("img")).toHaveCount(2); }
  await expect.poll(() => sequence.locator("img").evaluateAll(items => items.every(image => image.complete && image.naturalWidth > 0))).toBe(true);
  const slider = sequence.getByRole("slider");
  await expect(slider).toHaveAttribute("max", "4");
  await sequence.getByRole("button", { name: "Play", exact: true }).click();
  await expect.poll(() => slider.inputValue()).not.toBe("0");
  await sequence.getByRole("button", { name: "Pause", exact: true }).click();
  const stopped = await slider.inputValue();
  await page.waitForTimeout(150); expect(await slider.inputValue()).toBe(stopped);
  await slider.focus();
  await slider.press("End");
  expect(Number(await slider.inputValue())).toBe(4);
  await expect(sequence.locator("img")).toHaveCount(group ? 2 : 1);
  await expect(page.locator(".activityMapImage")).toHaveCount(group ? 2 : 1);
  await page.screenshot({ path: info.outputPath("desktop.png") });
  await page.setViewportSize({ width: 390, height: 844 });
  await expect(sequence.getByRole("button", { name: "Play", exact: true })).toBeVisible();
  await expect(page.locator(".activityMapImage")).toHaveCount(group ? 2 : 1);
  for (const photo of await page.locator(".activityMapImage").all()) await expect(photo).toBeInViewport({ ratio: 0.99 });
  expect(await page.evaluate(() => document.documentElement.scrollWidth <= innerWidth)).toBe(true);
  await page.screenshot({ path: info.outputPath("mobile.png") });
  expect(writes).toEqual([]);
});

for (const mobile of [false, true]) test(`the selected route survives closing the player on ${mobile ? "mobile" : "desktop"}`, async ({ page }, info) => {
  if (mobile) await page.setViewportSize({ width: 390, height: 844 });
  const { writes } = await fixture(page, 2, false);
  const pictures = [];
  page.on("request", request => {
    if (new URL(request.url()).pathname.includes(`/activity/${identifier}/images/`)) pictures.push(request.url());
  });
  await page.goto("/");
  const bell = page.locator(".notificationsToggleButton");
  if (mobile) await bell.click();
  await page.getByRole("button", { name: /Saved event images/ }).click();
  const dock = page.locator(".activityPlaybackDock");
  const route = page.locator(".notification2dTrail path");
  const assertEightPositions = () => expect.poll(async () => (await route.getAttribute("d"))?.split(" L ").length).toBe(8);
  const open = page.getByRole("button", { name: "Open selected notification details" });
  if (!mobile) {
    await assertEightPositions();
    await expect(dock).toHaveCount(0);
    expect(pictures).toHaveLength(0);
    await open.click();
  }
  await expect(dock.locator(".activitySequenceFrame img")).toHaveCount(1);
  await assertEightPositions();
  await dock.getByRole("slider").press("End");
  await expect(dock.locator("img")).toHaveAttribute("data-image-id", "7");
  if (mobile) {
    const [photo, frame, recenter] = await Promise.all([".activityMapImage", ".notificationFrameButton", ".viewportRecenter"]
      .map(selector => page.locator(selector).boundingBox()));
    expect(photo.y + photo.height).toBeLessThanOrEqual(Math.min(frame.y, recenter.y));
    expect(frame.x + frame.width).toBeLessThanOrEqual(recenter.x);
  }
  await dock.getByRole("button", { name: "Close", exact: true }).click();
  await expect(dock).toHaveCount(0);
  await expect(page.locator(".activityMapImage")).toHaveCount(0);
  await assertEightPositions();
  await page.screenshot({ path: info.outputPath("route-without-player.png") });
  await bell.click();
  await open.click();
  await expect(dock.getByRole("slider")).toHaveValue("4");
  await expect(dock.locator("img")).toHaveAttribute("data-image-id", "7");
  await assertEightPositions();
  await dock.getByRole("button", { name: "Close", exact: true }).click();
  await page.locator(".clearNotificationFocus").click();
  await expect(route).toHaveCount(0);
  await expect(page.locator(".notification2dPin")).toHaveCount(0);
  expect(writes).toEqual([]);
});

function retainObservations(occurrence, images) {
  for (const item of images) {
    occurrence.evidence[item.id] = { participant_id: item.participant_id, camera_id: item.camera_id, source_id: item.source_id,
      capture_instance: item.capture_instance, capture_generation: item.capture_generation, frame_sequence: item.frame_sequence,
      clock_domain: item.clock_domain, observed_at: item.observed_at, gap: item.gap, position: item.position,
      coordinate_reference: item.coordinate_reference, mapping_revision: item.mapping_revision, position_error_metres: null };
  }
}

for (const scenario of ["one photo on mobile", "four photos", "expired first photo", "first photo on another floor"]) {
  test("the open player keeps authorized observations with " + scenario, async ({ page }) => {
    const mobile = scenario === "one photo on mobile";
    if (mobile) await page.setViewportSize({ width: 390, height: 723 });
    const { images, occurrence, writes } = await fixture(page, 2, false);
    const otherFloor = scenario === "first photo on another floor";
    if (otherFloor) images[0].coordinate_reference = "other";
    retainObservations(occurrence, images);
    if (mobile) images.splice(1);
    if (scenario === "four photos") images.splice(4);
    if (scenario === "expired first photo") Object.assign(images[0], { available: false, image_href: null, expires_at: 1 });
    await page.goto("/");
    if (mobile) await page.locator(".notificationsToggleButton").click();
    await page.getByRole("button", { name: /Saved event images/ }).click();
    if (!mobile) await page.getByRole("button", { name: "Open selected notification details" }).click();
    const dock = page.locator(".activityPlaybackDock");
    await expect(dock.locator(".activitySequenceFrame")).toBeVisible();
    await expect(page.locator(".activityMapImage")).toHaveCount(otherFloor || !images[0].available ? 0 : 1);
    const checkRoute = async () => {
      const route = page.locator(".notification2dTrail path");
      await expect(route).toBeInViewport();
      await expect.poll(async () => (await route.getAttribute("d")).split(" L ").length).toBe(otherFloor ? 7 : 8);
    };
    await checkRoute();
    await dock.getByRole("button", { name: "Close", exact: true }).click();
    await checkRoute();
    expect(writes).toEqual([]);
  });
}

test("a playback gap keeps the elapsed route without a photo or a shortcut to the next segment", async ({ page }) => {
  const { images } = await fixture(page, 2, false);
  for (const image of images.slice(3)) image.observed_at += 3;
  images[3].gap = true;
  await page.goto("/");
  await page.getByRole("button", { name: /Saved event images/ }).click();
  await page.getByRole("button", { name: "Open selected notification details" }).click();
  const slider = page.locator(".activityPlaybackDock").getByRole("slider");
  await expect(page.locator(".activityMapImage")).toHaveCount(1);
  await slider.evaluate(input => { input.valueAsNumber = 2.5; input.dispatchEvent(new Event("input", { bubbles: true })); });
  await expect(page.locator(".activityMapImage")).toHaveCount(0);
  const route = page.locator(".notification2dTrail path");
  await expect(route).toHaveAttribute("d", /^M [^ML]+ L [^ML]+ L [^ML]+$/);
  await slider.press("End");
  await expect(route).toHaveAttribute("d", /^M .* M /);
  await expect(page.locator(".activityMapImage")).toHaveCount(1);
});

async function chooseView(page, name) {
  await page.getByRole("button", { name: /^View:/ }).click();
  await page.getByRole("dialog").getByText(name, { exact: true }).click();
}

async function openDistantActivityMap(page, initialArea) {
  const { images, writes } = await fixture(page, 2, false);
  for (const item of images) item.position[0] += 140;
  const composition = {
    id: "spatial-fixture", name: "Offline fixture",
    meta: { georeference: { version: 1, latitude: -27, longitude: -48, rotationDegrees: 0, scale: 1, axes: "x-east-z-south", units: "metres" } },
    elements: [{ id: "span", type: "com.toposync.core.measurement.line", name: "Span",
      position: { x: 0, y: 0, z: 0 }, rotation: { x: 0, y: 0, z: 0 }, props: { points: [{ x: -3, z: -2 }, { x: 3, z: 2 }] } }],
  };
  if (initialArea) {
    const root = path.resolve(__dirname, "../extensions/structural/src/toposync_ext_structural");
    const manifest = require(path.join(root, "extension.json"));
    await page.route("**/api/extensions", route => route.fulfill({ json: [{
      ...manifest, frontend: { ...manifest.frontend, remote_entry_url: "/fixture-structural/remoteEntry.js" },
    }] }));
    await page.route("**/fixture-structural/*", route => route.fulfill({
      path: path.join(root, "static", path.basename(new URL(route.request().url()).pathname)), contentType: "application/javascript",
    }));
    composition.meta.initial_view_area_id = "yard";
    composition.elements.push({ id: "yard", type: "com.toposync.structural.area", name: "Yard",
      position: { x: 0, y: 0, z: 0 }, rotation: { x: 0, y: 0, z: 0 },
      props: { vertices: [[-3, -15], [3, -15], [3, 15], [-3, 15]].map(([x, z]) => ({ x, z })) } });
  }
  await page.route("**/api/composition", route => route.fulfill({ json: composition }));
  await page.route("**/api/maps/compositions", route => route.fulfill({ json: [composition] }));
  await page.route("**/api/maps/config", route => route.fulfill({ json: {
    background: { id: "none", name: "Local map", url: "https://example.invalid/{z}/{x}/{y}", attribution: "", nativeZoom: 17 },
    geocoding: { name: "", host: "", attribution: "" },
  } }));
  await page.goto("/");
  await chooseView(page, "Geographic map");
  await page.getByRole("button", { name: "Continue without background" }).click();
  if (initialArea) await expect(page.locator(".geographicRecenter")).toHaveText("Show all");
  return { images, writes };
}

for (const action of ["wait", "wait without area", "change zoom", "visit the plan while loading"]) {
  test("a geographic activity resolves its first position after selection and " + action, async ({ page }) => {
    await page.setViewportSize({ width: 390, height: 723 });
    const { images, writes } = await openDistantActivityMap(page, action !== "wait without area");
    const requested = deferred(), release = deferred();
    await page.route(`**/api/activity/${identifier}/images?*`, async route => {
      requested.resolve();
      await release.promise;
      await route.fulfill({ json: { images, next_cursor: null } });
    });
    const pin = page.locator(".geographicNotificationTarget");
    try {
      await page.locator(".notificationsToggleButton").click();
      await page.locator(".notificationCard").first().click();
      await requested.promise;
      await expect(pin).toHaveCount(0);
      if (action === "change zoom") {
        await page.locator(".geographicLeaflet").press("-");
        await expect(page.locator(".geographicRecenter")).toHaveText("Return to initial area");
      }
      if (action === "visit the plan while loading") await chooseView(page, "2D (Plan)");
    } finally { release.resolve(); }
    if (action === "visit the plan while loading") {
      await page.getByRole("button", { name: "Close notifications" }).click();
      await expect(page.locator(".notification2dTrail path")).toBeInViewport();
      await chooseView(page, "Geographic map");
    }
    if (action === "change zoom") {
      await expect(page.locator(".notificationFrameButton")).toBeVisible();
      await expect(pin).not.toBeInViewport();
      await page.locator(".notificationFrameButton").click();
    }
    await expect(pin).toBeInViewport();
    await expect(page.locator(".notification2dTrail polyline")).toBeInViewport();
    expect(writes).toEqual([]);
  });
}

test("returning to a map without an initial area respects a new plan selection and subsequent manual zoom", async ({ page }) => {
  const { writes } = await openDistantActivityMap(page, false);
  await chooseView(page, "2D (Plan)");
  await page.locator(".notificationCard").first().click();
  await expect(page.locator(".notification2dTrail path")).toBeInViewport();
  await chooseView(page, "Geographic map");
  const pin = page.locator(".geographicNotificationTarget");
  await expect(pin).toBeInViewport();
  const scale = page.locator(".leaflet-control-scale");
  const original = await scale.innerText();
  await page.locator(".geographicLeaflet").press("-");
  await expect(scale).not.toHaveText(original);
  const changed = await scale.innerText();
  await chooseView(page, "2D (Plan)");
  await chooseView(page, "Geographic map");
  await expect(pin).toBeInViewport();
  await expect(scale).toHaveText(changed);
  expect(writes).toEqual([]);
});

test("a damaged picture does not hide authorized positions", async ({ page }) => {
  await fixture(page, 2, false);
  await page.route(`**/api/activity/${identifier}/images/*`, route => route.fulfill({ contentType: "image/webp", body: "invalid" }));
  await page.goto("/");
  await page.getByRole("button", { name: /Saved event images/ }).click();
  await page.getByRole("button", { name: "Open selected notification details" }).click();
  const dock = page.locator(".activityPlaybackDock");
  await expect(dock.getByRole("alert")).toContainText("Could not open the saved image.");
  await expect(page.locator(".activityMapImage")).toHaveCount(0);
  await expect(page.locator(".notification2dTrail path")).toHaveCount(1);
  await dock.getByRole("button", { name: "Close", exact: true }).click();
  await expect(page.locator(".notification2dTrail path")).toHaveCount(1);
});

test("permission loss clears a selected route while the player is closed", async ({ page }) => {
  await fixture(page, 2, false);
  await page.goto("/");
  await page.getByRole("button", { name: /Saved event images/ }).click();
  await expect(page.locator(".notification2dTrail path")).toHaveCount(1);
  await expect(page.locator(".activityPlaybackDock")).toHaveCount(0);
  await page.route(`**/api/activity/${identifier}/images?*`, route => route.fulfill({ status: 403, json: { detail: "Forbidden" } }));
  await expect(page.locator(".notification2dTrail path")).toHaveCount(0, { timeout: 10000 });
  await expect(page.locator(".notification2dPin")).toHaveCount(0);
  await page.getByRole("button", { name: "Open selected notification details" }).click();
  await expect(page.locator(".activityPlaybackDock [role=alert]")).toBeVisible();
  await expect(page.locator(".activitySequenceFrame img")).toHaveCount(0);
});

test("a closed player's image positions expire without waiting for another poll", async ({ page }) => {
  const { images } = await fixture(page, 2, false);
  const now = Date.now();
  await page.clock.install({ time: now });
  for (const item of images) item.expires_at = now / 1000 + 4;
  await page.goto("/");
  await page.getByRole("button", { name: /Saved event images/ }).click();
  await expect(page.locator(".notification2dTrail path")).toHaveCount(1);
  await page.clock.fastForward(4200);
  await expect(page.locator(".notification2dTrail path")).toHaveCount(0);
  await expect(page.locator(".notification2dPin")).toHaveCount(0);
});

test("a text-only observation survives media expiry but disappears at event expiry", async ({ page }) => {
  const { occurrence, images } = await fixture(page, 2, false);
  const now = Date.now();
  await page.clock.install({ time: now });
  occurrence.expires_at = now / 1000 + 4;
  retainObservations(occurrence, images);
  for (const item of images) {
    item.expires_at = now / 1000 - 1;
    item.available = false;
    item.image_href = null;
  }
  await page.goto("/");
  await page.getByRole("button", { name: /Saved event images/ }).click();
  await expect(page.locator(".notification2dTrail path")).toHaveCount(1);
  await page.getByRole("button", { name: "Open selected notification details" }).click();
  await expect(page.locator(".activitySequenceFrame img")).toHaveCount(0);
  await expect(page.locator(".activityPlaybackDock")).toContainText("This image has expired.");
  await expect(page.locator(".notification2dTrail path")).toHaveCount(1);
  await page.clock.fastForward(4200);
  await expect(page.locator(".notification2dTrail path")).toHaveCount(0);
  await expect(page.locator(".notification2dPin")).toHaveCount(0);
});

test("permission loss removes the loaded image", async ({ page }) => {
  await fixture(page, 2, false);
  await page.goto("/#/main?notification=capture-notice");
  await page.getByRole("button", { name: /Saved event images/ }).click();
  await page.getByRole("button", { name: "Open selected notification details" }).click();
  await expect(page.locator(".activitySequenceFrame img")).toHaveCount(1);
  await page.route(`**/api/activity/${identifier}/images?*`, route => route.fulfill({ status: 404, json: { detail: "Unavailable" } }));
  await expect(page.locator(".activitySequenceFrame img")).toHaveCount(0, { timeout: 10000 });
  await expect(page.locator(".activityMapImage")).toHaveCount(0);
});

test("the visible notification action opens a photo by keyboard without changing map selection behavior", async ({ page }) => {
  await fixture(page, 1, false);
  await page.goto("/#/main?notification=capture-notice");
  await page.getByRole("button", { name: /Saved event images/ }).click();
  const dock = page.locator(".activityPlaybackDock");
  await expect(dock).toHaveCount(0);
  const button = page.getByRole("button", { name: "Open notification", exact: true });
  await button.press("Enter");
  await expect(dock.locator(".activitySequenceFrame img")).toHaveCount(1);
  await dock.getByRole("button", { name: "Close", exact: true }).press("Escape");
  await expect(button).toBeFocused();
  await page.setViewportSize({width: 390, height: 844});
  await button.click();
  await expect(dock.locator(".activitySequenceFrame img")).toHaveCount(1);
  await expect(page.locator(".railNotifications")).toHaveCount(0);
  expect(await dock.evaluate(element => element.scrollWidth <= element.clientWidth)).toBe(true);
});

test("the former Automatic settings link redirects to Pipelines", async ({ page }) => {
  const { installPipelineEditorFixture } = require("./fixtures/pipeline-editor");
  await installPipelineEditorFixture(page);
  await page.goto("/settings?panel=__automatic__");
  await expect(page).toHaveURL(/\/settings\/pipelines$/);
});

test("Automatic component keeps the high filter and reopens the same stored image in activity history", async ({ page }, info) => {
  const { writes, images } = await fixture(page, 2, false);
  const scope = { kind: "physical_area", composition_id: "space", area_id: "area", camera_ids: ["camera"], excluded_camera_ids: [] };
  const intent = { id: "first", name: "Garage", requested: true, scope, capability: "vision.presence", condition: {}, customizations: {}, consents: [],
    consequence: { capability: "core.record", parameters: { notice: "in_app", captures_enabled: true } } };
  const marker = Date.now() / 1000 - 2;
  const item = { id: identifier, objective_id: intent.id, show_in_app: true, status: "CLOSE", title: intent.name,
    created_at: marker, expires_at: marker + 1000, in_app_notification_id: "medium-notice" };
  let passage = false, projected = false, photo = false;
  await page.route("**/api/automatic", route => route.fulfill({ json: {
    captured_at: marker, configuration: { enabled: true, revision: 1, intents: [intent], defaults: {}, blocked_camera_ids: [] },
    activities: { first: { state: "active", last_result: { at: marker, received: 1 }, sources: [] } }, targets: [{ name: "Ground · Garage", id: "place", scope, sources: [] }], catalog: [],
  } }));
  await page.route(/\/api\/activity\?.*/, route => {
    const query = new URL(route.request().url()).searchParams;
    expect(query.get("objective_id")).toBe(intent.id);
    expect(query.get("in_app_only")).toBe("true");
    if (query.has("created_after")) {
      expect(query.get("created_after")).toBe(String(marker));
      expect(query.get("order")).toBe("oldest");
      expect(query.get("limit")).toBe("1");
      passage = true;
    }
    return route.fulfill({ json: { occurrences: passage ? [{ ...item, in_app_notification_id: projected ? item.in_app_notification_id : null }] : [], next_cursor: null } });
  });
  await page.route("**/api/notifications/medium-notice", route => route.fulfill({ json: {
    id: item.in_app_notification_id, title: intent.name, type: "occurrences.activity", priority: "medium", payload: { occurrence_id: identifier },
  } }));
  await page.route(`**/api/activity/${identifier}/images?*`, route => route.fulfill({ json: { images: photo ? images : [], next_cursor: null } }));
  await page.setViewportSize({ width: 390, height: 844 });
  await page.addInitScript(() => {
    const key = "toposync.notifications_filter.v2";
    if (!localStorage.getItem(key)) localStorage.setItem(key, JSON.stringify({ priorities: ["high"] }));
  });
  await openAutomaticComponent(page);
  const card = page.locator(".automaticNotice");
  const open = card.getByRole("button", { name: "Open notification", exact: true });
  const filter = () => page.evaluate(() => JSON.parse(localStorage.getItem("toposync.notifications_filter.v2")).priorities);
  const detail = card.locator(`.activityView[data-occurrence-id="${identifier}"][data-notification-id="medium-notice"]`);
  await card.getByRole("button", { name: "Test notifications for Garage" }).click();
  await expect(card.getByText("Activity recorded. Waiting for the notification.")).toBeVisible();
  await expect(open).toHaveCount(0);
  projected = true;
  await page.evaluate(() => window.dispatchEvent(new Event("toposync:activity-update")));
  await open.press("Enter");
  await expect(detail).toBeVisible();
  expect(await filter()).toEqual(["high"]);
  await expect(detail.getByText("Waiting for the image to be saved…")).toBeVisible();
  photo = true;
  await expect(detail.locator(".activitySequenceFrame img")).toHaveAttribute("data-image-id", "0");
  expect(await filter()).toEqual(["high"]);
  expect(await card.evaluate(element => element.scrollWidth <= element.clientWidth)).toBe(true);
  await page.screenshot({ path: info.outputPath("notification-mobile.png") });
  await page.reload();
  await card.getByRole("button", { name: "View notifications for Garage" }).click();
  // Simulate an observation arriving while the server assembles the detail.
  let conflicts = 0;
  await page.route(`**/api/activity/${identifier}`, route => {
    conflicts += 1;
    return route.fulfill({ status: 409, json: { detail: "Occurrence changed" } });
  }, { times: 1 });
  await card.locator(`.automaticNoticeHistory [data-occurrence-id="${identifier}"] button`).press("Enter");
  await expect(detail.locator(".activitySequenceFrame img")).toHaveAttribute("data-image-id", "0");
  expect(conflicts).toBe(1);
  await card.getByRole("button", { name: "Back", exact: true }).click();
  await expect(card.locator(".automaticNoticeHistory")).toBeVisible();
  expect(await filter()).toEqual(["high"]);
  expect(writes).toEqual([]);
});

test("synchronized group remains available while switching between plan and three-dimensional view", async ({ page }, info) => {
  await fixture(page, 2, true);
  await page.goto("/#/main?notification=capture-notice");
  await page.getByRole("button", { name: /Saved event images/ }).click();
  await page.getByRole("button", { name: "Open selected notification details" }).click();
  await page.getByRole("button", { name: "Group · synchronized images" }).click();
  const dock = page.locator(".activityPlaybackDock");
  await expect(dock.locator(".activitySequenceFrame img")).toHaveCount(2);
  await dock.getByRole("slider").press("End");
  for (const mode of ["2D (Plan)", "3D", "2D (Plan)"]) {
    await page.getByRole("button", { name: /^(View|Rendering):/ }).click();
    await page.getByRole("dialog").getByText(mode, { exact: true }).click();
    if (mode === "3D") await expect(page.locator(".notificationSpatialViewport canvas")).toBeVisible();
    else {
      await expect(page.locator(".activityMapImage")).toHaveCount(2);
      await expect(page.locator(".notification2dTrail path")).toHaveAttribute("d", /M .* M /);
    }
    await expect(dock.getByRole("slider")).toHaveValue("4");
    await page.screenshot({ path: info.outputPath(mode === "3D" ? "three-dimensional.png" : "plan.png") });
  }
  await dock.getByRole("button", { name: "Close", exact: true }).click();
  await expect(dock).toHaveCount(0);
  await expect(page.locator(".notification2dTrail path")).toHaveAttribute("d", /M .* M /);
  await expect(page.locator(".activityMapImage")).toHaveCount(0);
});

for (const [locale, open, warning, cleanup] of [
  ["en", "Open selected notification details", "Partial history. The sample limit was reached.", "Cleanup is unavailable"],
  ["pt-BR", "Abrir detalhes da notificação selecionada", "Histórico parcial por limite de amostras.", "A limpeza está indisponível"],
]) test("partial activity history and pending cleanup in " + locale, async ({ page }) => {
  const { writes } = await fixture(page, 1, true, { locale, partial: true });
  await page.goto("/#/main?notification=capture-notice");
  await page.getByRole("button", { name: /Saved event images/ }).click();
  await page.getByRole("button", { name: open }).click();
  const view = page.locator(".activityView").filter({ visible: true });
  await expect(view.getByText(warning, { exact: true })).toHaveCount(1);
  await expect(view.getByText(warning, { exact: true })).toBeVisible();
  await expect(view.getByRole("alert").filter({ hasText: cleanup })).toBeVisible();
  await expect(view).not.toContainText(/Observed for|Duração observada|clocks cannot|relógios não/);
  await page.setViewportSize({ width: 390, height: 844 });
  await expect(view.getByText(warning, { exact: true })).toBeVisible();
  expect(await page.evaluate(() => document.documentElement.scrollWidth <= innerWidth)).toBe(true);
  expect(writes).toEqual([]);
});

test("activity storage failure explains the retry and recovers on refresh", async ({ page }) => {
  const { writes } = await fixture(page, 1, false);
  let failed = true;
  await page.route(`**/api/activity/${identifier}`, route => failed
    ? route.fulfill({ status: 503, json: { detail: "occurrence_storage_unavailable" } })
    : route.fallback());
  await page.goto("/#/main?notification=capture-notice");
  await page.getByRole("button", { name: /Saved event images/ }).click();
  await page.getByRole("button", { name: "Open selected notification details" }).click();
  const view = page.locator(".activityView").filter({ visible: true });
  await expect(view.getByRole("alert")).toContainText("Event storage is unavailable");
  failed = false;
  await view.getByRole("button", { name: "Refresh" }).click();
  await expect(view.getByRole("alert")).toHaveCount(0);
  await expect(view.locator(".activitySequenceFrame img")).toHaveCount(1);
  expect(writes).toEqual([]);
});
