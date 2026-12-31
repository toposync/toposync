declare const require: any;

import type { CompositionElement, ElementType } from "@toposync/plugin-api";

import { renderSnapshot } from "./prepareCapture";
import { InflightRenders } from "./inflight";
import {
  buildMain2DSignatureElements,
  clusterMain2DMarkers,
  computeFitTransform,
  computeMain2DBounds,
  computeMain2DVectorViewBox,
  fitMain2DArea,
  preserveMain2DCenter,
  stableStringify,
} from "./shared";
import { computeMain2DEffectDeltaCrop, type Main2DEffectPixelBuffer } from "./effectDelta";

const test: (name: string, fn: () => void | Promise<void>) => void = require("node:test").test;
const assert: any = require("node:assert/strict");

function element(id: string, type: string, x: number, z: number, props: Record<string, unknown> = {}): CompositionElement {
  return {
    id,
    type,
    name: id,
    position: { x, y: 0, z },
    rotation: { x: 0, y: 0, z: 0 },
    props,
  };
}

function buffer(width: number, height: number, pixels?: Array<[number, number, number, number]>): Main2DEffectPixelBuffer {
  const data = new Uint8ClampedArray(width * height * 4);
  pixels?.forEach((pixel, index) => {
    data.set(pixel, index * 4);
  });
  return { width, height, data };
}

function compositeSourceOver(base: number, overlay: number, alpha: number): number {
  const a = alpha / 255;
  return overlay * a + base * (1 - a);
}

function compositeScreen(base: number, overlay: number, alpha: number): number {
  const a = alpha / 255;
  return base + (255 - base) * (overlay / 255) * a;
}

test("stableStringify keeps signatures stable regardless of object key order", () => {
  const left = stableStringify({ b: 2, a: { d: 4, c: 3 } });
  const right = stableStringify({ a: { c: 3, d: 4 }, b: 2 });
  assert.equal(left, right);
});

test("computeMain2DBounds uses vector contracts and falls back for unknown extensions", () => {
  const customType: ElementType = {
    type: "custom",
    name: "Custom",
    getMain2DBounds: () => ({ minX: -2, maxX: -1, minZ: 3, maxZ: 4 }),
  };
  const bounds = computeMain2DBounds(
    [element("a", "custom", 20, 20), element("b", "fallback", 8, 9)],
    { custom: customType },
  );

  assert.deepEqual(bounds, { minX: -2, maxX: 8.35, minZ: 3, maxZ: 9.35 });
});

test("clusterMain2DMarkers clusters by screen distance after transform", () => {
  const entries = clusterMain2DMarkers({
    markers: [
      { id: "a", elementId: "a", title: "A", x: 0, z: 0, stageX: 10, stageY: 10 },
      { id: "b", elementId: "b", title: "B", x: 0, z: 0, stageX: 16, stageY: 14 },
      { id: "c", elementId: "c", title: "C", x: 0, z: 0, stageX: 80, stageY: 80 },
    ],
    transform: { scale: 2, x: 5, y: 7 },
    thresholdPx: 16,
    clusterTitle: (count) => `${count} items`,
  });

  const cluster = entries.find((entry) => entry.kind === "cluster");
  const singles = entries.filter((entry) => entry.kind === "single");
  assert.equal(cluster?.kind, "cluster");
  assert.deepEqual(cluster?.markers.map((marker) => marker.id), ["a", "b"]);
  assert.equal(singles.length, 1);
  assert.equal(singles[0].id, "c");
});

test("computeMain2DVectorViewBox maps the pan zoom transform back to world coordinates", () => {
  const viewBox = computeMain2DVectorViewBox({
    bounds: { minX: 0, maxX: 10, minZ: 0, maxZ: 20 },
    stageWidth: 1000,
    stageHeight: 2000,
    viewportWidth: 500,
    viewportHeight: 500,
    transform: { scale: 2, x: -100, y: 50 },
  });

  assert.deepEqual(viewBox, { minX: 0.5, maxX: 3, minZ: -0.25, maxZ: 2.25 });
});

test("computeFitTransform remains finite for hidden containers", () => {
  const transform = computeFitTransform(0, 0, 1000, 1000);
  assert.equal(Number.isFinite(transform.scale), true);
  assert.equal(Number.isFinite(transform.x), true);
  assert.equal(Number.isFinite(transform.y), true);
  assert.equal(transform.scale > 0, true);
});

