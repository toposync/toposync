import { MAXIMUM_MODEL_BYTES } from "../validation";

export class ModelImportError extends Error {
  constructor(readonly code: string) {
    super(code);
  }
}

export function modelImportErrorKey(error: unknown): string {
  return "ext.models.error." + (error instanceof ModelImportError ? error.code : "upload_failed");
}

function requireValid(condition: unknown): asserts condition {
  if (!condition) throw new ModelImportError("invalid_model");
}

export function nameKey(name: string): string {
  return name.normalize("NFC").toLowerCase();
}

// The file endpoint stores a flat directory. Never flatten a path or change a referenced name.
function validateName(name: string) {
  if (!name || name.length > 255 || name !== name.trim() || name.startsWith(".") || name.endsWith(".") ||
      /[%<>:"/\\|?*#\p{Cc}\p{Cs}]/u.test(name) || new TextEncoder().encode(name).length > 255 ||
      /^(?:con|prn|aux|nul|conin\$|conout\$|(?:com|lpt)[1-9¹²³])$/i.test(name.split(".", 1)[0].trimEnd()) || nameKey(name) === "generation.json") {
    throw new ModelImportError("unsafe_resource");
  }
}

function localName(uri: string): string {
  if (uri.length > 2 + 3 * 255) throw new ModelImportError("unsafe_resource");
  let name: string;
  try {
    name = decodeURIComponent(uri.startsWith("./") ? uri.slice(2) : uri);
  } catch {
    throw new ModelImportError("unsafe_resource");
  }
  validateName(name);
  return name;
}

function embeddedSize(uri: string, type: "buffer" | "image"): number {
  const comma = uri.indexOf(",");
  requireValid(comma > 5);
  const header = uri.slice(5, comma).toLowerCase();
  const mime = header.replace(/;base64$/, "");
  requireValid(type === "buffer" ? ["application/octet-stream", "application/gltf-buffer"].includes(mime)
    : ["image/png", "image/jpeg", "image/webp"].includes(mime));
  const body = uri.slice(comma + 1);
  requireValid(body.length > 0);
  if (header.endsWith(";base64")) {
    // Nonzero padding bits change the canonical encoding. Avoid decoding a second copy of a large buffer.
    const padding = body.endsWith("==") ? 2 : body.endsWith("=") ? 1 : 0;
    const data = body.slice(0, body.length - padding);
    requireValid(body.length % 4 === 0 && !/[^A-Za-z0-9+/]/.test(data));
    const tail = body.slice(-4);
    requireValid(btoa(atob(tail)) === tail);
    return body.length / 4 * 3 - padding;
  }
  requireValid(!/[^\x21-\x7e]|[?#]|%(?![a-fA-F0-9]{2})/.test(body));
  let size = body.length;
  for (let i = body.indexOf("%"); i !== -1; i = body.indexOf("%", i + 3)) size -= 2;
  return size;
}

// JSON.parse silently drops duplicate keys. Match the package reader by checking that
// each member separator in the valid JSON still has a corresponding decoded property.
function parseDocument(text: string) {
  let properties = 0;
  const document = JSON.parse(text, (_, value) => {
    if (typeof value === "number") requireValid(Number.isFinite(value));
    if (value && typeof value === "object" && !Array.isArray(value)) properties += Object.keys(value).length;
    return value;
  });
  let quoted = false;
  for (const [token] of text.matchAll(/\\.|"|:/g)) {
    if (token === '"') quoted = !quoted;
    if (token === ":" && !quoted) properties--;
  }
  requireValid(properties === 0);
  return document;
}

function readDocument(bytes: Uint8Array, binary: boolean) {
  let json = bytes;
  let chunk: Uint8Array | undefined;
  if (binary) {
    const view = new DataView(bytes.buffer);
    const uint32 = (offset: number) => view.getUint32(offset, true);
    requireValid(bytes.length >= 20 && bytes.length % 4 === 0 && uint32(0) === 0x46546c67 &&
      uint32(4) === 2 && uint32(8) === bytes.length && uint32(16) === 0x4e4f534a);
    const end = 20 + uint32(12);
    requireValid(end <= bytes.length && end % 4 === 0);
    json = bytes.subarray(20, end);
    if (end < bytes.length) {
      requireValid(end + 8 <= bytes.length && uint32(end + 4) === 0x004e4942 && end + 8 + uint32(end) === bytes.length);
      chunk = bytes.subarray(end + 8);
    }
  }
  try {
    const document = parseDocument(new TextDecoder("utf-8", { fatal: true, ignoreBOM: true }).decode(json));
    requireValid(document?.asset?.version === "2.0" && (document.asset.minVersion === undefined || document.asset.minVersion === "2.0"));
    return { document, chunk };
  } catch {
    throw new ModelImportError("invalid_model");
  }
}

function resourceNames(bytes: Uint8Array, binary: boolean) {
  const { document, chunk } = readDocument(bytes, binary);
  const { buffers = [], images = [], bufferViews = [] } = document;
  requireValid(Array.isArray(buffers) && Array.isArray(images) && Array.isArray(bufferViews));
  const names = new Map<string, number>();
  function add(uri: unknown, type: "buffer" | "image", minimumSize: number) {
    requireValid(typeof uri === "string");
    if (/^data:/i.test(uri)) {
      requireValid(embeddedSize(uri, type) >= minimumSize);
      return;
    }
    const name = localName(uri);
    names.set(name, Math.max(names.get(name) ?? 0, minimumSize));
    requireValid(names.size <= 4094); // The archive also needs its manifest and the model.
  }
  requireValid(!chunk || buffers.length > 0);
  for (const [index, buffer] of buffers.entries()) {
    const size = buffer?.byteLength;
    requireValid(Number.isSafeInteger(size) && size > 0 && size <= MAXIMUM_MODEL_BYTES);
    if (index === 0 && chunk) {
      requireValid(buffer.uri === undefined && chunk.length >= size && chunk.length - size < 4 &&
        chunk.subarray(size).every(byte => byte === 0));
    } else {
      add(buffer.uri, "buffer", size);
    }
  }
  for (const image of images) {
    requireValid(image && typeof image === "object");
    if (image.uri !== undefined) {
      requireValid(image.bufferView === undefined);
      add(image.uri, "image", 1);
    } else {
      const view = bufferViews[image.bufferView];
      requireValid(Number.isSafeInteger(image.bufferView) && Number.isSafeInteger(view?.buffer) &&
        ["image/png", "image/jpeg", "image/webp"].includes(image.mimeType));
      const offset = view.byteOffset === undefined ? 0 : view.byteOffset;
      requireValid(Number.isSafeInteger(offset) && offset >= 0 && Number.isSafeInteger(view.byteLength) &&
        view.byteLength > 0 && offset + view.byteLength <= buffers[view.buffer]?.byteLength);
    }
  }
  return names;
}

export async function selectModelFiles(files: File[], signal: AbortSignal) {
  signal.throwIfAborted();
  const entries = files.filter(file => /\.(glb|gltf)$/i.test(file.name));
  if (entries.length !== 1) throw new ModelImportError("pick_entry");
  const entry = entries[0];
  validateName(entry.name);
  if (entry.size > MAXIMUM_MODEL_BYTES) throw new ModelImportError("too_large");
  const bytes = new Uint8Array(await entry.arrayBuffer());
  signal.throwIfAborted();
  const required = resourceNames(bytes, /\.glb$/i.test(entry.name));
  const reserved = new Set([nameKey(entry.name)]);
  for (const name of required.keys()) {
    const key = nameKey(name);
    if (reserved.has(key)) throw new ModelImportError("ambiguous_name");
    reserved.add(key);
  }
  const selected = new Map<string, File>();
  for (const file of files) {
    const key = nameKey(file.name);
    if (!reserved.has(key)) continue;
    if (selected.has(key)) throw new ModelImportError("ambiguous_name");
    selected.set(key, file);
  }
  let size = entry.size;
  const resources = Array.from(required, ([filename, minimumSize]) => {
    const file = selected.get(nameKey(filename));
    if (!file || file.name.normalize("NFC") !== filename.normalize("NFC") || file.size < minimumSize) {
      throw new ModelImportError("missing_resource");
    }
    size += file.size;
    if (size > MAXIMUM_MODEL_BYTES) throw new ModelImportError("too_large");
    return { file, filename };
  });
  return { entry, resources };
}
