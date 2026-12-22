"use strict";

function normalizeBasePath(value) {
  const raw = String(value || "").trim();
  if (!raw) return "/";
  const prefixed = raw.startsWith("/") ? raw : `/${raw}`;
  return prefixed.replace(/\/+$/, "") || "/";
}

function getToposyncBasePath() {
  if (typeof window === "undefined") return "/";
  return normalizeBasePath(window.__TOPOSYNC_PUBLIC_BASE_PATH__);
}

function prefixWithBase(path) {
  const basePath = getToposyncBasePath();
  if (!path.startsWith("/")) return path;
  if (basePath === "/") return path;
  if (path === basePath || path.startsWith(`${basePath}/`)) return path;
  return `${basePath}${path}`;
}

function resolveToposyncUrl(input) {
  const value = String(input || "");
  if (!value) return value;
  if (typeof window === "undefined") return value;
  if (/^(data:|blob:|mailto:|tel:|#)/i.test(value)) return value;
  if (value.startsWith("//")) return value;
  if (/^[a-z][a-z0-9+.-]*:/i.test(value)) {
    try {
      const parsed = new URL(value, window.location.href);
      if (parsed.origin !== window.location.origin) return value;
      return prefixWithBase(`${parsed.pathname}${parsed.search}${parsed.hash}`);
    } catch {
      return value;
    }
  }
  if (value.startsWith("/")) return prefixWithBase(value);
  return value;
}

const CONFIGURATION_DIAGNOSTICS_PATH = "/api/settings/diagnostics";
const CONFIGURATION_UNAVAILABLE_EVENT = "toposync:configuration-unavailable";

function resolveToposyncWebSocketUrl(input) {
  const url = new URL(input, window.location.href);
  if (url.protocol === "ws:") url.protocol = "http:";
  if (url.protocol === "wss:") url.protocol = "https:";
  if (url.protocol !== "http:" && url.protocol !== "https:") throw new TypeError("Invalid WebSocket protocol");
  if (url.origin === window.location.origin) url.pathname = prefixWithBase(url.pathname);
  url.protocol = url.protocol === "https:" ? "wss:" : "ws:";
  return url.toString();
}

async function fetchToposync(input, init) {
  const resolved = resolveToposyncUrl(input);
  const response = await fetch(resolved, init);
  if (typeof window !== "undefined" && !response.redirected && response.status === 503 &&
      response.headers.get("X-Toposync-Configuration") === "degraded") {
    const url = new URL(resolved, window.location.href);
    if (url.origin === window.location.origin && url.pathname.startsWith(prefixWithBase("/api/")) &&
        url.pathname !== prefixWithBase(CONFIGURATION_DIAGNOSTICS_PATH)) {
      window.dispatchEvent(new Event(CONFIGURATION_UNAVAILABLE_EVENT));
    }
  }
  return response;
}

async function parseHttpError(response, fallback) {
  const defaultMessage = fallback || `HTTP ${response.status}`;
  let text;
  try {
    text = (await response.text()).trim();
  } catch (error) {
    if (error?.name === "AbortError") throw error;
    return defaultMessage;
  }
  if (!text || /^\s*</.test(text)) return defaultMessage;
  let payload;
  try {
    payload = JSON.parse(text);
  } catch {
    return text;
  }
  const detail = payload?.detail ?? payload;
  const values = Array.isArray(detail) ? detail : [detail];
  const messages = values.map(item => typeof item === "string" ? item :
    item?.message ?? item?.msg ?? item?.error);
  return messages.filter(message => typeof message === "string" && message.trim())
    .map(message => message.trim()).join(" ") || defaultMessage;
}

async function checkedResponse(input, init, fallback) {
  const response = await fetchToposync(input, init);
  if (!response.ok) {
    const error = new Error(await parseHttpError(response, fallback));
    error.status = response.status;
    throw error;
  }
  return response;
}

async function requestJson(input, init, fallback) {
  const response = await checkedResponse(input, init, fallback);
  return response.json();
}

async function requestVoid(input, init, fallback) {
  await checkedResponse(input, init, fallback);
}

function requestForm(input, form, init, fallback) {
  return requestJson(input, { ...init, method: init?.method || "POST", body: form }, fallback);
}

module.exports = {
  CONFIGURATION_DIAGNOSTICS_PATH,
  CONFIGURATION_UNAVAILABLE_EVENT,
  fetchToposync,
  getToposyncBasePath,
  parseHttpError,
  requestForm,
  requestJson,
  requestVoid,
  resolveToposyncUrl,
  resolveToposyncWebSocketUrl,
};
