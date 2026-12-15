import { useEffect, useRef, useState } from "react";
import { fetchExtensions } from "../util/api";
import type { ExtensionRegistry, ExtensionServices } from "../util/extensionRegistry";
import { i18n } from "../util/i18n";
import { loadRemoteActivate, RemoteTransportError, sharedLoad } from "../util/moduleFederation";
import { markToposyncPerformance } from "../util/performance";
import type { StreamingAvailability } from "./streams/StreamingAvailability";

type Extension = {
  id: string;
  name: string;
  frontend: { kind: string; remote_entry_url: string; scope: string; module: string };
};
type Catalog = { extensions: Extension[]; streams: boolean; invalid: boolean };
type Issue = { kind: "transport" | "catalog" | "denied" | "invalid" | "restart"; name?: string };
const catalogKey = Symbol("catalog");
type IssueKey = string | typeof catalogKey;

const isText = (value: unknown): value is string => typeof value === "string" && value.trim() !== "";

export async function readCatalog(signal: AbortSignal): Promise<Catalog> {
  const records: unknown[] = await fetchExtensions(signal);
  if (!Array.isArray(records)) throw new Error("invalid_catalog");
  const extensions: Extension[] = [];
  const ids = new Set<string>();
  let streams = false;
  let invalid = false;
  for (const record of records) {
    const item = record as Partial<Extension> & { api_prefixes?: string[] };
    if (!isText(item?.id) || ids.has(item.id)) {
      invalid = true;
      continue;
    }
    ids.add(item.id);
    if (Array.isArray(item.api_prefixes) && item.api_prefixes.includes("/api/streams")) streams = true;
    const frontend = item.frontend;
    if (!frontend || frontend.kind !== "module-federation") continue;
    if (!isText(frontend.remote_entry_url) || !isText(frontend.scope) || !isText(frontend.module)) {
      invalid = true;
      continue;
    }
    extensions.push({ id: item.id, name: isText(item.name) ? item.name : item.id, frontend });
  }
  return { extensions, streams, invalid };
}

function scheduleIdle(callback: () => void): () => void {
  if (typeof window.requestIdleCallback === "function") {
    const handle = window.requestIdleCallback(callback, { timeout: 1800 });
    return () => window.cancelIdleCallback?.(handle);
  }
  const handle = window.setTimeout(callback, 120);
  return () => window.clearTimeout(handle);
}

async function bounded<T>(lifetime: AbortSignal, run: (signal: AbortSignal) => Promise<T>): Promise<T> {
  const controller = new AbortController();
  const abort = () => controller.abort();
  if (lifetime.aborted) throw new Error("host_disconnected");
  lifetime.addEventListener("abort", abort, { once: true });
  const timer = window.setTimeout(abort, 30000);
  try {
    return await Promise.race([
      run(controller.signal),
      new Promise<never>((_, reject) => {
        controller.signal.addEventListener("abort", () => reject(new Error("activation_cancelled")), { once: true });
      }),
    ]);
  } finally {
    window.clearTimeout(timer);
    lifetime.removeEventListener("abort", abort);
  }
}

function retryable(issue: Issue) {
  return issue.kind === "transport" || issue.kind === "catalog";
}