test("buildMain2DSignatureElements sorts elements by id", () => {
  const signature = buildMain2DSignatureElements([element("z", "box", 0, 0), element("a", "box", 1, 1)]);
  assert.deepEqual(
    signature.map((entry: any) => entry.id),
    ["a", "z"],
  );
});

test("computeMain2DEffectDeltaCrop returns a source-over positive delta crop", () => {
  const base = buffer(3, 3, Array.from({ length: 9 }, () => [10, 10, 10, 255]));
  const active = buffer(3, 3, Array.from({ length: 9 }, () => [10, 10, 10, 255]));
  active.data.set([90, 30, 10, 255], 4 * 4);

  const delta = computeMain2DEffectDeltaCrop(base, active);
  const idx = 4 * 4;
  assert.deepEqual(delta?.crop, { x: 0, y: 0, width: 3, height: 3 });
  assert.ok((delta?.data[idx + 3] ?? 0) > 0);
  assert.ok(Math.abs(compositeSourceOver(10, delta?.data[idx] ?? 0, delta?.data[idx + 3] ?? 0) - 90) <= 1);
  assert.ok(Math.abs(compositeSourceOver(10, delta?.data[idx + 1] ?? 0, delta?.data[idx + 3] ?? 0) - 30) <= 1);
  assert.ok(Math.abs(compositeSourceOver(10, delta?.data[idx + 2] ?? 0, delta?.data[idx + 3] ?? 0) - 10) <= 1);
});

test("computeMain2DEffectDeltaCrop can encode light deltas for screen blending without dark channels", () => {
  const base = buffer(1, 1, [[80, 90, 100, 255]]);
  const active = buffer(1, 1, [[120, 105, 90, 255]]);

  const delta = computeMain2DEffectDeltaCrop(base, active, { blendMode: "screen" });
  assert.deepEqual(delta?.crop, { x: 0, y: 0, width: 1, height: 1 });
  assert.ok((delta?.data[3] ?? 0) > 0);
  assert.equal(delta?.data[2], 0);
  assert.ok(Math.abs(compositeScreen(80, delta?.data[0] ?? 0, delta?.data[3] ?? 0) - 120) <= 1);
  assert.ok(Math.abs(compositeScreen(90, delta?.data[1] ?? 0, delta?.data[3] ?? 0) - 105) <= 1);
  assert.ok(Math.abs(compositeScreen(100, delta?.data[2] ?? 0, delta?.data[3] ?? 0) - 100) <= 1);
});

test("computeMain2DEffectDeltaCrop returns null when nothing changed", () => {
  const base = buffer(2, 2, Array.from({ length: 4 }, () => [10, 10, 10, 255]));
  const active = buffer(2, 2, Array.from({ length: 4 }, () => [10, 10, 10, 255]));
  assert.equal(computeMain2DEffectDeltaCrop(base, active), null);
});

test("computeMain2DEffectDeltaCrop respects an aborted signal", () => {
  const base = buffer(2, 2, Array.from({ length: 4 }, () => [10, 10, 10, 255]));
  const active = buffer(2, 2, Array.from({ length: 4 }, () => [20, 20, 20, 255]));
  const controller = new AbortController();
  controller.abort();

  assert.throws(
    () => computeMain2DEffectDeltaCrop(base, active, { signal: controller.signal }),
    (err: any) => err?.name === "AbortError",
  );
});

test("render cancellation is local to each subscriber and removes the abandoned generation immediately", async () => {
  const renders = new InflightRenders<number>();
  const subscribers = [new AbortController(), new AbortController()];
  const generations: { signal: AbortSignal; finish: (n: number) => void }[] = [];
  const render = (signal: AbortSignal) => new Promise<number>(finish => generations.push({ signal, finish }));
  const first = renders.run("scene", subscribers[0].signal, render);
  const second = renders.run("scene", subscribers[1].signal, render);
  assert.equal(generations.length, 1);
  subscribers[0].abort();
  await assert.rejects(first, { name: "AbortError" });
  assert.equal(generations[0].signal.aborted, false);
  subscribers[1].abort();
  const retry = renders.run("scene", undefined, render);
  await assert.rejects(second, { name: "AbortError" });
  assert.equal(generations[0].signal.aborted, true);
  assert.equal(generations.length, 2);
  generations[0].finish(1);
  await new Promise(resolve => setTimeout(resolve, 0));
  const joined = renders.run("scene", undefined, render);
  assert.equal(generations.length, 2);
  generations[1].finish(2);
  assert.deepEqual(await Promise.all([retry, joined]), [2, 2]);
});

