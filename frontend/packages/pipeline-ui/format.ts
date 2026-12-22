export const HUMANIZE_ACRONYMS: Record<string, string> = {
  id: "ID",
  fps: "FPS",
  rtsp: "RTSP",
  url: "URL",
  jpeg: "JPEG",
  png: "PNG",
  yolo: "YOLO",
  api: "API",
  ui: "UI",
  sse: "SSE",
  ts: "TS",
};

export function textConfigValue(value: unknown, fallback = ""): string {
  if (value === undefined || value === null) return fallback;
  return String(value);
}

export function humanizeIdentifier(raw: string): string {
  const normalized = String(raw || "").trim();
  if (!normalized) return "";

  const tokens = normalized
    .replace(/[.-]+/g, "_")
    .split("_")
    .map((item) => item.trim())
    .filter((item) => item.length > 0);

  return tokens
    .map((token) => {
      const lower = token.toLowerCase();
      const acronym = HUMANIZE_ACRONYMS[lower];
      if (acronym) return acronym;
      if (!lower) return token;
      return lower.charAt(0).toUpperCase() + lower.slice(1);
    })
    .join(" ");
}
