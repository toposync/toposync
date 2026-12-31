import type * as THREE from "three";
import type { Element3DInstance } from "@toposync/plugin-api";
import { createAbortError, throwIfAborted } from "./inflight";

export function waitForRenderTask(milliseconds: number, signal?: AbortSignal): Promise<void> {
  throwIfAborted(signal);
  return new Promise((resolve, reject) => {
    const abort = () => {
      clearTimeout(timer);
      reject(createAbortError());
    };
    const timer = setTimeout(() => {
      signal?.removeEventListener("abort", abort);
      resolve();
    }, milliseconds);
    signal?.addEventListener("abort", abort, { once: true });
  });
}

/** Advance extension animations and wait for assets without drawing intermediate frames. */
export async function renderSnapshot(
  renderer: Pick<THREE.WebGLRenderer, "compileAsync" | "render">,
  scene: THREE.Scene,
  camera: THREE.Camera,
  instances: Array<{ instance: Pick<Element3DInstance, "tick"> }>,
  options: { warmupSeconds: number; maxWaitMs: number; stepMs: number; ready?: () => boolean },
  signal?: AbortSignal,
): Promise<void> {
  throwIfAborted(signal);
  // Both passes need their own shaders because the lights can differ.
  await renderer.compileAsync(scene, camera);
  const started = performance.now();
  const step = Math.min(0.05, options.stepMs / 1000);
  let simulated = 0;
  while (true) {
    throwIfAborted(signal);
    for (const { instance } of instances) instance.tick?.(step);
    simulated += step;
    if (simulated >= options.warmupSeconds && (!options.ready || options.ready())) break;
    if (performance.now() - started >= options.maxWaitMs) break;
    await waitForRenderTask(options.stepMs, signal);
  }
  throwIfAborted(signal);
  renderer.render(scene, camera);
  throwIfAborted(signal);
}
