import { useSyncExternalStore } from "react";

import { getToposyncBasePath, resolveToposyncUrl } from "@toposync/plugin-api";

type Listener = () => void;

const listeners = new Set<Listener>();
const historyGuards = new Set<() => boolean>();
let popstateAttached = false;
let currentPathname = snapshotPathname();
let currentSearch = snapshotSearch();
let previousPathname: string | null = null;

function emit(options?: { updatePrevious?: boolean }): void {
  const next = snapshotPathname();
  currentSearch = snapshotSearch();
  if (next !== currentPathname) {
    if (options?.updatePrevious !== false) previousPathname = currentPathname;
    currentPathname = next;
  }
  for (const listener of listeners) listener();
}

function subscribe(listener: Listener): () => void {
  listeners.add(listener);
  if (!popstateAttached && typeof window !== "undefined") {
    popstateAttached = true;
    window.addEventListener("popstate", event => {
      for (const allow of historyGuards) {
        if (!allow()) {
          event.stopImmediatePropagation();
          return;
        }
      }
      emit({ updatePrevious: true });
    });
  }
  return () => {
    listeners.delete(listener);
  };
}

/** Let a mounted screen defer a history change before the router unmounts it. */
export function guardHistory(allow: () => boolean): () => void {
  historyGuards.add(allow);
  return () => { historyGuards.delete(allow); };
}

export function snapshotPathname(): string {
  if (typeof window === "undefined") return "/";
  const pathname = window.location.pathname || "/";
  const basePath = getToposyncBasePath();
  if (basePath === "/") return pathname;
  if (pathname === basePath) return "/";
  if (pathname.startsWith(`${basePath}/`)) {
    return pathname.slice(basePath.length) || "/";
  }
  return pathname;
}

export function usePathname(): string {
  // Publish a route only once the history event passes the draft guard.
  return useSyncExternalStore(subscribe, () => currentPathname, () => "/");
}

function snapshotSearch(): string {
  return typeof window === "undefined" ? "" : window.location.search;
}

export function useSearch(): string {
  return useSyncExternalStore(subscribe, () => currentSearch, () => "");
}

export function getPreviousPathname(): string | null {
  return previousPathname;
}

export function navigate(pathname: string): void {
  const next = String(pathname || "/");
  if (typeof window === "undefined") return;
  if (snapshotPathname() + snapshotSearch() === next) return;
  window.history.pushState(null, "", resolveToposyncUrl(next));
  emit({ updatePrevious: true });
}

export function replace(pathname: string): void {
  const next = String(pathname || "/");
  if (typeof window === "undefined") return;
  if (snapshotPathname() + snapshotSearch() === next) return;
  window.history.replaceState(null, "", resolveToposyncUrl(next));
  emit({ updatePrevious: false });
}

export function collectionPath(id: string): string {
  return `/collections/${encodeURIComponent(id)}`;
}
