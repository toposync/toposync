const { test, expect } = require("@playwright/test");
const { compositionFixture, deferred } = require("./fixtures/composition");
const { notificationObstacles, resolveSpatialCaptures, spatialLabels } = require("../frontend/src/ui/activity/SpatialLayout");

const reference = { version: 1, latitude: -27, longitude: -48, rotationDegrees: 0, scale: 1, axes: "x-east-z-south", units: "metres" };

function capture(id, options = {}) {
  return {
    id, count: 1,
    markers: [{ ts: Date.now() / 1000 - 1, rel_path: "test/" + id + ".jpg", node_id: "storage", metric_id: "store.image", ...options }],
  };
}

test("a camera must be unambiguous, probable locations require opt-in and explicit positions stay on their floor", () => {
  const camera = (id, x) => ({ type: "camera", position: { x, y: 2, z: 0 }, props: { id } });
  const types = { camera: { getCaptureCameraId: item => item.props.id } };
  const floors = [
    { id: "first", elements: [camera("one", 1), camera("two", 2), camera("shared", 4)], meta: { georeference: reference } },
    { id: "second", elements: [camera("shared", 5)] },
  ];
  const groups = [
    capture("shared", { camera_id: "shared" }), capture("unknown"),
    capture("one", { camera_id: "one" }), capture("probable", { camera_id: "two", camera_inferred: true }),
    capture("other", { camera_id: "one", world: { x: 3, z: 0, composition_id: "second" } }),
    capture("world", { camera_id: "shared", world: { x: 6, z: 0, composition_id: "first" } }),
  ];
  const fixed = resolveSpatialCaptures(groups, floors, types, "first", false, false);
  expect(fixed.points.map(point => [point.origin, point.x])).toEqual([["camera", 1], ["position", 6]]);
  expect(fixed.sections.unplaced.map(group => group.id)).toEqual(["shared", "unknown", "probable"]);
  expect(fixed.sections.other.map(group => group.id)).toEqual(["other"]);
  const map = resolveSpatialCaptures(groups, floors, types, "first", true, true);
  expect(map.sections.probable.map(group => group.id)).toEqual(["probable"]);
  expect(map.sections.unplaced.map(group => group.id)).toEqual(["shared", "unknown", "other"]);
});

test("grouping follows zoom without mixing floors or covering controls, and bounds the preview budget", () => {
  const source = (x, y, id, origin = "position", compositionId = "home") => ({ x, y, z: 0, compositionId, origin, group: capture(id) });
  const points = [source(118, 122, "one"), source(158, 126, "two"), source(-1, 125, "outside")];
  expect(spatialLabels(points, point => point, 390, 600)[0].count).toBe(2);
  expect(spatialLabels(points, point => ({ x: point.x * 3, y: point.y }), 600, 600)).toHaveLength(2);
  const overlap = [points[0], source(118, 122, "second", "position", "other"), source(118, 122, "third", "camera")];
  const labels = spatialLabels(overlap, point => point, 390, 600);
  expect(labels.every(label => label.count === 1)).toBe(true);
  expect(labels.filter(label => label.preview)).toHaveLength(1);
  expect(spatialLabels(points, point => point, 390, 600, [{ left: 0, right: 390, top: 0, bottom: 600 }])).toHaveLength(0);
  const dense = Array.from({ length: 1000 }, (_, index) => source((index % 40) * 60, 40 + Math.floor(index / 40) * 60, String(index)));
  const desktop = spatialLabels(dense, point => point, 1280, 900);
  expect(desktop.length).toBeLessThanOrEqual(40);
  expect(desktop.filter(label => label.preview)).toHaveLength(4);
});

