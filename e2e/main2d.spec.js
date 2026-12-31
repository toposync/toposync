const { test, expect } = require("@playwright/test");
const { compositionFixture, deferred } = require("./fixtures/composition");

function element(id, type, props, x = 0) {
  return { id, type, name: id, position: { x, y: 0, z: 0 }, rotation: { x: 0, y: 0, z: 0 }, props };
}

test("the image view recovers a transport abort and a broken image without switching views", async ({ page }) => {
  const { composition, unexpectedWrites } = await compositionFixture(page);
  composition.elements = [element("span", "com.toposync.core.measurement.line", {
    points: [{ x: 0, z: 0 }, { x: 2, z: 0 }],
  })];
  await page.addInitScript(() => {
    const fetch = window.fetch;
    let first = true;
    window.fetch = (input, options) => {
      if (first && String(input).includes("/api/files/exists")) {
        first = false;
        return Promise.reject(new DOMException("transport", "AbortError"));
      }
      return fetch(input, options);
    };
  });
  let manifests = 0;
  await page.route("**/api/files/exists?**", route => route.fulfill({ json: { exists: true } }));
  await page.route("**/files/render2d/*_manifest.json", route => route.fulfill({ json: {
    version: 9, compositionId: composition.id, widthPx: 100, heightPx: 100, overlays: [],
    bounds: { minX: -5, maxX: 5, minZ: -5, maxZ: 5 },
    base: { url: ++manifests === 1 ? "data:image/png,broken" :
      "data:image/svg+xml,%3Csvg xmlns='http://www.w3.org/2000/svg' width='100' height='100'/%3E" },
  } }));
  await page.goto("/");
  const retry = page.locator(".main2dCenterHint").getByRole("button", { name: "Retry" });
  await expect(retry).toBeVisible();
  expect(manifests).toBe(0);
  await retry.click();
  await expect(page.locator(".main2dBase")).toHaveAttribute("src", /broken/);
  await retry.click();
  await expect(page.locator(".main2dBase")).toHaveJSProperty("naturalWidth", 100);
  await expect(page.locator(".main2dCenterHint")).toHaveCount(0);
  expect(manifests).toBe(2);
  expect(unexpectedWrites).toEqual([]);
});

test("plan shadows survive zoom and invalidation without replacing small objects", async ({ page }) => {
  const { composition, unexpectedWrites } = await compositionFixture(page, { renderMode: "vector2d" });
  await page.route("**/api/extensions", route => route.continue());
  const vertices = [{x:-2,z:-1},{x:2,z:-1},{x:2,z:1},{x:-2,z:1}];
  composition.elements = [
    element("floor", "com.toposync.structural.area", { vertices, texture: "grass", opacity: 1 }),
    element("pool", "com.toposync.structural.pool", { vertices: vertices.map(({x,z}) => ({x:x/4,z:z/3})) }),
    element("sofa", "com.toposync.models.gltf", { dir:"test", preview:"plan.svg", size:{x:0.6,y:0.8,z:1.2}, scale:1 }, -1),
    element("image", "com.toposync.images.image", { dir:"test", file:"plan.svg", width_m:0.4, depth_m:0.6, mode:"overlay", blend:"multiply" }, 1),
  ];
  await page.route("**/files/test/plan.svg", route => route.fulfill({
    contentType: "image/svg+xml",
    body: '<svg xmlns="http://www.w3.org/2000/svg" width="60" height="120"><rect x="6" y="8" width="48" height="104" fill="teal"/></svg>',
  }));
  await page.goto("/");
  const svg = page.locator(".mainVector2dSvg");
  const shadows = svg.locator(".mainVector2dShadow");
  await expect(shadows).toHaveCount(4);
  const sources = () => shadows.evaluateAll(images => images.map(image => image.href.baseVal));
  const before = await sources();
  const viewBox = await svg.getAttribute("viewBox");
  await page.mouse.move(600, 330);
  await page.mouse.wheel(0, -140);
  await expect.poll(() => svg.getAttribute("viewBox")).not.toBe(viewBox);
  await page.evaluate(() => window.dispatchEvent(new Event("toposync:invalidate")));
  const zoomed = await svg.getAttribute("viewBox");
  await page.mouse.down();
  await page.mouse.move(670, 320, { steps: 8 });
  await page.mouse.up();
  await expect.poll(() => svg.getAttribute("viewBox")).not.toBe(zoomed);
  expect(await sources()).toEqual(before);
  await expect(svg.locator("[filter]")).toHaveCount(0);
  await expect(svg.locator(".mainVector2dModel image:not(.mainVector2dShadow)")).toBeVisible();
  await expect(svg.locator(".mainVector2dImage")).toHaveCSS("mix-blend-mode", "multiply");
  expect(unexpectedWrites).toEqual([]);
});

