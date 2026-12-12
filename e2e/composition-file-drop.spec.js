const { test, expect } = require("@playwright/test");
const path = require("node:path");
const { compositionFixture, deferred, otherSpace, selector } = require("./fixtures/composition");

const image = '<svg xmlns="http://www.w3.org/2000/svg" width="64" height="32"><rect width="64" height="32" fill="teal"/></svg>';
const imagesStatic = process.env.TOPOSYNC_TEST_IMAGES_STATIC ||
  path.resolve(__dirname, "../extensions/images/src/toposync_ext_images/static");

async function openEditor(page, scope) {
  const fixture = await compositionFixture(page);
  await page.route("**/api/extensions", route => route.fulfill({ json: [{
    id: "com.toposync." + scope, name: scope, version: "test",
    frontend: { kind: "module-federation", remote_entry_url: "/drop-assets/remoteEntry.js", scope, module: "./activate" },
  }] }));
  await page.goto("/");
  await expect(selector(page)).toBeVisible();
  await page.locator('button[aria-label="Edit"]').click();
  await expect(page.locator("canvas.viewportCanvas")).toBeVisible();
  return fixture;
}

async function drop(page, name) {
  await page.locator("canvas.viewportCanvas").evaluate((canvas, { image, name }) => {
    const dataTransfer = new DataTransfer();
    dataTransfer.items.add(new File([image], name, { type: "image/svg+xml" }));
    canvas.dispatchEvent(new DragEvent("drop", { dataTransfer, bubbles: true, cancelable: true }));
  }, { image, name });
}

async function switchSpaces(page, returnToOrigin = false) {
  await selector(page).click();
  await otherSpace(page).click();
  const other = page.getByRole("button", { name: "Composition: Other space", exact: true });
  await expect(other).toBeVisible();
  if (returnToOrigin) {
    await other.click();
    await page.locator(".compositionSelectButton").filter({ hasText: "Persistence fixture" }).click();
    await expect(selector(page)).toBeVisible();
  }
}

// A non-cooperative extension keeps callbacks after an await to exercise the host's own guard.
async function openWithHandlers(page) {
  await page.route("**/drop-assets/remoteEntry.js", route => route.fulfill({
    contentType: "application/javascript",
    body: `window.dropHandlers = {
      init() {},
      get: () => () => ({ activate(host) {
        window.calls = [];
        host.registerFileDropHandler({ id: "sync", handle() { window.calls.push("sync"); return false; } });
        host.registerFileDropHandler({ id: "async", async handle(context, event) {
          window.calls.push("async");
          await new Promise(resolve => { window.finishDrop = resolve; });
          if (event.files[0].name === "error.svg") throw new Error("private marker");
          if (event.files[0].name === "late.svg") {
            const result = context.createElement("com.toposync.core.measurement.line", { name: "Late" });
            context.openEditor("existing");
            window.calls.push(context.signal.aborted && result === null ? "aborted" : "stale");
          }
          return false;
        } });
        host.registerFileDropHandler({ id: "fallback", handle(context) {
          window.calls.push("fallback");
          context.createElement("com.toposync.core.measurement.line", { name: "Accepted" });
        } });
        host.registerFileDropHandler({ id: "unreachable", handle() { window.calls.push("unexpected"); } });
      } })
    };`,
  }));
  const fixture = await openEditor(page, "dropHandlers");
  await page.waitForFunction(() => window.calls !== undefined);
  return fixture;
}

test("awaits both kinds of refusal and stops on a rejection or a successful void result", async ({ page }) => {
  const fixture = await openWithHandlers(page);
  await drop(page, "error.svg");
  await expect(page.getByText("Adding file…")).toBeVisible();
  expect(await page.evaluate(() => window.calls)).toEqual(["sync", "async"]);
  await page.evaluate(() => window.finishDrop());
  await expect(page.locator(".fileDropNotice [role=alert]")).toHaveText("Could not add the file. Choose it again.");
  await expect(page.locator("body")).not.toContainText("private marker");
  expect(await page.evaluate(() => window.calls)).toEqual(["sync", "async"]);
  await drop(page, "valid.svg");
  await page.evaluate(() => window.finishDrop());
  await expect.poll(() => fixture.writes.length).toBe(1);
  expect(fixture.writes[0].elements.map(item => item.name)).toEqual(["Accepted"]);
  expect(await page.evaluate(() => window.calls)).toEqual(["sync", "async", "sync", "async", "fallback"]);
  await expect(page.locator(".fileDropNotice")).toHaveCount(0);
});