test("a rejected render does not poison a retry or start work for a cancelled subscriber", async () => {
  const renders = new InflightRenders<number>();
  const controller = new AbortController();
  controller.abort();
  let calls = 0;
  const render = async () => {
    if (++calls === 1) throw new DOMException("transport", "AbortError");
    return 42;
  };
  await assert.rejects(renders.run("scene", controller.signal, render), { name: "AbortError" });
  assert.equal(calls, 0);
  await assert.rejects(renders.run("scene", undefined, render), { message: "transport" });
  assert.equal(await renders.run("scene", undefined, render), 42);
});

test("an initial area fits in the complete stage even at large offsets and low raster resolution", () => {
  const area = { minX: 42, maxX: 48, minZ: -65, maxZ: -35 };
  const bounds = { minX: -150, maxX: 350, minZ: -150, maxZ: 150 };
  for (const resolution of [8, 96]) {
    const stage = {
      bounds, stageWidth: 500 * resolution, stageHeight: 300 * resolution,
      viewportWidth: 390, viewportHeight: 692,
    };
    const transform = fitMain2DArea(stage, area);
    const visible = computeMain2DVectorViewBox({ ...stage, transform });
    assert.ok(Math.abs(6 * resolution * transform.scale - 114.54) < 0.01);
    assert.ok(Math.abs((visible.minX + visible.maxX) / 2 - 45) < 1e-8);
    assert.ok(Math.abs((visible.minZ + visible.maxZ) / 2 + 50) < 1e-8);
    assert.ok(visible.minZ < area.minZ && visible.maxZ > area.maxZ);
  }
});

test("manual zoom keeps its center and scale across rotation and a reloaded stage", () => {
  const stage = {
    bounds: { minX: -80, maxX: 120, minZ: -40, maxZ: 60 },
    stageWidth: 2000, stageHeight: 1000, viewportWidth: 390, viewportHeight: 692,
  };
  const rotated = {
    bounds: { minX: -120, maxX: 180, minZ: -100, maxZ: 100 },
    stageWidth: 6000, stageHeight: 4000, viewportWidth: 844, viewportHeight: 240,
  };
  const transform = { x: -925, y: -543, scale: 2.5 };
  const before = computeMain2DVectorViewBox({ ...stage, transform });
  const next = preserveMain2DCenter(stage, rotated, transform);
  const after = computeMain2DVectorViewBox({ ...rotated, transform: next });
  assert.ok(Math.abs(after.minX + after.maxX - before.minX - before.maxX) < 1e-8);
  assert.ok(Math.abs(after.minZ + after.maxZ - before.minZ - before.maxZ) < 1e-8);
  assert.ok(Math.abs((before.maxX - before.minX) / stage.viewportWidth -
    (after.maxX - after.minX) / rotated.viewportWidth) < 1e-8);
});

test("snapshot ticks until assets are ready but only draws the final frame", async () => {
  const scene = {} as Parameters<typeof renderSnapshot>[1];
  const camera = {} as Parameters<typeof renderSnapshot>[2];
  const steps: string[] = [];
  const renderer = {
    compileAsync: async () => { steps.push("compile"); return scene; },
    render: () => { steps.push("render"); },
  };
  let elapsed = 0;
  await renderSnapshot(renderer, scene, camera, [{ instance: { tick: seconds => {
    steps.push("tick");
    elapsed += seconds;
  } } }], {
    warmupSeconds: 0.002, stepMs: 1, maxWaitMs: 1000,
    ready: () => elapsed >= 0.003,
  });
  assert.deepEqual(steps, ["compile", "tick", "tick", "tick", "render"]);
});

test("leaving a plan during shader preparation does not draw a stale frame", async () => {
  const scene = {} as Parameters<typeof renderSnapshot>[1];
  const camera = {} as Parameters<typeof renderSnapshot>[2];
  const controller = new AbortController();
  const renderer = {
    compileAsync: async () => { controller.abort(); return scene; },
    render: () => assert.fail("cancelled render"),
  };
  await assert.rejects(renderSnapshot(renderer, scene, camera, [], {
    warmupSeconds: 0, stepMs: 50, maxWaitMs: 5000,
  }, controller.signal), { name: "AbortError" });
});
