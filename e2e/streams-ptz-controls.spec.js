const { test, expect } = require("@playwright/test");
const { compositionFixture, deferred } = require("./fixtures/composition");

// No camera, PTZ or media request leaves the browser fixture.
async function setup(page, reply) {
  await compositionFixture(page, { renderMode: "streams" });
  await page.addInitScript(() => localStorage.setItem("toposync.notifications_open.v1", "0"));
  const views = ["first", "second"].map(id => ({
    id, name: id, camera_id: id, enabled: true, owner_kind: "camera_source",
    defaults: { thumbnail_variant_id: "main", large_variant_id: "main", ptz_variant_id: "main" },
    variants: [
      { id: "main", camera_source_id: "main", role: "main", transmission_id: id },
      { id: "sub", camera_source_id: "sub", role: "sub", transmission_id: id + "-sub" },
    ],
  }));
  const commands = [];
  await page.route("**/api/extensions", r => r.fulfill({ json: [{ id: "external.streaming", api_prefixes: ["/api/streams"] }] }));
  await page.route("**/api/streams/live-views", r => r.fulfill({ json: views }));
  await page.route("**/api/streams/engine/readiness", r => r.fulfill({ json: { enabled: true, running: true, ffmpeg_available: true } }));
  await page.route("**/api/streams/live-views/*/playback?*", r => {
    const id = new URL(r.request().url()).pathname.split("/").at(-2);
    const live = views.find(v => v.id === id);
    const variantId = new URL(r.request().url()).searchParams.get("variant_id") || "main";
    const variant = live.variants.find(v => v.id === variantId);
    return r.fulfill({ json: {
      live_view: live, variant, camera_id: id, camera_name: id, camera_source_id: variant.camera_source_id,
      transmission: { id: variant.transmission_id, camera_controls: { enabled: true } }, urls: { outputs: [] },
    } });
  });
  await page.route("**/api/streams/transmissions/*/camera/*", async r => {
    const request = r.request();
    if (request.method() === "GET") return r.fulfill({ json: { presets: [], status: {} } });
    const parts = new URL(request.url()).pathname.split("/");
    const command = parts.at(-3) + "/" + parts.at(-1);
    commands.push(command);
    const response = await reply?.(command, commands.length, request.postDataJSON());
    return r.fulfill(response ?? { json: { ok: true } });
  });
  await page.goto("/");
  const open = index => page.getByRole("button", { name: "Camera controls", exact: true }).nth(index).click();
  await open(0);
  const panel = page.getByRole("dialog", { name: "Camera controls" });
  const up = panel.getByRole("button", { name: "Up", exact: true });
  const stop = panel.getByRole("button", { name: "Stop", exact: true });
  await expect(up).toBeVisible();
  return { open, up, stop, commands, panel };
}

test("PTZ never replays a blocked press and preserves manual Stop across camera switches", async ({ page }) => {
  const pending = deferred();
  let lastAxes;
  const { up, stop, commands, open } = await setup(page, async (command, count, body) => {
    if (command === "first/stop") {
      if (count === 2) await pending.promise;
      else lastAxes = body;
    }
  });
  try {
    await up.click();
    await expect(page.getByRole("status").filter({ hasText: "Stopping camera" })).toBeVisible();
    const rect = await up.boundingBox();
    await page.mouse.click(rect.x + rect.width / 2, rect.y + rect.height / 2);
    await page.keyboard.press("ArrowUp");
    expect(commands).toEqual(["first/move", "first/stop"]);
    await stop.click();
    await page.keyboard.press("Escape");
    await open(1);
    await up.click();
    await expect.poll(() => commands.slice(-2)).toEqual(["second/move", "second/stop"]);
    await page.keyboard.press("Escape");
    const changed = page.waitForResponse(response => response.url().includes("first/playback?") && response.url().includes("variant_id=sub"));
    await page.locator(".streamsTileVariantSelect").first().selectOption("sub");
    await changed;
    await open(0);
    await expect(up).toBeDisabled();
  } finally {
    pending.resolve();
  }
  await expect(up).toBeEnabled();
  expect(lastAxes).toEqual({ pan_tilt: true, zoom: true });
  expect(commands).toEqual(["first/move", "first/stop", "second/move", "second/stop", "first/stop"]);
  await up.click();
  await expect.poll(() => commands.slice(-2)).toEqual(["first-sub/move", "first-sub/stop"]);
});

test("PTZ rejected stop requires explicit recovery and keyboard clicks are bounded", async ({ page }) => {
  const { up, stop, commands, panel } = await setup(page, (_, count) => {
    if (count === 2) return { status: 503, json: { detail: "Offline" } };
    if (count === 3) return { json: { ok: false } };
  });
  await up.press("Enter");
  await expect(panel.getByRole("alert")).toContainText("Stop unconfirmed");
  await expect(up).toBeDisabled();
  await up.press("Space");
  await up.press("ArrowUp");
  expect(commands).toEqual(["first/move", "first/stop"]);
  await stop.press("Enter");
  await expect.poll(() => commands.length).toBe(3);
  await expect(panel.getByRole("alert")).toContainText("Stop unconfirmed");
  await expect(up).toBeDisabled();
  await stop.press("Enter");
  await expect(up).toBeEnabled();
  await up.press("Space");
  await expect.poll(() => commands.length).toBe(6);
  await expect(up).toBeEnabled();
  await up.press("ArrowUp");
  await expect.poll(() => commands.length).toBe(8);
  expect(commands).toEqual(["first/move", "first/stop", "first/stop", "first/stop", "first/move", "first/stop", "first/move", "first/stop"]);
});

test("PTZ stops on pagehide and never replays a held press on return", async ({ page }) => {
  const { up, commands } = await setup(page);
  const rect = await up.boundingBox();
  await page.mouse.move(rect.x + rect.width / 2, rect.y + rect.height / 2);
  await page.mouse.down();
  await page.evaluate(() => window.dispatchEvent(new Event("pagehide")));
  await expect.poll(() => commands.at(-1)).toBe("first/stop");
  const before = commands.slice();
  expect(before[0]).toBe("first/move");
  await page.evaluate(() => window.dispatchEvent(new Event("pageshow")));
  await page.waitForTimeout(350); // Longer than a held-command repeat.
  await page.mouse.up();
  expect(commands).toEqual(before);
});
