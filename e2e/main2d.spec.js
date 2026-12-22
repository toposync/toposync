const { test, expect } = require("@playwright/test");
const { compositionFixture } = require("./fixtures/composition");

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
  await page.route("**/api/home_assistant/local/stream?**", route => route.fulfill({ status: 204 }));
  await page.route("**/api/home_assistant/local/states", route => route.fulfill({
    json: Object.fromEntries(composition.elements.map(({ id }) => [id, {
      entity_id: id, state: "on", toposync: { generation: 1, sequence: ++sequence, status: "current", valid_for_ms: 1500, age_ms: 0 },
    }])),
  }));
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