test("a mobile label can move sideways without covering a route, its pin or an anchored image", () => {
  const point = { x: 155, y: 300, z: 0, compositionId: "home", origin: "camera", group: capture("one") };
  const obstacles = notificationObstacles({
    screenX: 156, screenY: 540,
    trails: [[{ x: 156, y: 20 }, { x: 156, y: 540 }], [{ x: 290, y: 450 }]],
    companions: [{ screenX: 275, screenY: 380, image: { anchor: [0.5, 1] } }],
  });
  const labels = spatialLabels([point], p => p, 320, 584, obstacles);
  expect(labels).toHaveLength(1);
  const [label] = labels;
  expect(label.preview).toBe(true);
  expect(label.left + label.width).toBeLessThan(156);
  expect(obstacles.some(rect => label.left < rect.right && label.left + label.width > rect.left &&
    label.top < rect.bottom && label.top + 44 > rect.top)).toBe(false);
});

async function scene(page, renderMode, { locations, denied, focus, direct, sequence, otherFloor } = {}) {
  const { composition, other, unexpectedWrites } = await compositionFixture(page, { renderMode });
  const errors = [];
  page.on("pageerror", error => errors.push(error.message));
  composition.meta = { georeference: reference };
  composition.elements = [{
    id: "span", type: "com.toposync.core.measurement.line", name: "Span",
    position: { x: 0, y: 0, z: 0 }, rotation: { x: 0, y: 0, z: 0 },
    props: { points: [{ x: -3, z: -2 }, { x: 3, z: 2 }] },
  }];
  if (otherFloor) other.meta = { georeference: reference };
  const origin = { x: 0, z: 0, composition_id: composition.id };
  const focused = otherFloor ? { ...origin, composition_id: other.id } : origin;
  const first = capture("first", { camera_id: "source", world: origin, notification_id: "latest" });
  const second = capture("second", { world: origin });
  const groups = direct ? [first] : locations ? Array.from({ length: locations }, (_, index) => capture(String(index), { world: origin }))
    : [first, second, capture("elsewhere", { world: { ...origin, composition_id: other.id } }), capture("unplaced")];
  const requests = [], files = [];
  if (focus) {
    const now = new Date().toISOString();
    await page.route("**/api/notifications/*/stream**", route => route.fulfill({ status: 204 }));
    const occurrenceId = "a".repeat(64);
    if (sequence) {
      const expiry = Date.now() / 1000 + 3600;
      const occurrence = {
        id: occurrenceId, title: "Notice latest", revision: 1, status: "CLOSE", duration_status: "observed",
        started_at: 0, ended_at: 1, last_observed_at: 1, duration_seconds: 1, clock_domain: "fixture", expires_at: expiry,
        participants: { first: { id: "first", category: "person", identification: { status: "unknown" } } },
        evidence: {}, artifacts: [], coverage: {}, enrichments: [],
        retention: Object.fromEntries(["event_text", "images", "private_identity", "diagnostics", "video"].map(kind => [kind, { state: "retained" }])),
      };
      await page.route(`**/api/activity/${occurrenceId}`, route => route.fulfill({ json: {
        occurrence, permissions: { manage: false }, revisions: [], deliveries: [],
      } }));
      await page.route(`**/api/activity/${occurrenceId}/images?*`, route => route.fulfill({ json: {
        images: [{ id: "1", sequence: 1, participant_id: "first", evidence_id: "1", observed_at: 0, clock_domain: "fixture",
          expires_at: expiry, available: true, image_href: "images/1", members: [], camera_id: "fixture", rate: 1 }], next_cursor: null,
      } }));
      await page.route(`**/api/activity/${occurrenceId}/images/1`, route => route.fulfill({
        contentType: "image/svg+xml", body: '<svg xmlns="http://www.w3.org/2000/svg" width="120" height="80"/>',
      }));
    }
    const history = otherFloor ? { world: focused, spatial_history: { version: 1, trails: [{ points: [
      { ...focused, x: -2, z: -2 }, { ...focused, x: 1 }, { ...focused, gap_before: true },
    ] }] } } : {};
    const notices = ["earlier", "latest"].map(id => ({
      id, title: "Notice " + id, type: sequence ? "occurrences.activity" : "pipelines.tracking", priority: "high", viewed: true,
      createdAt: now, updatedAt: now, payload: sequence ? { occurrence_id: occurrenceId } : { source: "pipelines", status: "closed", ...history },
    }));
    await page.route(/\/api\/notifications(?:\?.*)?$/, route => route.fulfill({ json: { notifications: notices, next_cursor: null } }));
    await page.route(/\/api\/notifications\/(?:latest|earlier)$/, route => route.fulfill({ json: notices.find(n => route.request().url().endsWith(n.id)) }));
    await page.route(/\/api\/notifications\/count(?:\?.*)?$/, route => route.fulfill({ json: { total: notices.length, unread_total: 0 } }));
  }
  await page.route("**/api/maps/compositions", route => route.fulfill({ json: [composition, other] }));
  await page.route("**/api/maps/config", route => route.fulfill({ json: {
    background: { id: "none", name: "Local map", url: "https://example.invalid/{z}/{x}/{y}", attribution: "", nativeZoom: 17 },
    geocoding: { name: "", host: "example.invalid", attribution: "" },
  } }));
  await page.route("https://example.invalid/**", route => route.abort());
  await page.route("**/api/files/exists?**", route => route.fulfill({ json: { exists: true } }));
  await page.route("**/files/render2d/*_manifest.json", route => route.fulfill({ json: {
    version: 9, compositionId: composition.id, widthPx: 100, heightPx: 100, overlays: [],
    bounds: { minX: -5, maxX: 5, minZ: -5, maxZ: 5 },
    base: { url: "data:image/svg+xml,%3Csvg xmlns='http://www.w3.org/2000/svg' width='100' height='100'/%3E" },
  } }));
  await page.route("**/files/test/*.jpg*", route => {
    files.push(new URL(route.request().url()).pathname);
    return route.fulfill({ contentType: "image/svg+xml", body: '<svg xmlns="http://www.w3.org/2000/svg" width="72" height="204"><rect width="72" height="204" fill="teal"/></svg>' });
  });
  await page.route("**/api/pipelines/telemetry/all/captures?**", async route => {
    const query = new URL(route.request().url()).searchParams;
    requests.push(query);
    if (denied?.()) return route.fulfill({ status: 403, json: { detail: "Denied" } });
    const items = query.get("mode") === "items";
    const id = query.get("notification_id");
    if (focus && id === "earlier") await focus.promise;
    // Same spatial cell, older than the default one-hour window, with a different image per notice.
    const source = sequence && id ? [] : focus && id ? [{ ...capture(id, {
      world: focused, camera_name: "Camera " + id, notification_id: id, ts: Date.now() / 1000 - 86400,
    }), id: "first" }] : groups;
    const selected = source.filter(group => query.getAll("group_id").includes(group.id));
    const pageGroups = query.has("cursor") ? source.slice(200) : source.slice(0, 200);
    return route.fulfill({ json: {
      matched_notifications: query.has("match_notifications"),
      total: items ? selected.length : source.length, group_count: source.length, bins: [], partial: false,
      next_cursor: !items && source.length > 200 && !query.has("cursor") ? "next" : null,
      groups: items ? [] : pageGroups, markers: items ? selected.flatMap(group => group.markers) : [],
    } });
  });
  await page.goto("/");
  if (renderMode === "geographic") await page.getByRole("button", { name: "Continue without background" }).click();
  return { requests, files, unexpectedWrites, errors };
}

