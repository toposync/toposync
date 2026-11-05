const assert = require("node:assert/strict");
const { test } = require("node:test");
const fs = require("node:fs");
const path = require("node:path");
const vm = require("node:vm");
const typescript = require("typescript");

const compiled = typescript.transpileModule(fs.readFileSync(path.join(__dirname, "../src/elements/panoramaCoverage.ts"), "utf8"), {
  compilerOptions: { module: typescript.ModuleKind.CommonJS, target: typescript.ScriptTarget.ES2022 },
}).outputText;

// Exercise the actual loader with controlled browser decoding/canvas boundaries.
function loader(options = {}) {
  const images = [];
  const canvases = [];
  const resolvedUrls = [];
  class Image {
    constructor() { images.push(this); this.naturalWidth = 2; this.naturalHeight = 2; this.removed = []; }
    set src(url) { this.requestedUrl = url; }
    removeAttribute(attribute) { this.removed.push(attribute); }
    load(width = 2, height = 2) { this.naturalWidth = width; this.naturalHeight = height; this.onload?.(); }
  }
  const document = {
    createElement(tag) {
      assert.equal(tag, "canvas");
      const canvas = {
        width: 0, height: 0,
        getContext(kind, settings) {
          assert.equal(kind, "2d");
          assert.equal(settings.willReadFrequently, true);
          if (options.noContext) return null;
          return {
            drawImage(image, x, y) {
              assert.ok(images.includes(image));
              assert.deepEqual([x, y], [0, 0]);
              if (options.drawError) throw options.drawError;
            },
            getImageData(x, y, width, height) {
              assert.deepEqual([x, y, width, height], [0, 0, canvas.width, canvas.height]);
              if (options.readError) throw options.readError;
              return { data: options.pixels ?? new Uint8ClampedArray(width * height * 4).fill(255) };
            },
          };
        },
      };
      canvases.push(canvas);
      return canvas;
    },
  };
  const module = { exports: {} };
  vm.runInNewContext(compiled, {
    module, exports: module.exports, Image, document, Uint8Array, DOMException,
    require(name) {
      assert.equal(name, "@toposync/plugin-api");
      return { resolveToposyncUrl(url) { resolvedUrls.push(url); return `/api/hassio_ingress/test${url}`; } };
    },
  });
  return { ...module.exports, images, canvases, resolvedUrls };
}

function assertReleased(harness, image = harness.images[0]) {
  assert.equal(image.onload, null);
  assert.equal(image.onerror, null);
  assert.deepEqual(image.removed, ["src"]);
  for (const canvas of harness.canvases) assert.deepEqual([canvas.width, canvas.height], [0, 0]);
}

test("coverage preserves ingress and decodes one grayscale byte per pixel with transparent pixels uncovered", async () => {
  const harness = loader({ pixels: new Uint8ClampedArray([
    255, 255, 255, 255, 123, 123, 123, 0,
    17, 17, 17, 128, 0, 0, 0, 255,
  ]) });
  const promise = harness.loadPanoramaCoverage("/extensions/cameras/coverage.png");
  assert.deepEqual(harness.resolvedUrls, ["/extensions/cameras/coverage.png"]);
  assert.equal(harness.images[0].requestedUrl, "/api/hassio_ingress/test/extensions/cameras/coverage.png");
  harness.images[0].load();
  const mask = await promise;
  assert.deepEqual([mask.width, mask.height], [2, 2]);
  assert.ok(mask.data instanceof Uint8Array);
  assert.deepEqual(Array.from(mask.data), [255, 0, 17, 0]);
  assertReleased(harness);
});

test("an already aborted request does not start decoding or a request", async () => {
  const harness = loader();
  const controller = new AbortController();
  controller.abort();
  await assert.rejects(harness.loadPanoramaCoverage("/coverage.png", controller.signal), { name: "AbortError" });
  assert.equal(harness.images.length, 0);
  assert.equal(harness.resolvedUrls.length, 0);
});

test("abort rejects pending decoding, releases resources and ignores a late load without affecting the next URL", async () => {
  const harness = loader();
  const controller = new AbortController();
  const previous = harness.loadPanoramaCoverage("/previous.png", controller.signal);
  const previousImage = harness.images[0];
  const lateLoad = previousImage.onload;
  const current = harness.loadPanoramaCoverage("/current.png");
  controller.abort();
  await assert.rejects(previous, { name: "AbortError" });
  lateLoad();
  assert.equal(harness.canvases.length, 0, "aborted decodes must not allocate a canvas");
  assertReleased(harness, previousImage);
  harness.images[1].load();
  assert.deepEqual(Array.from((await current).data), [255, 255, 255, 255]);
  assertReleased(harness, harness.images[1]);
});

test("invalid dimensions and masks above 64 million pixels fail before canvas allocation", async () => {
  for (const [width, height] of [[0, 2], [2, 0], [-1, 2], [1.5, 2], [NaN, 2], [2, Infinity], [8001, 8000]]) {
    const harness = loader();
    const promise = harness.loadPanoramaCoverage("/coverage.png");
    harness.images[0].load(width, height);
    await assert.rejects(promise, { message: "panorama_coverage_dimensions_invalid" });
    assert.equal(harness.canvases.length, 0);
    assertReleased(harness);
  }
});

test("canvas allocation, drawing and pixel-read failures reject and release the image and canvas", async () => {
  const drawError = new Error("drawing failed");
  const readError = new DOMException("canvas is tainted", "SecurityError");
  for (const [options, expected] of [
    [{ noContext: true }, { message: "panorama_coverage_canvas_unavailable" }],
    [{ drawError }, drawError],
    [{ readError }, readError],
  ]) {
    const harness = loader(options);
    const promise = harness.loadPanoramaCoverage("/coverage.png");
    harness.images[0].load();
    await assert.rejects(promise, expected);
    assertReleased(harness);
  }
});

test("image decoding errors and empty URLs fail closed without leaving active image callbacks", async () => {
  const harness = loader();
  await assert.rejects(harness.loadPanoramaCoverage(""), { message: "panorama_coverage_unavailable" });
  assert.equal(harness.images.length, 0);
  const promise = harness.loadPanoramaCoverage("/missing.png");
  harness.images[0].onerror();
  await assert.rejects(promise, { message: "panorama_coverage_unavailable" });
  assert.equal(harness.canvases.length, 0);
  assertReleased(harness);
});