test("an old handler cannot change selection, history or elements after A to B to A", async ({ page }) => {
  const fixture = await openWithHandlers(page);
  const existing = { id: "existing", type: "com.toposync.core.measurement.line", name: "Existing",
    position: { x: 0, y: 0, z: 0 }, rotation: { x: 0, y: 0, z: 0 }, props: {} };
  fixture.composition.elements.push(existing);
  await drop(page, "late.svg");
  await expect(page.getByText("Adding file…")).toBeVisible();
  await switchSpaces(page, true);
  await page.evaluate(() => window.finishDrop());
  await expect.poll(() => page.evaluate(() => window.calls)).toEqual(["sync", "async", "aborted"]);
  await expect(page.getByRole("dialog")).toHaveCount(0);
  await expect(page.locator(".layerMainButton.isSelected")).toHaveCount(0);
  await page.locator("canvas.viewportCanvas").focus();
  await page.keyboard.press("Control+z");
  await page.waitForTimeout(600); // Beyond the 400 ms autosave window.
  expect(fixture.writes).toEqual([]);
  expect(fixture.unexpectedWrites).toEqual([]);
});

async function openWithImages(page) {
  await page.route("**/drop-assets/*", route => route.fulfill({
    path: path.join(imagesStatic, path.basename(new URL(route.request().url()).pathname)), contentType: "application/javascript",
  }));
  await page.route("**/files/fixture/map.svg", route => route.fulfill({ contentType: "image/svg+xml", body: image }));
  const fixture = await openEditor(page, "images");
  await expect(page.getByRole("button", { name: "Tracing", exact: true })).toBeVisible();
  const started = deferred();
  const release = deferred();
  let uploads = 0;
  await page.route("**/api/files/upload", async route => {
    uploads++;
    started.resolve();
    await release.promise;
    await route.fulfill({ json: { dir: "fixture", filename: "map.svg", path: "fixture/map.svg", url: "/files/fixture/map.svg", size_bytes: image.length } });
  });
  return { fixture, started, release, uploads: () => uploads };
}

test("switching spaces aborts an image upload and a fresh drop attaches the same file only once", async ({ page }) => {
  const { fixture, started, release, uploads } = await openWithImages(page);
  await drop(page, "map.svg");
  await started.promise;
  await switchSpaces(page);
  await expect(page.locator(".fileDropNotice [role=alert]")).toContainText("may have been uploaded");
  release.resolve();
  await expect(page.getByRole("dialog")).toHaveCount(0);
  expect(fixture.writes).toEqual([]);
  await drop(page, "map.svg");
  await expect(page.getByRole("dialog")).toBeVisible();
  await expect.poll(() => fixture.writes.length).toBe(1);
  expect(fixture.writes[0].id).toBe(fixture.other.id);
  expect(fixture.writes[0].elements).toHaveLength(1);
  expect(fixture.writes[0].elements[0].props).toMatchObject({ mode: "tracing", width_m: 4, depth_m: 2, file: "map.svg" });
  expect(uploads()).toBe(2);
  expect(fixture.unexpectedWrites).toEqual([]);
});

test("leaving the editor cancels the image picker upload and reports an uncertain outcome", async ({ page }) => {
  const { fixture, started, release } = await openWithImages(page);
  await page.getByRole("button", { name: "Tracing", exact: true }).click();
  const chooser = page.waitForEvent("filechooser");
  await page.locator("canvas.viewportCanvas").click();
  await (await chooser).setFiles({ name: "map.svg", mimeType: "image/svg+xml", buffer: Buffer.from(image) });
  await started.promise;
  await page.getByRole("button", { name: "Back", exact: true }).click();
  await expect(page.locator(".fileDropNotice [role=alert]")).toContainText("may have been uploaded");
  release.resolve();
  await expect(page.locator('button[aria-label="Edit"]')).toBeVisible();
  await expect(page.getByRole("dialog")).toHaveCount(0);
  expect(fixture.writes).toEqual([]);
  expect(fixture.unexpectedWrites).toEqual([]);
});

test("a confirmed upload whose response is read after A to B to A is reported without attachment or deletion", async ({ page }, info) => {
  const { fixture, release, uploads } = await openWithImages(page);
  // Simulate a response already received before abort, but not yet handed back to the extension.
  await page.evaluate(() => {
    const read = Response.prototype.json;
    Response.prototype.json = async function () {
      const value = await read.call(this);
      if (new URL(this.url).pathname === "/api/files/upload") {
        Response.prototype.json = read;
        await new Promise(resolve => { window.finishUpload = resolve; });
      }
      return value;
    };
  });
  release.resolve();
  await drop(page, "map.svg");
  await page.waitForFunction(() => typeof window.finishUpload === "function");
  await switchSpaces(page, true);
  await page.evaluate(() => window.finishUpload());
  await expect(page.locator(".fileDropNotice [role=alert]")).toContainText("The file was uploaded but was not attached");
  await expect(page.getByRole("dialog")).toHaveCount(0);
  await expect(page.locator(".layerMainButton.isSelected")).toHaveCount(0);
  await page.screenshot({ path: info.outputPath("unlinked-upload.png") });
  await page.locator(".fileDropNotice button").press("Enter");
  await expect(page.locator(".fileDropNotice")).toHaveCount(0);
  expect(uploads()).toBe(1);
  expect(fixture.writes).toEqual([]);
  expect(fixture.unexpectedWrites).toEqual([]);
});