for (const mode of ["vector2d", "2d", "3d", "geographic"]) {
  test("spatial captures in " + mode + " respect the scene and open the exact group in the same interval", async ({ page }) => {
    if (mode === "vector2d") await page.setViewportSize({ width: 390, height: 780 });
    const { requests, files, errors, unexpectedWrites } = await scene(page, mode);
    const marker = page.locator(".spatialCaptureMarker");
    await expect(marker).toHaveCount(1);
    await expect(marker).toHaveAccessibleName("Detection position · 2 captures · 2 locations");
    await expect(marker.locator("img")).toHaveJSProperty("naturalWidth", 72);
    const thumbnail = marker.locator(".spatialMiniature img");
    await expect(thumbnail).toHaveCSS("object-fit", "contain");
    expect(await thumbnail.evaluate(image => {
      const bounds = image.closest(".spatialThumbnail").getBoundingClientRect();
      const rect = image.getBoundingClientRect();
      return rect.top >= bounds.top && rect.bottom <= bounds.bottom && rect.width <= bounds.width;
    })).toBe(true);
    expect(files).toHaveLength(1);
    expect(await marker.evaluate(button => getComputedStyle(button).borderTopColor)).not.toBe("rgb(255, 255, 255)");
    if (mode === "geographic") {
      // A canvas with pointer-events:none may hide an otherwise clickable marker.
      expect(await marker.evaluate(button => {
        const z = Number(getComputedStyle(button.closest(".spatialCaptures")).zIndex);
        return [...document.querySelectorAll(".geographicCompositionLayer")].every(layer =>
          z > (Number(getComputedStyle(layer).zIndex) || 0) && z > (Number(getComputedStyle(layer.querySelector("canvas")).zIndex) || 0));
      })).toBe(true);
    }
    if (mode === "2d") {
      await marker.hover();
      const preview = marker.locator(".spatialPreview");
      await expect(preview).toBeInViewport({ ratio: 1 });
      await expect(preview.locator("img")).toHaveCSS("object-fit", "contain");
      await expect.poll(() => new Set(files).size).toBe(2);
    }
    await marker.click();
    await expect(page.locator(".spatialDetail .captureBrowser")).toBeVisible();
    await expect.poll(() => requests.some(query => query.get("mode") === "items")).toBeTruthy();
    const details = requests.find(query => query.get("mode") === "items");
    expect(details.getAll("group_id").sort()).toEqual(["first", "second"]);
    const current = requests.filter(query => query.get("mode") === "spatial").at(-1);
    for (const key of ["created_after", "created_before"]) expect(details.get(key)).toBe(current.get(key));
    await page.keyboard.press("Escape");
    await expect(marker).toBeFocused();
    await page.locator(".spatialActivityButton").click();
    const options = page.locator(".spatialOptions");
    await expect(options).toContainText("No unique position");
    if (mode !== "geographic") await expect(options).toContainText("Other spaces");
    await options.getByRole("checkbox", { name: "Show captures for this period" }).uncheck();
    await expect(marker).toHaveCount(0);
    await page.keyboard.press("Escape");
    expect(unexpectedWrites).toEqual([]);
    expect(errors).toEqual([]);
  });
}