test("overlapping lights remain separate screen layers while zooming and retrying an effect", async ({ page }) => {
  const { composition, unexpectedWrites } = await compositionFixture(page, { renderMode: "vector2d" });
  await page.route("**/api/extensions", route => route.continue());
  const colors = ["#ff8230", "#3082ff"];
  composition.elements = colors.map((color, index) => {
    const id = "light.fixture" + index;
    return element(id, "com.toposync.home_assistant.item", {
      items: [{ kind: "entity", domain: "light", id }],
      server_id: "local", primary_entity_id: id, primary_state: "off", special_view: "lamp",
      lamp_intensity: 2, lamp_color: color,
    }, index);
  });
  let sequence = 0;
  const turnLightsOn = deferred();
  await page.route("**/api/home_assistant/local/stream?**", route => route.fulfill({ status: 204 }));
  await page.route("**/api/home_assistant/local/states", async route => {
    await turnLightsOn.promise;
    return route.fulfill({
      json: Object.fromEntries(composition.elements.map(({ id }) => [id, {
        entity_id: id, state: "on", toposync: { generation: 1, sequence: ++sequence, status: "current", valid_for_ms: 1500, age_ms: 0 },
      }])),
    });
  });
  let broken = true;
  let successfulRetries = 0;
  await page.route("**/files/test/missing.png", route => route.fulfill({ status: 404 }));
  await page.route("**/api/files/exists?**", route => route.fulfill({ json: { exists: true } }));
  await page.route("**/files/render2d-effects/*_manifest.json", route => {
    if (!broken) successfulRetries++;
    const effects = composition.elements.map(({ id }, index) => ({
      id: id + ":lamp", x: index - 1, z: -1, width: 2, height: 2, blendMode: "screen",
      url: broken && index === 1 ? "/files/test/missing.png" :
        "data:image/svg+xml," + encodeURIComponent(`<svg xmlns="http://www.w3.org/2000/svg" width="20" height="20"><rect width="20" height="20" fill="${colors[index]}"/></svg>`),
    }));
    return route.fulfill({ json: { effects } });
  });
  await page.goto("/");
  try {
    await expect(page.locator(".mainVector2dSvg")).toBeVisible();
    await expect(page.locator(".mainVector2dStatus, .mainVector2dEffects")).toHaveCount(0);
  } finally {
    turnLightsOn.resolve();
  }
  const retry = page.locator(".mainVector2dStatus button");
  await expect(retry).toBeVisible();
  const svg = page.locator(".mainVector2dSvg");
  const initial = await svg.getAttribute("viewBox");
  await page.mouse.move(460, 300);
  await page.mouse.wheel(0, -150);
  await expect.poll(() => svg.getAttribute("viewBox")).not.toBe(initial);
  const zoomed = await svg.getAttribute("viewBox");
  broken = false;
  await retry.click();
  const layers = svg.locator(".mainVector2dEffects image");
  await expect(layers).toHaveCount(2);
  for (const image of await layers.all()) {
    await expect(image).toHaveAttribute("opacity", "1");
    await expect(image).toHaveCSS("mix-blend-mode", "screen");
    await expect(image).toHaveAttribute("href", /^data:image\/svg/);
  }
  await expect(retry).toHaveCount(0);
  await expect(svg).toHaveAttribute("viewBox", zoomed);
  expect(successfulRetries).toBe(1);
  expect(unexpectedWrites).toEqual([]);
});

