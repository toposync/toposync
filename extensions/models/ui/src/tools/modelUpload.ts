import { resolveToposyncUrl } from "@toposync/plugin-api";
import { generateModelTopDownPreview, suggestInitialScale } from "../preview/modelPreview";
import type { UploadFileResponse, Vector3 } from "../types";
import { uploadToFilesDir } from "../api/filesApi";
import { ModelImportError, nameKey, selectModelFiles } from "./modelResources";

function validDirectory(value: unknown): value is string {
  return typeof value === "string" && /^[a-zA-Z0-9][a-zA-Z0-9._-]{0,63}$/.test(value);
}

async function upload(file: Blob, filename: string, signal: AbortSignal, dir?: string) {
  signal.throwIfAborted();
  const result = await uploadToFilesDir(file, { filename, dir, signal });
  signal.throwIfAborted();
  // The glTF bytes still reference the original filenames. Never accept a silent rename.
  if (result.filename !== filename || (dir !== undefined && result.dir !== dir) ||
      !validDirectory(result.dir) || result.size_bytes !== file.size) {
    throw new ModelImportError("upload_failed");
  }
  return result;
}

export async function uploadModelPreview(
  dir: string, model: string, reserved: string[], signal: AbortSignal, orientation?: Vector3,
) {
  signal.throwIfAborted();
  const url = resolveToposyncUrl(`/files/${encodeURIComponent(dir)}/${encodeURIComponent(model)}`);
  const preview = await generateModelTopDownPreview(url, { orientation, signal });
  signal.throwIfAborted();
  const blob = await (await fetch(preview.dataUrl, { signal })).blob();
  const used = new Set([model, ...reserved].map(nameKey));
  const stem = `preview-${crypto.getRandomValues(new Uint32Array(4)).join("-")}`;
  let filename = `${stem}.png`;
  for (let index = 1; used.has(nameKey(filename)); index++) filename = `${stem}-${index}.png`;
  const saved = await upload(blob, filename, signal, dir);
  return { preview: saved.filename, size: preview.size, center: preview.center, min_y: preview.minY };
}

export async function uploadModel(
  source: File[] | UploadFileResponse, signal: AbortSignal, onProcessing: () => void,
) {
  let entry: UploadFileResponse;
  const resources: string[] = [];
  if (Array.isArray(source)) {
    const selection = await selectModelFiles(source, signal);
    entry = await upload(selection.entry, selection.entry.name, signal);
    for (const { file, filename } of selection.resources) {
      const saved = await upload(file, filename, signal, entry.dir);
      resources.push(saved.filename);
    }
  } else {
    // Local image generation produces a self-contained GLB in a fresh directory.
    entry = source;
    if (entry.filename !== "model.glb" || !validDirectory(entry.dir)) {
      throw new ModelImportError("upload_failed");
    }
  }
  signal.throwIfAborted();
  onProcessing();
  const preview = await uploadModelPreview(entry.dir, entry.filename, resources, signal);
  return { dir: entry.dir, model: entry.filename, resources, ...preview, scale: suggestInitialScale(preview.size) };
}