test("3D keeps the same thumbnail mounted while zooming over it and only lays it out after the gesture", async ({ page }) => {
  const { errors, requests } = await scene(page, "3d");
  const layer = page.locator(".viewportRoot > .spatialCaptures");
  const marker = layer.locator(".spatialCaptureMarker");
  await expect(marker.locator("img")).toHaveJSProperty("naturalWidth", 72);
  const image = await marker.locator("img").elementHandle();
  const changes = await marker.evaluate(async button => {
    const layer = button.closest(".spatialCaptures");
    const rect = button.getBoundingClientRect();
    const visibility = [];
    const observer = new MutationObserver(() => visibility.push(getComputedStyle(layer).visibility));
    observer.observe(layer, { attributes: true, attributeFilter: ["style"] });
    try {
      const forwarded = [];
      for (let i = 0; i < 10; i++) {
        const target = i === 0 ? button : layer.parentElement.querySelector("canvas");
        forwarded.push(!target.dispatchEvent(new WheelEvent("wheel", {
          bubbles: true, cancelable: true, deltaY: -32,
          clientX: rect.left + 15, clientY: rect.top + 15,
        })));
        await new Promise(resolve => requestAnimationFrame(resolve));
      }
      return { forwarded, visibility };
    } finally { observer.disconnect(); }
  });
  expect(changes.forwarded.every(Boolean)).toBe(true);
  expect(changes.visibility).toEqual(["hidden"]);
  await expect(marker).toBeVisible();
  expect(await image.evaluate(node => node.isConnected)).toBe(true);
  await marker.click();
  await expect(page.locator(".spatialDetail .captureBrowser")).toBeVisible();
  expect(requests.filter(query => query.get("mode") === "spatial")).toHaveLength(1);
  expect(errors).toEqual([]);
});