for (const renderMode of ["2d", "vector2d"]) {
  test("pinch zooms the scene and preserves the midpoint in " + renderMode, async ({ page, browserName }) => {
    test.skip(browserName !== "chromium", "Uses two real touch contacts via DevTools");
    await page.setViewportSize({ width: 390, height: 844 });
    const { composition, unexpectedWrites } = await compositionFixture(page, { renderMode });
    composition.elements = [element("span", "com.toposync.core.measurement.line", {
      points: [{ x: -5, z: -5 }, { x: 5, z: 5 }],
    })];
    await page.route("**/api/files/exists?**", route => route.fulfill({ json: { exists: true } }));
    await page.route("**/files/render2d/*_manifest.json", route => route.fulfill({ json: {
      version: 9, compositionId: composition.id, widthPx: 100, heightPx: 100, overlays: [],
      bounds: { minX: -5, maxX: 5, minZ: -5, maxZ: 5 },
      base: { url: "data:image/svg+xml,%3Csvg xmlns='http://www.w3.org/2000/svg' width='100' height='100'/%3E" },
    } }));
    await page.goto("/");
    const stage = page.locator(renderMode === "2d" ? ".main2dStage" : ".mainVector2dSvg");
    await expect(stage).toBeVisible();
    const measure = () => stage.evaluate(node => {
      if (node instanceof SVGSVGElement) {
        const box = node.viewBox.baseVal;
        return { scale: 1 / box.width, center: (box.x + box.width / 2) / box.width };
      }
      const rect = node.getBoundingClientRect();
      return { scale: rect.width, center: (195 - rect.x) / rect.width };
    });
    const session = await page.context().newCDPSession(page);
    await session.send("Emulation.setTouchEmulationEnabled", { enabled: true, maxTouchPoints: 5 });
    const touch = (type, xs) => session.send("Input.dispatchTouchEvent", {
      type, touchPoints: xs.map((x, id) => ({ x, y: 420, id })),
    });
    const before = await measure();
    await touch("touchStart", [150, 240]);
    await touch("touchMove", [60, 330]);
    await touch("touchEnd", []);
    await expect.poll(async () => (await measure()).scale / before.scale).toBeCloseTo(3, 1);
    const after = await measure();
    expect(Math.abs(after.center - before.center * (renderMode === "2d" ? 1 : 3))).toBeLessThan(0.015);
    expect(await page.evaluate(() => visualViewport.scale)).toBe(1);
    await page.locator(".viewportRecenter").click();
    await expect.poll(async () => (await measure()).scale / before.scale).toBeCloseTo(1, 2);
    expect(unexpectedWrites).toEqual([]);
  });
}

