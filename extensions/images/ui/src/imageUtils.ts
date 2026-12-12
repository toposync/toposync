export function filenameStem(filename: string): string {
  const base = filename.replace(/^.*[\\/]/, "");
  const idx = base.lastIndexOf(".");
  if (idx <= 0) return base;
  return base.slice(0, idx);
}

export function isImageFile(file: File): boolean {
  if (file.type && file.type.startsWith("image/")) return true;
  const name = file.name.toLowerCase();
  return (
    name.endsWith(".png") ||
    name.endsWith(".jpg") ||
    name.endsWith(".jpeg") ||
    name.endsWith(".webp") ||
    name.endsWith(".gif") ||
    name.endsWith(".bmp") ||
    name.endsWith(".svg")
  );
}

export async function readImageDimensions(file: File, signal?: AbortSignal): Promise<{ width: number; height: number } | null> {
  if (signal?.aborted) return null;
  const url = URL.createObjectURL(file);
  const img = new Image();
  const cancel = () => img.removeAttribute("src");
  signal?.addEventListener("abort", cancel, { once: true });
  try {
    img.decoding = "async";
    img.src = url;
    await img.decode();
    return { width: img.naturalWidth, height: img.naturalHeight };
  } catch {
    return null;
  } finally {
    signal?.removeEventListener("abort", cancel);
    URL.revokeObjectURL(url);
  }
}