test("dense camera placements retain confirmed and inferred totals without covering controls", () => {
  const controls = Array.from({ length: 21 }, (_, index) => ({
    left: 18 + index % 5 * 60, top: 254 + Math.floor(index / 5) * 60,
    right: 62 + index % 5 * 60, bottom: 298 + Math.floor(index / 5) * 60,
  }));
  const points = controls.map((control, index) => ({
    x: control.left + 22, y: control.top + 22, z: 0, compositionId: "home",
    origin: index % 3 === 0 ? "camera" : "probable", group: capture(String(index)),
  }));
  const labels = spatialLabels(points, point => point, 320, 584, [
    ...controls, { left: 100, top: 0, right: 308, bottom: 198 }, { left: 193, top: 529, right: 308, bottom: 573 },
  ]);
  expect(labels.filter(label => label.origin === "camera").reduce((sum, label) => sum + label.count, 0)).toBe(7);
  expect(labels.filter(label => label.origin === "probable").reduce((sum, label) => sum + label.count, 0)).toBe(14);
  for (const label of labels) {
    expect(controls.some(control => label.left < control.right && label.left + label.width > control.left &&
      label.top < control.bottom && label.top + 44 > control.top)).toBe(false);
  }
});

test.describe("spatial captures on touch devices", () => {
  test.use({ hasTouch: true, viewport: { width: 390, height: 780 } });
  test("pan from a marker, then tap and page through a cluster larger than the API limit", async ({ page }) => {
    const { requests, errors } = await scene(page, "vector2d", { locations: 71 });
    const marker = page.locator(".spatialCaptureMarker");
    await expect(marker).toHaveAccessibleName("Detection position · 71 captures · 71 locations");
    const before = await marker.boundingBox();
    await page.mouse.move(before.x + 24, before.y + 22);
    await page.mouse.down();
    await page.mouse.move(before.x + 64, before.y + 22, { steps: 8 });
    await page.mouse.up();
    await expect.poll(async () => (await marker.boundingBox()).x).toBeGreaterThan(before.x + 25);
    await expect(page.locator(".spatialDetail")).toHaveCount(0);
    await marker.tap();
    const batch = () => requests.filter(query => query.get("mode") === "items").at(-1)?.getAll("group_id");
    await expect.poll(batch).toEqual(Array.from({ length: 64 }, (_, index) => String(index)));
    await page.getByRole("button", { name: "Next locations" }).tap();
    await expect.poll(batch).toEqual(["64", "65", "66", "67", "68", "69", "70"]);
    await expect(page.getByRole("button", { name: "Next locations" })).toBeDisabled();
    expect(errors).toEqual([]);
  });
});

test("a denied request clears positions, offers retry and never loads original files", async ({ page }) => {
  let denied = true;
  const { files, errors } = await scene(page, "2d", { denied: () => denied });
  await page.locator(".spatialActivityButton").click();
  await expect(page.locator(".spatialOptions [role=alert]")).toContainText("Could not load");
  expect(files).toEqual([]);
  denied = false;
  await page.locator(".spatialOptions").getByRole("button", { name: "Retry" }).click();
  await expect(page.locator(".spatialCaptureMarker")).toHaveCount(1);
  denied = true;
  await page.locator(".spatialOptions").getByRole("checkbox", { name: "Include probable camera origins" }).check();
  await expect(page.locator(".spatialOptions [role=alert]")).toBeVisible();
  await expect(page.locator(".spatialCaptureMarker")).toHaveCount(0);
  expect(errors).toEqual([]);
});

