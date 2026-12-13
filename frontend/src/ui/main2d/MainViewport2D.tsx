import { LivePositionMarkers } from "../automatic/LivePositions";
import React, { useCallback, useEffect, useMemo, useRef, useState } from "react";

import type {
  CompositionElement,
  ElementType,
  Main2DMarker,
  Notification,
  NotificationRenderer,
} from "@toposync/plugin-api";

import { isAbortError } from "../../util/api";
import { i18n } from "../../util/i18n";
import { NotificationFraming, fitNotificationPoints, pinPoints } from "../notifications/notificationFraming";
import { Notification2DPinView } from "../notifications/Notification2DPinView";
import { Icon } from "../Icon";
import { Modal } from "../Modal";
import { getOrCreateMain2DRenderManifest } from "./render2dCache";
import type { Main2DRenderManifest } from "./render2dCache";
import {
  clusterMain2DMarkers,
  projectWorldToStage,
  type Main2DMarkerStage,
} from "./shared";

type Props = {
  elements: CompositionElement[];
  elementTypesById: Record<string, ElementType>;
  compositionId: string;
  onElementActivated?: (elementId: string, intent?: "click" | "dblclick" | "longpress") => void;
  activeNotification?: Notification | null;
  activeNotificationRenderer?: NotificationRenderer | null;
};

type ViewTransform = { scale: number; x: number; y: number };

function clamp(value: number, min: number, max: number): number {
  return Math.max(min, Math.min(max, value));
}

const HOME_ASSISTANT_ELEMENT_TYPE_ID = "com.toposync.home_assistant.item";
const HOME_ASSISTANT_DEFAULT_LAMP_INTENSITY = 3.0;
const HOME_ASSISTANT_MAX_LAMP_INTENSITY = 10.0;
const HOME_ASSISTANT_REST_POLL_INTERVAL_MS = 1000;
const MAIN2D_MARKER_BUTTON_SIZE_PX = 44;
const MAIN2D_MARKER_CLUSTER_THRESHOLD_PX = MAIN2D_MARKER_BUTTON_SIZE_PX * 0.92;

type HomeAssistantLiveState = { entity_id?: string; state?: string; attributes?: Record<string, unknown> };

function asRecord(value: unknown): Record<string, unknown> {
  if (value && typeof value === "object" && !Array.isArray(value)) return value as Record<string, unknown>;
  return {};
}

function stableStringify(value: unknown): string {
  const seen = new Set<unknown>();
  function inner(v: unknown): any {
    if (v === null) return null;
    const t = typeof v;
    if (t === "string" || t === "number" || t === "boolean") return v;
    if (t !== "object") return null;
    if (seen.has(v)) return null;
    seen.add(v);

    if (Array.isArray(v)) return v.map(inner);

    const rec = v as Record<string, unknown>;
    const keys = Object.keys(rec).sort((a, b) => a.localeCompare(b));
    const out: Record<string, unknown> = {};
    for (const key of keys) out[key] = inner(rec[key]);
    return out;
  }
  return JSON.stringify(inner(value));
}

function readString(value: unknown): string {
  return typeof value === "string" ? value : "";
}

function readNumber(value: unknown, fallback: number): number {
  return typeof value === "number" && Number.isFinite(value) ? value : fallback;
}

function readSpecialView(value: unknown): "none" | "lamp" | "airflow" {
  const v = readString(value).trim().toLowerCase();
  return v === "lamp" || v === "airflow" ? v : "none";
}

function readPrimaryEntityId(props: Record<string, unknown>): string {
  const configured = readString(props.primary_entity_id).trim();
  if (configured) return configured;
  const items = Array.isArray(props.items) ? props.items : [];
  if (items.length !== 1) return "";
  const item = asRecord(items[0]);
  return readString(item.kind) === "entity" ? readString(item.id).trim() : "";
}

function domainFromEntityId(entityId: string): string {
  const idx = entityId.indexOf(".");
  if (idx <= 0) return "";
  return entityId.slice(0, idx);
}

function boolStateForDomain(domain: string, rawState: string): boolean | null {
  const d = domain.toLowerCase();
  const s = rawState.trim().toLowerCase();
  if (!s || s === "unknown" || s === "unavailable") return null;

  if (d === "lock") return s === "locked";
  if (d === "cover") return s === "closed" || s === "closing";
  if (d === "climate") return s !== "off";

  return s === "on";
}

