import { resolveToposyncUrl } from "@toposync/plugin-api";
import type { PanoramaCoverageMask } from "./panoramaProjection";

const MAXIMUM_COVERAGE_PIXELS = 64_000_000;

/** Decode coverage as one grayscale byte per pixel; transparent pixels are uncovered. */
export function loadPanoramaCoverage(url: string, signal?: AbortSignal): Promise<PanoramaCoverageMask> {
  return new Promise((resolve, reject) => {
    if (signal?.aborted) { reject(signal.reason ?? new DOMException("The operation was aborted.", "AbortError")); return; }
    if (!url) { reject(new Error("panorama_coverage_unavailable")); return; }
    const image = new Image();
    let settled = false;
    const cleanup = () => {
      signal?.removeEventListener("abort", abort);
      image.onload = null;
      image.onerror = null;
      image.removeAttribute("src");
    };
    const fail = (error: unknown) => {
      if (settled) return;
      settled = true;
      cleanup();
      reject(error);
    };
    const abort = () => fail(signal?.reason ?? new DOMException("The operation was aborted.", "AbortError"));
    image.onload = () => {
      if (settled) return;
      let canvas: HTMLCanvasElement | null = null;
      try {
        const width = image.naturalWidth;
        const height = image.naturalHeight;
        if (!Number.isInteger(width) || !Number.isInteger(height) || width <= 0 || height <= 0 || width * height > MAXIMUM_COVERAGE_PIXELS) {
          throw new Error("panorama_coverage_dimensions_invalid");
        }
        canvas = document.createElement("canvas");
        canvas.width = width;
        canvas.height = height;
        const context = canvas.getContext("2d", { willReadFrequently: true });
        if (!context) throw new Error("panorama_coverage_canvas_unavailable");
        context.drawImage(image, 0, 0);
        const pixels = context.getImageData(0, 0, width, height).data;
        const data = new Uint8Array(width * height);
        for (let index = 0; index < data.length; index++) data[index] = pixels[index * 4 + 3] ? pixels[index * 4] : 0;
        settled = true;
        cleanup();
        resolve({ width, height, data });
      } catch (error) {
        fail(error);
      } finally {
        if (canvas) { canvas.width = 0; canvas.height = 0; }
      }
    };
    image.onerror = () => fail(new Error("panorama_coverage_unavailable"));
    signal?.addEventListener("abort", abort, { once: true });
    if (signal?.aborted) { abort(); return; }
    try { image.src = resolveToposyncUrl(url); } catch (error) { fail(error); }
  });
}