for (const mode of ["vector2d", "2d", "3d", "geographic"]) {
  test("selecting a notification isolates " + mode + " and its gallery, then restores the previous period", async ({ page }) => {
    const focus = deferred();
    const { requests, errors, files } = await scene(page, mode, { focus });
    const marker = page.locator(".spatialCaptureMarker");
    const requestFor = (mode, id) => requests.find(query => query.get("notification_id") === id && query.get("mode") === mode);
    await expect(marker).toHaveAccessibleName(/2 captures/);
    expect(requestFor("spatial", null).has("created_after")).toBe(true);
    try {
      await page.locator(".notificationCard", { hasText: "Notice earlier" }).click();
      await expect.poll(() => Boolean(requestFor("spatial", "earlier"))).toBe(true);
      await expect(marker).toHaveCount(0);
      await page.locator(".notificationCard", { hasText: "Notice latest" }).click();
      await expect(marker).toHaveAccessibleName(/1 capture · Camera latest/);
    } finally {
      focus.resolve();
    }
    await expect(marker.locator("img")).toHaveAttribute("src", /latest\.jpg/);
    await marker.click();
    await expect(page.locator(".spatialDetail .captureBrowser img").first()).toHaveAttribute("src", /latest\.jpg/);
    const details = requestFor("items", "latest");
    expect(details.getAll("group_id")).toEqual(["first"]);
    for (const query of [requestFor("spatial", "earlier"), requestFor("spatial", "latest"), details]) {
      expect(query.has("created_after")).toBe(false);
      expect(query.has("created_before")).toBe(false);
    }
    await page.keyboard.press("Escape");
    await expect(marker).toHaveAccessibleName(/1 capture · Camera latest/);
    expect(files).not.toContain("/files/test/earlier.jpg");
    await page.getByRole("button", { name: "Clear selection", exact: true }).first().click();
    await expect(marker).toHaveAccessibleName(/2 captures/);
    const restored = requests.filter(query => query.get("mode") === "spatial").at(-1);
    expect(restored.has("notification_id")).toBe(false);
    expect(Number(restored.get("created_before")) - Number(restored.get("created_after"))).toBeCloseTo(3600);
    expect(errors).toEqual([]);
  });
}

test("the map keeps evidence above another floor without joining an isolated location to its route", async ({ page }, info) => {
  const { errors, unexpectedWrites } = await scene(page, "geographic", { focus: deferred(), otherFloor: true });
  await page.locator(".notificationCard", { hasText: "Notice latest" }).click();
  const floor = page.locator('.geographicCompositionLayer[data-composition-id="other"]');
  await expect(floor.locator(".notification2dTrail polyline")).toHaveCount(1);
  await expect(floor.locator(".notification2dTrail circle")).toHaveCount(1);
  await expect(floor.locator(".geographicNotificationTarget")).toBeInViewport();
  await expect(page.locator(".geographicCompositionLayer.isSelected .notification2dTrail")).toHaveCount(0);
  await expect(page.locator(".spatialCaptureMarker")).toHaveAccessibleName(/Camera latest/);
  expect(await floor.evaluate(element => {
    const z = target => Number(getComputedStyle(target).zIndex);
    const highestCanvas = z(document.querySelector(".geographicCompositionLayer.isSelected canvas"));
    return [".notification2dTrail", ".geographicPinPosition", ".geographicNotificationTarget"]
      .every(selector => z(element.querySelector(selector)) > highestCanvas);
  })).toBe(true);
  await page.screenshot({ path: info.outputPath("other-floor.png") });
  expect(unexpectedWrites).toEqual([]);
  expect(errors).toEqual([]);
});

test("a single linked capture opens its alert directly and the focused badge still opens the photo", async ({ page }) => {
  const { requests, errors } = await scene(page, "vector2d", { focus: deferred(), direct: true });
  const marker = page.locator(".spatialCaptureMarker");
  await marker.click();
  await expect(page.locator(".notificationDetailsModalPanel")).toBeVisible();
  expect(requests.some(query => query.get("mode") === "items")).toBe(false);
  await page.keyboard.press("Escape");
  await expect(marker).toHaveAccessibleName(/1 capture · Camera latest/);
  await marker.click();
  await expect(page.locator(".spatialDetail .captureBrowser img").first()).toHaveAttribute("src", /latest\.jpg/);
  expect(errors).toEqual([]);
});