type AirflowMode = "off" | "neutral" | "cool" | "heat";

function markerKey(marker: Main2DMarker, fallbackElementId: string): string {
  return marker.id || marker.elementId || fallbackElementId;
}

function liveStateSignature(state: HomeAssistantLiveState | null | undefined): string {
  if (!state || typeof state !== "object") return "";
  return JSON.stringify({
    state: typeof state.state === "string" ? state.state : "",
    attributes: state.attributes && typeof state.attributes === "object" ? state.attributes : null,
  });
}

function climateFlowFromLiveState(
  live: HomeAssistantLiveState | null,
  fallbackStateRaw: string,
): { active: boolean; mode: AirflowMode; factor: number } {
  const state = readString(live?.state ?? fallbackStateRaw).trim().toLowerCase();
  const action = readString(live?.attributes?.hvac_action).trim().toLowerCase();

  if (!state || state === "unknown" || state === "unavailable") return { active: false, mode: "off", factor: 0 };
  if (state === "off" || action === "off") return { active: false, mode: "off", factor: 0 };

  if (action === "idle") {
    const inferredMode: AirflowMode =
      state.includes("heat") ? "heat" : state.includes("cool") || state === "dry" ? "cool" : "neutral";
    return { active: true, mode: inferredMode, factor: 0.22 };
  }

  if (action.includes("heat")) return { active: true, mode: "heat", factor: 1.0 };
  if (action.includes("cool") || action.includes("dry")) return { active: true, mode: "cool", factor: 1.0 };
  if (action.includes("fan")) return { active: true, mode: "neutral", factor: 0.75 };

  if (state.includes("heat")) return { active: true, mode: "heat", factor: 0.85 };
  if (state.includes("cool") || state === "dry") return { active: true, mode: "cool", factor: 0.85 };
  if (state === "fan_only") return { active: true, mode: "neutral", factor: 0.65 };

  return { active: true, mode: "neutral", factor: 0.75 };
}