export function useExtensionActivation(
  registry: ExtensionRegistry, services: ExtensionServices, ready: boolean, criticalIds: string[],
) {
  const [criticalExtensionsLoaded, setCriticalExtensionsLoaded] = useState(false);
  const [allExtensionsLoaded, setAllExtensionsLoaded] = useState(false);
  const [streamingAvailability, setStreamingAvailability] = useState<StreamingAvailability>("loading");
  const [catalog] = useState(() => new Map<symbol, Promise<Catalog>>());
  const [activations] = useState(() => new Map<string, Promise<void>>());
  const [issues, setIssues] = useState(new Map<IssueKey, Issue>());
  const failures = useRef(new Map<IssueKey, Issue>());
  const [retrying, setRetrying] = useState(false);
  const [retryVersion, setRetryVersion] = useState(0);
  const [recovered, setRecovered] = useState(false);
  const lifetime = useRef(new AbortController());

  useEffect(() => {
    const controller = lifetime.current = new AbortController();
    return () => controller.abort();
  }, []);

  const criticalKey = criticalIds.join("|");
  useEffect(() => {
    if (!ready) return;
    const signal = lifetime.current.signal;
    let cancelled = false;
    let cancelIdle: (() => void) | undefined;

    function record(key: IssueKey, issue: Issue) {
      if (signal.aborted || failures.current.has(key)) return;
      failures.current.set(key, issue);
      setRecovered(false);
      setIssues(new Map(failures.current));
    }

    function activate(extension: Extension): Promise<void> {
      const { id, name, frontend } = extension;
      if (failures.current.has(id)) return Promise.resolve();
      return sharedLoad(activations, id, () => bounded(signal, async attempt => {
        const activate = await loadRemoteActivate(frontend.remote_entry_url, frontend.scope, frontend.module);
        if (attempt.aborted) return;
        try {
          await registry.activate(activate, services, attempt);
        } catch {
          // Extension code may already have made changes outside the host's registry.
          throw new Error("activation_failed");
        }
      })).catch(error => {
        // Only a failed download is known to precede execution of extension code.
        record(id, { name, kind: error instanceof RemoteTransportError ? "transport" : "restart" });
      });
    }

    function finish() {
      if (cancelled) return;
      setAllExtensionsLoaded(true);
      setRetrying(false);
      setIssues(new Map(failures.current));
      if (retrying) setRecovered(failures.current.size === 0);
    }

    async function load() {
      let data: Catalog;
      try {
        if (failures.current.has(catalogKey) && !catalog.has(catalogKey)) return;
        data = await sharedLoad(catalog, catalogKey, () => bounded(signal, readCatalog));
      } catch (error) {
        if (cancelled) return;
        const status = (error as { status?: number })?.status;
        record(catalogKey, { kind: status === 401 || status === 403 ? "denied" : "catalog" });
        // Access to streaming is independent of access to the extension catalog.
        setStreamingAvailability("unknown");
        setCriticalExtensionsLoaded(true);
        finish();
        return;
      }
      if (cancelled) return;
      if (data.invalid) record(catalogKey, { kind: "invalid" });
      setStreamingAvailability(data.streams ? "available" : "unavailable");
      const ids = new Set(criticalIds);
      const critical = data.extensions.filter(item => ids.has(item.id));
      const deferred = data.extensions.filter(item => !ids.has(item.id));
      const total = data.extensions.length;
      await Promise.all(critical.map(activate));
      if (cancelled) return;
      markToposyncPerformance("critical-extensions-loaded", { critical: critical.length, total });
      setCriticalExtensionsLoaded(true);
      const remaining = async () => {
        await Promise.all(deferred.map(activate));
        if (cancelled) return;
        markToposyncPerformance("all-extensions-loaded", { total });
        finish();
      };
      if (retrying) await remaining();
      else cancelIdle = scheduleIdle(() => void remaining());
    }

    void load();
    return () => {
      cancelled = true;
      cancelIdle?.();
    };
  }, [activations, catalog, criticalKey, ready, registry, retryVersion, services]);

  function retry() {
    if (retrying) return;
    for (const [key, issue] of failures.current) {
      if (retryable(issue)) failures.current.delete(key);
    }
    setRetrying(true);
    setRetryVersion(value => value + 1);
  }

  const extensionActivationDiagnostics: Record<string, string> = Object.create(null);
  for (const [key, issue] of issues) {
    if (typeof key === "string") extensionActivationDiagnostics[key] = i18n.t("core.extensions." + issue.kind);
  }
  return {
    criticalExtensionsLoaded, allExtensionsLoaded, streamingAvailability, extensionActivationDiagnostics,
    notice: {
      issues: [...issues.values()], canRetry: [...issues.values()].some(retryable),
      retrying, recovered, retry, dismiss: () => setRecovered(false),
    },
  };
}