test("a selected capture stays accessible from the layer menu when controls leave no room for its badge", async ({ page }) => {
  const { errors } = await scene(page, "vector2d", { focus: deferred() });
  await page.locator(".notificationCard", { hasText: "Notice latest" }).click();
  await expect(page.locator(".spatialCaptureMarker")).toHaveCount(1);
  // Occupy the whole scene while leaving the toolbar available.
  await page.addStyleTag({ content: ".viewportRecenter { inset: 0; width: 100%; max-width: none; height: 100%; }" });
  await expect(page.locator(".spatialCaptureMarker")).toHaveCount(0);
  await page.getByRole("button", { name: "Captures on the scene · 1 capture" }).click();
  await page.locator(".spatialOptions").getByRole("button", { name: /Detection position/ }).click();
  await expect(page.locator(".spatialDetail .captureBrowser img").first()).toHaveAttribute("src", /latest\.jpg/);
  expect(errors).toEqual([]);
});

test("an activity without telemetry still offers its sequence in the layer menu", async ({ page }) => {
  const { errors } = await scene(page, "vector2d", { focus: deferred(), sequence: true });
  await page.locator(".notificationCard", { hasText: "Notice latest" }).click();
  await page.locator(".spatialActivityButton").click();
  await page.locator(".spatialOptions").getByRole("button", { name: "View activity images" }).click();
  await expect(page.locator(".activityPlaybackDock .activitySequence img")).toBeVisible();
  await expect(page.locator(".spatialOptions")).toHaveCount(0);
  expect(errors).toEqual([]);
});

test("notification matching follows the layer into its gallery and yields to a single notification", async ({ page }) => {
  const { requests, errors } = await scene(page, "vector2d", { focus: deferred() });
  const marker = page.locator(".spatialCaptureMarker");
  await expect(marker).toHaveCount(1);
  const last = mode => requests.filter(query => query.get("mode") === mode).at(-1);
  expect(last("spatial").has("match_notifications")).toBe(false);
  await page.locator(".spatialActivityButton").click();
  await page.locator(".spatialOptions").getByRole("checkbox", { name: /matching the notification filters/ }).check();
  await expect.poll(() => last("spatial")?.get("match_notifications")).toBe("true");
  await page.keyboard.press("Escape");
  await marker.click();
  await expect.poll(() => last("items")?.get("match_notifications")).toBe("true");
  await page.keyboard.press("Escape");
  await page.locator(".notificationCard", { hasText: "Notice latest" }).click();
  await expect(page.locator(".spatialActivityButton")).toHaveAccessibleName(/1 capture/);
  expect(last("spatial").get("notification_id")).toBe("latest");
  expect(last("spatial").has("match_notifications")).toBe(false);
  await page.getByRole("button", { name: "Clear selection", exact: true }).first().click();
  await expect.poll(() => last("spatial")?.get("match_notifications")).toBe("true");
  expect(errors).toEqual([]);
});

test("temporary notification focus keeps inferred locations and restores a paged period", async ({ page }) => {
  const { requests, errors } = await scene(page, "vector2d", { locations: 205, focus: deferred() });
  const marker = page.locator(".spatialCaptureMarker");
  const options = page.locator(".spatialOptions");
  await page.locator(".spatialActivityButton").click();
  await options.getByRole("checkbox", { name: "Include probable camera origins" }).check();
  await options.getByRole("button", { name: "Load more locations" }).click();
  await expect(marker).toHaveAccessibleName(/205 captures/);
  await page.keyboard.press("Escape");
  await page.locator(".notificationCard", { hasText: "Notice latest" }).click();
  await expect(marker).toHaveAccessibleName(/1 capture · Camera latest/);
  await marker.click();
  await expect(page.locator(".spatialDetail .captureBrowser img").first()).toHaveAttribute("src", /latest\.jpg/);
  await page.keyboard.press("Escape");
  await page.getByRole("button", { name: "Clear selection", exact: true }).first().click();
  await expect(marker).toHaveAccessibleName(/205 captures/);
  const focused = requests.filter(query => query.get("notification_id") === "latest");
  expect(focused.some(query => query.get("mode") === "items")).toBe(true);
  expect(focused.every(query => query.get("include_inferred") === "true" && !query.has("created_after"))).toBe(true);
  expect(errors).toEqual([]);
});