export function MainViewport2D({
  compositionId,
  elements,
  elementTypesById,
  onElementActivated,
  activeNotification,
  activeNotificationRenderer,
}: Props): React.ReactElement {
  const { t } = i18n.useI18n();
  const containerRef = useRef<HTMLDivElement | null>(null);
  const notificationFramingRef = useRef(new NotificationFraming());
  const notificationViewportSizeRef = useRef({ width: 0, height: 0 });
  notificationFramingRef.current.select(`${compositionId}:${activeNotification?.id ?? ""}`);

  const [manifest, setManifest] = useState<Main2DRenderManifest | null>(null);
  const [loading, setLoading] = useState(true);
  const [error, setError] = useState<string | null>(null);

  const [transform, setTransform] = useState<ViewTransform>({ scale: 1, x: 0, y: 0 });
  const fitTransformRef = useRef<ViewTransform>({ scale: 1, x: 0, y: 0 });

  const isPanningRef = useRef(false);
  const lastPointerRef = useRef<{ x: number; y: number } | null>(null);
  const clickTimersRef = useRef<Map<string, number>>(new Map());
  const invalidateRafRef = useRef<number | null>(null);

  const [stateVersion, setStateVersion] = useState(0);
  const [clusterModalMarkers, setClusterModalMarkers] = useState<Main2DMarkerStage[] | null>(null);

  const renderableElements = useMemo(
    () =>
      elements.filter((element) => {
        const def = elementTypesById[element.type];
        return Boolean(def?.create3D || def?.getMain2DMarker || def?.getMain2DEffectTargets || def?.getMain2DBounds);
      }),
    [elementTypesById, elements],
  );

  const renderableElementsLayoutKey = useMemo(() => {
    const signature = renderableElements
      .map((element) => {
        const props = asRecord(element.props);
        const propsForSignature =
          element.type === HOME_ASSISTANT_ELEMENT_TYPE_ID
            ? (() => {
                const { primary_state: _ignoredPrimaryState, ...rest } = props as Record<string, unknown>;
                return rest;
              })()
            : props;
        return {
          id: element.id,
          type: element.type,
          name: element.name,
          position: element.position,
          rotation: element.rotation,
          props: propsForSignature,
        };
      })
      .sort((a, b) => a.id.localeCompare(b.id));
    return stableStringify(signature);
  }, [renderableElements]);
  const homeAssistantElements = useMemo(
    () =>
      elements.filter((element) => element.type === HOME_ASSISTANT_ELEMENT_TYPE_ID).map((element) => {
        const props = asRecord(element.props);
        const serverId = readString(props.server_id).trim();
        const entityId = readPrimaryEntityId(props);
        const specialView = readSpecialView(props.special_view);
        const fallbackState = readString(props.primary_state).trim().toLowerCase();
        const lampIntensity = readNumber(props.lamp_intensity, HOME_ASSISTANT_DEFAULT_LAMP_INTENSITY);
        const airflowIntensity = readNumber(props.airflow_intensity, 1.0);
        return {
          id: element.id,
          name: element.name,
          compositionElement: element,
          serverId,
          entityId,
          specialView,
          fallbackState,
          lampIntensity,
          airflowIntensity,
        };
      }),
    [elements],
  );

  const [homeAssistantLiveStates, setHomeAssistantLiveStates] = useState<Record<string, HomeAssistantLiveState>>({});
  const fallbackStateByEntityKeyRef = useRef<Record<string, string>>({});

  const invalidate = useCallback(() => {
    if (invalidateRafRef.current != null) return;
    invalidateRafRef.current = window.requestAnimationFrame(() => {
      invalidateRafRef.current = null;
      setStateVersion((prev) => prev + 1);
    });
  }, []);

  useEffect(() => {
    return () => {
      if (invalidateRafRef.current != null) window.cancelAnimationFrame(invalidateRafRef.current);
      invalidateRafRef.current = null;
    };
  }, []);

  useEffect(() => {
    const unsubscribers: Array<() => void> = [];
    for (const element of elements) {
      const def = elementTypesById[element.type];
      if (!def?.subscribeMain2DState) continue;
      try {
        const unsubscribe = def.subscribeMain2DState({ element, invalidate });
        if (typeof unsubscribe === "function") unsubscribers.push(unsubscribe);
      } catch (err) {
        console.warn(`[main2d:subscribeMain2DState:${element.type}]`, err);
      }
    }
    const onGlobalInvalidate = () => invalidate();
    window.addEventListener("toposync:invalidate", onGlobalInvalidate);
    return () => {
      window.removeEventListener("toposync:invalidate", onGlobalInvalidate);
      for (const unsubscribe of unsubscribers) {
        try {
          unsubscribe();
        } catch {
          // ignore
        }
      }
    };
  }, [elementTypesById, elements, invalidate]);

  const homeAssistantWatchTargets = useMemo(() => {
    const byServer = new Map<string, Set<string>>();
    for (const homeAssistantElement of homeAssistantElements) {
      if (!homeAssistantElement.serverId || !homeAssistantElement.entityId) continue;
      const set = byServer.get(homeAssistantElement.serverId) ?? new Set<string>();
      set.add(homeAssistantElement.entityId);
      byServer.set(homeAssistantElement.serverId, set);
    }
    return Array.from(byServer.entries())
      .map(([serverId, entityIds]) => ({ serverId, entityIds: Array.from(entityIds).sort() }))
      .sort((a, b) => a.serverId.localeCompare(b.serverId));
  }, [homeAssistantElements]);

  const homeAssistantWatchKey = useMemo(
    () => homeAssistantWatchTargets.map((t) => `${t.serverId}:${t.entityIds.join(",")}`).join("|"),
    [homeAssistantWatchTargets],
  );

  useEffect(() => {
    const prev = fallbackStateByEntityKeyRef.current;
    const next: Record<string, string> = {};
    const changes: Array<{ key: string; entityId: string; fallbackState: string }> = [];

    for (const homeAssistantElement of homeAssistantElements) {
      if (!homeAssistantElement.serverId || !homeAssistantElement.entityId) continue;
      const fallbackState = homeAssistantElement.fallbackState.trim().toLowerCase();
      if (!fallbackState) continue;

      const key = `${homeAssistantElement.serverId}|${homeAssistantElement.entityId}`;
      next[key] = fallbackState;

      const previousFallback = prev[key];
      if (previousFallback && previousFallback !== fallbackState) {
        changes.push({ key, entityId: homeAssistantElement.entityId, fallbackState });
      }
    }

    fallbackStateByEntityKeyRef.current = next;

    if (changes.length === 0) return;

    setHomeAssistantLiveStates((current) => {
      let changed = false;
      const merged = { ...current };

      for (const entry of changes) {
        const existing = current[entry.key];
        const existingState = readString(existing?.state).trim().toLowerCase();
        if (existingState === entry.fallbackState) continue;
        merged[entry.key] = {
          entity_id: entry.entityId,
          state: entry.fallbackState,
          attributes: existing?.attributes,
        };
        changed = true;
      }

      return changed ? merged : current;
    });
  }, [homeAssistantElements]);

  useEffect(() => {
    const sources: EventSource[] = [];
    const pollTimers: number[] = [];
    const restControllers = new Map<string, AbortController>();
    let cancelled = false;

    setHomeAssistantLiveStates({});

    const upsertSnapshot = (serverId: string, data: unknown) => {
      if (!data || typeof data !== "object") return;
      setHomeAssistantLiveStates((prev) => {
        let changed = false;
        const next = { ...prev };
        for (const [entityId, state] of Object.entries(data as Record<string, any>)) {
          if (!state || typeof state !== "object") continue;
          const key = `${serverId}|${entityId}`;
          const entry = {
            entity_id: readString((state as any).entity_id) || entityId,
            state: readString((state as any).state),
            attributes:
              (state as any).attributes && typeof (state as any).attributes === "object" ? (state as any).attributes : undefined,
          };
          if (liveStateSignature(prev[key]) === liveStateSignature(entry)) continue;
          next[key] = entry;
          changed = true;
        }
        return changed ? next : prev;
      });
    };

    async function fetchInitialStates(serverId: string, entityIds: string[]) {
      if (cancelled || entityIds.length === 0) return;
      restControllers.get(serverId)?.abort();
      const controller = new AbortController();
      restControllers.set(serverId, controller);
      try {
        const response = await fetch(`/api/home_assistant/${encodeURIComponent(serverId)}/states`, {
          method: "POST",
          headers: { "content-type": "application/json" },
          body: JSON.stringify({ entity_ids: entityIds }),
          signal: controller.signal,
        });
        if (!response.ok) return;
        const data = await response.json();
        if (cancelled || controller.signal.aborted) return;
        upsertSnapshot(serverId, data);
      } catch (err) {
        if (isAbortError(err)) return;
        // Best-effort fallback; SSE remains the primary realtime path.
      } finally {
        if (restControllers.get(serverId) === controller) restControllers.delete(serverId);
      }
    }

    for (const target of homeAssistantWatchTargets) {
      void fetchInitialStates(target.serverId, target.entityIds);
      const url = `/api/home_assistant/${encodeURIComponent(target.serverId)}/stream?entity_ids=${encodeURIComponent(target.entityIds.join(","))}`;
      const eventSource = new EventSource(url);
      sources.push(eventSource);

      const handleSnapshot = (event: Event) => {
        if (cancelled) return;
        const msg = event as MessageEvent;
        try {
          const data = JSON.parse(msg.data);
          upsertSnapshot(target.serverId, data);
        } catch {
          // ignore
        }
      };

      const handleStateChanged = (event: Event) => {
        if (cancelled) return;
        const msg = event as MessageEvent;
        try {
          const data = JSON.parse(msg.data);
          const entityId = readString((data as any)?.entity_id).trim();
          const state = (data as any)?.state;
          if (!entityId || !state || typeof state !== "object") return;

          setHomeAssistantLiveStates((prev) => {
            const key = `${target.serverId}|${entityId}`;
            const entry = {
              entity_id: readString((state as any).entity_id) || entityId,
              state: readString((state as any).state),
              attributes: (state as any).attributes && typeof (state as any).attributes === "object" ? (state as any).attributes : undefined,
            };
            if (liveStateSignature(prev[key]) === liveStateSignature(entry)) return prev;
            return { ...prev, [key]: entry };
          });
        } catch {
          // ignore
        }
      };

      eventSource.addEventListener("snapshot", handleSnapshot);
      eventSource.addEventListener("state_changed", handleStateChanged);

      pollTimers.push(window.setInterval(() => {
        void fetchInitialStates(target.serverId, target.entityIds);
      }, HOME_ASSISTANT_REST_POLL_INTERVAL_MS));
    }

    return () => {
      cancelled = true;
      for (const controller of restControllers.values()) controller.abort();
      restControllers.clear();
      for (const eventSource of sources) {
        try {
          eventSource.close();
        } catch {
          // ignore
        }
      }
      for (const timer of pollTimers) window.clearInterval(timer);
    };
  }, [homeAssistantWatchKey]);

  useEffect(() => {
    let cancelled = false;
    const controller = new AbortController();
    setLoading(true);
    setError(null);

    if (renderableElements.length === 0) {
      setManifest(null);
      setLoading(false);
      return () => {
        cancelled = true;
        controller.abort();
      };
    }

    void getOrCreateMain2DRenderManifest({ compositionId, elements: renderableElements, elementTypesById, signal: controller.signal })
      .then((m) => {
        if (cancelled) return;
        setManifest(m);
        setLoading(false);
      })
      .catch((err) => {
        if (cancelled || controller.signal.aborted || isAbortError(err)) return;
        setError(err instanceof Error ? err.message : String(err));
        setLoading(false);
      });

    return () => {
      cancelled = true;
      controller.abort();
    };
  }, [compositionId, elementTypesById, renderableElementsLayoutKey]);

  const recomputeFit = useCallback(() => {
    const container = containerRef.current;
    if (!container || !manifest) return;

    const w = container.clientWidth;
    const h = container.clientHeight;
    const scale = Math.min(w / manifest.widthPx, h / manifest.heightPx) * 0.96;
    const x = (w - manifest.widthPx * scale) / 2;
    const y = (h - manifest.heightPx * scale) / 2;
    const next = { scale, x, y };
    fitTransformRef.current = next;
    if (!notificationFramingRef.current.preserveView) setTransform(next);
  }, [manifest]);

  useEffect(() => {
    recomputeFit();
  }, [recomputeFit]);

  const handleWheel = useCallback(
    (event: React.WheelEvent) => {
      if (!manifest) return;
      event.preventDefault();
      notificationFramingRef.current.interact();

      const container = containerRef.current;
      if (!container) return;

      const rect = container.getBoundingClientRect();
      const cursorX = event.clientX - rect.left;
      const cursorY = event.clientY - rect.top;

      const zoomSpeed = event.ctrlKey ? 0.0042 : 0.0024;
      const zoomFactor = Math.exp(-event.deltaY * zoomSpeed);

      setTransform((prev) => {
        const baseMin = fitTransformRef.current.scale;
        const minScale = Math.max(0.05, baseMin * 0.5);
        const maxScale = Math.max(minScale * 1.5, baseMin * 6);

        const nextScale = clamp(prev.scale * zoomFactor, minScale, maxScale);
        const stageX = (cursorX - prev.x) / prev.scale;
        const stageY = (cursorY - prev.y) / prev.scale;
        const nextX = cursorX - stageX * nextScale;
        const nextY = cursorY - stageY * nextScale;
        return { scale: nextScale, x: nextX, y: nextY };
      });
    },
    [manifest],
  );

  const handlePointerDown = useCallback((event: React.PointerEvent) => {
    if (event.button !== 0) return;
    const container = containerRef.current;
    if (!container) return;
    isPanningRef.current = true;
    lastPointerRef.current = { x: event.clientX, y: event.clientY };
    try {
      container.setPointerCapture(event.pointerId);
    } catch {
      // ignore
    }
  }, []);

  const stopPanning = useCallback((event: React.PointerEvent) => {
    const container = containerRef.current;
    isPanningRef.current = false;
    lastPointerRef.current = null;
    if (container) {
      try {
        container.releasePointerCapture(event.pointerId);
      } catch {
        // ignore
      }
    }
  }, []);

  const handlePointerMove = useCallback((event: React.PointerEvent) => {
    if (!isPanningRef.current) return;
    notificationFramingRef.current.interact();
    const last = lastPointerRef.current;
    if (!last) return;
    const dx = event.clientX - last.x;
    const dy = event.clientY - last.y;
    lastPointerRef.current = { x: event.clientX, y: event.clientY };
    setTransform((prev) => ({ ...prev, x: prev.x + dx, y: prev.y + dy }));
  }, []);

  useEffect(() => {
    return () => {
      for (const timer of clickTimersRef.current.values()) window.clearTimeout(timer);
      clickTimersRef.current.clear();
    };
  }, []);

  const triggerClick = useCallback(
    (elementId: string) => {
      if (!onElementActivated) return;
      const prevTimer = clickTimersRef.current.get(elementId);
      if (prevTimer) window.clearTimeout(prevTimer);

      const timer = window.setTimeout(() => {
        clickTimersRef.current.delete(elementId);
        onElementActivated(elementId, "click");
      }, 180);
      clickTimersRef.current.set(elementId, timer);
    },
    [onElementActivated],
  );

  const triggerDoubleClick = useCallback(
    (elementId: string) => {
      if (!onElementActivated) return;
      const prevTimer = clickTimersRef.current.get(elementId);
      if (prevTimer) {
        window.clearTimeout(prevTimer);
        clickTimersRef.current.delete(elementId);
      }
      onElementActivated(elementId, "dblclick");
    },
    [onElementActivated],
  );

  const rawMarkers = useMemo(() => {
    const out: Array<{ elementId: string; marker: Main2DMarker }> = [];
    for (const element of elements) {
      const def = elementTypesById[element.type];
      if (!def?.getMain2DMarker) continue;
      try {
        const marker = def.getMain2DMarker({ element });
        if (marker) out.push({ elementId: element.id, marker });
      } catch (err) {
        console.warn(`[main2d:getMain2DMarker:${element.type}]`, err);
      }
    }
    return out;
  }, [elementTypesById, elements, stateVersion]);

  const markersStage = useMemo<Main2DMarkerStage[]>(() => {
    if (!manifest) return [];
    const out = rawMarkers.map(({ elementId, marker }, index) => {
      const stage = projectWorldToStage({ x: marker.x, z: marker.z }, manifest.bounds, manifest.widthPx, manifest.heightPx);
      const id = `${markerKey(marker, elementId)}:${index}`;
      return {
        ...marker,
        id,
        elementId: marker.elementId || elementId,
        stageX: stage.x,
        stageY: stage.y,
      };
    });
    out.sort((a, b) => a.title.localeCompare(b.title) || a.id.localeCompare(b.id));
    return out;
  }, [manifest, rawMarkers]);

  const markerEntries = useMemo(
    () =>
      clusterMain2DMarkers({
        markers: markersStage,
        transform,
        thresholdPx: MAIN2D_MARKER_CLUSTER_THRESHOLD_PX,
        clusterTitle: (count) => t("core.ui.main2d.cluster.tooltip", { count }, `${count} items`),
      }),
    [markersStage, t, transform],
  );

  const overlayViews = useMemo(() => {
    if (!manifest) return [];

    const out: Array<{ key: string; url: string; opacity: number }> = [];
    for (const overlay of manifest.overlays) {
      const homeAssistantElement = homeAssistantElements.find((e) => e.id === overlay.elementId) ?? null;
      if (!homeAssistantElement) continue;

      const liveKey =
        homeAssistantElement.serverId && homeAssistantElement.entityId
          ? `${homeAssistantElement.serverId}|${homeAssistantElement.entityId}`
          : "";
      const live = liveKey ? homeAssistantLiveStates[liveKey] ?? null : null;
      const fallbackState = homeAssistantElement.fallbackState;
      const stateRaw = readString(live?.state ?? fallbackState)
        .trim()
        .toLowerCase();
      const domain = homeAssistantElement.entityId ? domainFromEntityId(homeAssistantElement.entityId) : "";

      if (overlay.kind === "lamp") {
        const boolState = domain ? boolStateForDomain(domain, stateRaw) : null;
        const intensity = clamp(homeAssistantElement.lampIntensity, 0, HOME_ASSISTANT_MAX_LAMP_INTENSITY);
        const opacity = boolState === true ? clamp(0.75 * intensity, 0.2, 1.0) : 0;
        out.push({ key: `${overlay.elementId}:lamp`, url: overlay.url, opacity });
        continue;
      }

      if (overlay.kind === "airflow") {
        const flow = climateFlowFromLiveState(live, fallbackState);
        const intensity = clamp(homeAssistantElement.airflowIntensity, 0, 3);
        const baseOpacity = flow.active ? clamp(flow.factor * 0.7 * intensity, 0.1, 1.0) : 0;
        const matches = flow.mode !== "off" && overlay.mode === flow.mode;
        out.push({ key: `${overlay.elementId}:airflow:${overlay.mode}`, url: overlay.url, opacity: matches ? baseOpacity : 0 });
      }
    }

    return out;
  }, [homeAssistantElements, homeAssistantLiveStates, manifest]);

  const notificationOverlay = useMemo(() => {
    if (!activeNotification || !activeNotificationRenderer?.create2DOverlay) return null;
    try {
      return activeNotificationRenderer.create2DOverlay(
        { compositionId, elements, requestRender: invalidate },
        activeNotification,
        { openImage: () => undefined },
      );
    } catch (err) {
      console.warn(`[main2d:create2DOverlay:${activeNotificationRenderer.id}]`, err);
      return null;
    }
  }, [activeNotification, activeNotificationRenderer, compositionId, elements, invalidate]);

  useEffect(() => {
    return () => {
      notificationOverlay?.dispose?.();
    };
  }, [notificationOverlay]);

  const project = (p: { x: number; z: number }) => {
    if (!manifest) return { x: 0, y: 0 };
    const bounds = manifest.bounds;
    const spanX = Math.max(1e-6, bounds.maxX - bounds.minX);
    const spanZ = Math.max(1e-6, bounds.maxZ - bounds.minZ);
    const stageX = ((p.x - bounds.minX) / spanX) * manifest.widthPx;
    const stageY = ((p.z - bounds.minZ) / spanZ) * manifest.heightPx;
    return { x: transform.x + stageX * transform.scale, y: transform.y + stageY * transform.scale };
  };

  const notificationPin = useMemo(() => {
    if (!notificationOverlay || !manifest) return null;
    const pinData = notificationOverlay.pin();
    if (!pinData) return null;

    const head = project({ x: pinData.x, z: pinData.z });
    const trails = (pinData.trails ?? (pinData.trail ? [pinData.trail] : [])).map(segment => segment.map(project));
    return { screenX: head.x, screenY: head.y, trails, priority: pinData.priority, closed: pinData.closed, image: pinData.image, companions: pinData.companions?.map(item => { const point = project(item); return { screenX: point.x, screenY: point.y, image: item.image }; }) };
  }, [manifest, notificationOverlay, transform, stateVersion]);

  const frameNotification = useCallback((force = false) => {
    const container = containerRef.current;
    const pin = notificationOverlay?.pin();
    const framing = notificationFramingRef.current;
    if (!container || !pin || !manifest || !framing.canFit(force)) return;
    const { bounds, widthPx, heightPx } = manifest;
    const points = pinPoints(pin).map(point => ({
      x: (point.x - bounds.minX) / Math.max(1e-6, bounds.maxX - bounds.minX) * widthPx,
      y: (point.z - bounds.minZ) / Math.max(1e-6, bounds.maxZ - bounds.minZ) * heightPx,
    }));
    const next = fitNotificationPoints(container.clientWidth, container.clientHeight,
      [...points, { x: 0, y: 0 }, { x: widthPx, y: heightPx }]);
    if (!next) return;
    framing.didFit();
    fitTransformRef.current = next;
    setTransform(next);
  }, [manifest, notificationOverlay]);
  useEffect(() => { frameNotification(); }, [frameNotification, stateVersion]);
  useEffect(() => {
    const container = containerRef.current;
    if (!container) return;
    const observer = new ResizeObserver(() => {
      const previous = notificationViewportSizeRef.current;
      const next = { width: container.clientWidth, height: container.clientHeight };
      const resized = previous.width !== next.width || previous.height !== next.height;
      notificationViewportSizeRef.current = next;
      recomputeFit();
      if (resized && notificationFramingRef.current.canFitResize) frameNotification(true);
    });
    observer.observe(container);
    return () => observer.disconnect();
  }, [recomputeFit, frameNotification]);

  return (
    <div
      className="viewportRoot main2dRoot"
      ref={containerRef}
      onWheel={handleWheel}
      onPointerDown={handlePointerDown}
      onPointerMove={handlePointerMove}
      onPointerUp={stopPanning}
      onPointerCancel={stopPanning}
    >
      {loading ? (
        <div className="main2dCenterHint">
          <div className="card">
            <div className="cardBody">{t("core.ui.loading")}</div>
          </div>
        </div>
      ) : null}

      {error ? (
        <div className="main2dCenterHint">
          <div className="card">
            <div className="cardTitle">{t("core.ui.error", {}, "Error")}</div>
            <div className="cardBody">{error}</div>
          </div>
        </div>
      ) : null}

      {manifest ? (
        <>
          <div
            className="main2dStage"
            style={{
              width: manifest.widthPx,
              height: manifest.heightPx,
              transform: `translate(${transform.x}px, ${transform.y}px) scale(${transform.scale})`,
            }}
          >
            <img className="main2dImage main2dBase" src={manifest.base.url} alt="" draggable={false} />
            {overlayViews.map((overlay) => (
              <img
                key={overlay.key}
                className="main2dImage main2dOverlay"
                src={overlay.url}
                alt=""
                draggable={false}
                style={{ opacity: overlay.opacity }}
              />
            ))}
          </div>

          <div className="main2dButtonsOverlay">
        <LivePositionMarkers compositionId={compositionId} project={project} />
            {notificationPin ? <button className="notificationFrameButton" type="button"
        onPointerDown={event => event.stopPropagation()}
        onClick={() => frameNotification(true)}>{t("core.ui.notifications.frame_selection", {}, "Frame occurrence")}</button> : null}
      {notificationPin ? (
              <Notification2DPinView
                screenX={notificationPin.screenX}
                screenY={notificationPin.screenY}
                priority={notificationPin.priority}
                closed={notificationPin.closed}
                trails={notificationPin.trails}
                image={notificationPin.image}
                companions={notificationPin.companions}
              />
            ) : null}
            {markerEntries.map((entry) => {
              if (entry.kind === "cluster") {
                return (
                  <button
                    key={`cluster:${entry.id}`}
                    className="main2dMarkerButton main2dMarkerCluster"
                    type="button"
                    title={entry.title}
                    style={{ left: entry.screenX, top: entry.screenY }}
                    onPointerDown={(e) => e.stopPropagation()}
                    onClick={() => {
                      setClusterModalMarkers(
                        entry.markers.map(({ screenX: _screenX, screenY: _screenY, ...rest }) => rest),
                      );
                    }}
                  >
                    <Icon name="layer-group" />
                    <span className="main2dMarkerClusterCount">{entry.markers.length}</span>
                  </button>
                );
              }

              return (
                <button
                  key={entry.id}
                  className={[
                    "main2dMarkerButton",
                    entry.className ?? "",
                    entry.state === "on" ? "isOn" : "",
                    entry.state === "off" ? "isOff" : "",
                    entry.state === "unknown" ? "isUnknown" : "",
                  ]
                    .filter(Boolean)
                    .join(" ")}
                  type="button"
                  title={entry.title}
                  style={{ left: entry.screenX, top: entry.screenY }}
                  onPointerDown={(e) => e.stopPropagation()}
                  onClick={() => triggerClick(entry.elementId)}
                  onDoubleClick={() => triggerDoubleClick(entry.elementId)}
                >
                  <Icon name={entry.icon || "circle-dot"} />
                </button>
              );
            })}
          </div>
        </>
      ) : null}

      <Modal
        open={Boolean(clusterModalMarkers)}
        title={t(
          "core.ui.main2d.cluster.title",
          { count: clusterModalMarkers?.length ?? 0 },
          `Multiple items (${clusterModalMarkers?.length ?? 0})`,
        )}
        onClose={() => setClusterModalMarkers(null)}
      >
        <div className="main2dClusterList">
          {(clusterModalMarkers ?? []).map((item) => (
            <div key={item.id} className="main2dClusterRow">
              <button
                className={[
                  "main2dClusterPrimary",
                  item.state === "on" ? "isOn" : "",
                  item.state === "off" ? "isOff" : "",
                  item.state === "unknown" ? "isUnknown" : "",
                ]
                  .filter(Boolean)
                  .join(" ")}
                type="button"
                onClick={() => onElementActivated?.(item.elementId, "click")}
              >
                <span className="main2dClusterIcon">
                  <Icon name={item.icon || "circle-dot"} />
                </span>
                <span className="main2dClusterMeta">
                  <span className="main2dClusterTitle">{item.title}</span>
                  {item.subtitle ? <span className="main2dClusterSubtitle">{item.subtitle}</span> : null}
                </span>
              </button>

              <button
                className="iconButton"
                type="button"
                aria-label={t("core.ui.action", {}, "Action")}
                title={t("core.ui.action", {}, "Action")}
                onClick={() => {
                  setClusterModalMarkers(null);
                  onElementActivated?.(item.elementId, "dblclick");
                }}
              >
                <Icon name="ellipsis" />
              </button>
            </div>
          ))}
        </div>
      </Modal>
    </div>
  );
}