for (const renderMode of ["2d", "vector2d"]) {
  test("the initial area, group details and a pinch on a marker do not issue commands in " + renderMode,
    async ({ page, browserName }) => {
      test.skip(browserName !== "chromium", "Uses two touch contacts via DevTools");
      await page.setViewportSize({ width: 390, height: 844 });
      const { composition, writes, unexpectedWrites } = await compositionFixture(page, { renderMode });
      const rectangle = (x, z) => [{ x, z }, { x: -x, z }, { x: -x, z: -z }, { x, z: -z }];
      const lights = ["light.first", "light.second", "light.street"];
      composition.meta = { initial_view_area_id: "yard" };
      composition.elements = [
        element("city", "com.toposync.structural.area", { vertices: rectangle(200, 120) }),
        element("yard", "com.toposync.structural.area", { vertices: rectangle(3, 15), opacity: 0 }),
        ...lights.map(id => element(id, "com.toposync.home_assistant.item", {
          items: [{ kind: "entity", domain: "light", id }],
          server_id: "local", primary_entity_id: id, special_view: "none",
        }, id === "light.street" ? 140 : 0)),
      ];
      await page.route("**/api/extensions", route => route.continue());
      await page.route("**/api/home_assistant/local/stream?**", route => route.fulfill({ status: 204 }));
      await page.route("**/api/home_assistant/local/states", route => route.fulfill({
        json: Object.fromEntries(lights.map(id => [id, {
          entity_id: id, state: "on", toposync: { generation: 1, sequence: 1, status: "current", age_ms: 0, valid_for_ms: 60000 },
        }])),
      }));
      await page.route("**/api/files/exists?**", route => route.fulfill({ json: { exists: true } }));
      await page.route("**/files/render2d/*_manifest.json", route => route.fulfill({ json: {
        version: 9, compositionId: composition.id, widthPx: 4000, heightPx: 2400, overlays: [],
        bounds: { minX: -200, maxX: 200, minZ: -120, maxZ: 120 },
        base: { url: "data:image/svg+xml,%3Csvg xmlns='http://www.w3.org/2000/svg' width='4000' height='2400'/%3E" },
      } }));
      await page.goto("/");
      const group = page.locator(".main2dMarkerCluster");
      const recenter = page.locator(".viewportRecenter");
      await expect(recenter).toHaveText("Show all");
      const stage = page.locator(renderMode === "2d" ? ".main2dStage" : ".mainVector2dSvg");
      const measure = () => stage.evaluate(node => {
        const root = node.closest(".viewportRoot").getBoundingClientRect();
        const marker = node.closest(".viewportRoot").querySelector(".main2dMarkerCluster").getBoundingClientRect();
        const pixelsPerMeter = node instanceof SVGSVGElement ? node.getScreenCTM().a : node.getBoundingClientRect().width / 400;
        return {
          pixelsPerMeter, height: root.height,
          x: marker.x + marker.width / 2 - root.x - root.width / 2,
          y: marker.y + marker.height / 2 - root.y - root.height / 2,
        };
      });
      await expect(group).toBeVisible();
      const street = page.getByRole("button", { name: /light.street/ });
      await expect(street).toHaveCount(0);
      const initial = await measure();
      expect(initial.pixelsPerMeter).toBeCloseTo(0.96 * initial.height / (30 * 1.16), 1);
      await recenter.click();
      await expect(recenter).toHaveText("Return to initial area");
      await expect(street).toBeVisible();
      expect((await measure()).pixelsPerMeter).toBeLessThan(initial.pixelsPerMeter / 10);
      await recenter.click();
      await expect(recenter).toHaveText("Show all");
      await expect(street).toHaveCount(0);
      await group.click();
      const row = page.getByRole("button", { name: /Details for light.first, Active/ });
      await row.click();
      await expect(page.getByRole("button", { name: "Toggle", exact: true })).toBeVisible();
      await page.keyboard.press("Escape");
      await expect(row).toBeFocused();
      await page.keyboard.press("Escape");
      await expect(group).toBeFocused();

      const box = await group.boundingBox();
      const x = box.x + box.width / 2, y = box.y + box.height / 2;
      const session = await page.context().newCDPSession(page);
      await session.send("Emulation.setTouchEmulationEnabled", { enabled: true, maxTouchPoints: 5 });
      const touch = (type, xs) => session.send("Input.dispatchTouchEvent", {
        type, touchPoints: xs.map((clientX, id) => ({ x: clientX, y, id })),
      });
      await touch("touchStart", [x, x + 90]);
      await touch("touchMove", [x - 90, x + 180]);
      await touch("touchEnd", []);
      await expect.poll(async () => (await measure()).pixelsPerMeter / initial.pixelsPerMeter).toBeCloseTo(3, 1);
      await expect(page.locator(".main2dClusterList")).toHaveCount(0);
      const zoomed = await measure();
      expect(Math.abs(zoomed.x + 90)).toBeLessThan(2);
      await page.setViewportSize({ width: 844, height: 390 });
      await expect.poll(async () => (await measure()).height).toBeLessThan(initial.height);
      await expect.poll(async () => Math.abs((await measure()).y - zoomed.y)).toBeLessThan(2);
      expect(Math.abs((await measure()).x - zoomed.x)).toBeLessThan(2);
      await expect(recenter).toHaveText("Return to initial area");
      expect(writes).toEqual([]);
      expect(unexpectedWrites).toEqual([]);
    });
}
