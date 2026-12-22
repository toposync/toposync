import { useEffect, useReducer } from "react";
import { resolveToposyncUrl } from "@toposync/plugin-api";

import {
  HOME_ASSISTANT_RECONNECT_INITIAL_DELAY_MS,
  HOME_ASSISTANT_RECONNECT_MAX_DELAY_MS,
  HOME_ASSISTANT_REST_REFRESH_DELAY_MS,
  HOME_ASSISTANT_STREAM_MAX_ENTITY_IDS,
  HOME_ASSISTANT_STREAM_REFRESH_DELAY_MS,
} from "./constants";
import { fetchHomeAssistantStates } from "./api/homeAssistantApi";
import { LiveReadings } from "./liveReadings";
import type { HomeAssistantLiveState } from "./types";

const servers = new Map<string, LiveServer>();

class LiveServer {
  counts = new Map<string, number>();
  listeners = new Set<() => void>();
  readings = new LiveReadings();
  private source?: EventSource;
  private poll?: number;
  private expiry?: number;
  private reconnect?: number;
  private delay = HOME_ASSISTANT_RECONNECT_INITIAL_DELAY_MS;
  private version = 0;
  private denied = false;
  private request?: AbortController;

  constructor(private id: string) {}

  private notify(): void {
    for (const listener of this.listeners) {
      try { listener(); } catch (error) { console.warn("Home Assistant state listener failed", error); }
    }
    window.dispatchEvent(new CustomEvent("toposync:invalidate"));
  }

  private scheduleExpiry(): void {
    window.clearTimeout(this.expiry);
    const now = performance.now();
    const next = this.readings.deadline();
    if (Number.isFinite(next)) {
      this.expiry = window.setTimeout(() => {
        this.readings.expireDue(performance.now());
        this.scheduleExpiry();
        this.notify();
      }, Math.ceil(next - now));
    }
  }

  accept(data: Record<string, unknown>, started = performance.now()): void {
    if (this.denied) return;
    let changed = false;
    const now = performance.now();
    for (const [key, raw] of Object.entries(data)) {
      if (this.counts.has(key) && this.readings.apply(key, raw, now, started)) changed = true;
    }
    this.scheduleExpiry();
    if (changed) this.notify();
  }

  private async refresh(): Promise<void> {
    const version = this.version;
    const started = performance.now();
    const controller = new AbortController();
    this.request = controller;
    const timeout = window.setTimeout(() => controller.abort(), 5000);
    try {
      const data = await fetchHomeAssistantStates(this.id, [...this.counts.keys()], controller.signal);
      if (version !== this.version) return;
      if (this.denied) {
        this.denied = false;
        this.connect();
      }
      this.accept(data, started);
    } catch (error) {
      if (version !== this.version) return;
      const code = Number((error as { status?: number })?.status);
      if ([401, 403, 404].includes(code)) {
        this.denied = true;
        this.closeStream();
        this.readings = new LiveReadings();
        this.notify();
      }
      // Transient errors leave the original expiry deadline intact.
    } finally {
      window.clearTimeout(timeout);
      if (version === this.version && this.counts.size) {
        this.poll = window.setTimeout(() => void this.refresh(), this.denied ? 10000 : 1000);
      }
    }
  }

  private closeStream(): void {
    this.source?.close();
    this.source = undefined;
    window.clearTimeout(this.reconnect);
  }

  private connect(): void {
    if (this.denied || !this.counts.size || typeof EventSource === "undefined") return;
    const ids = [...this.counts.keys()].slice(0, HOME_ASSISTANT_STREAM_MAX_ENTITY_IDS);
    const url = `/api/home_assistant/${encodeURIComponent(this.id)}/stream?entity_ids=${encodeURIComponent(ids.join(","))}`;
    const source = new EventSource(resolveToposyncUrl(url));
    const started = performance.now();
    this.source = source;
    source.onerror = () => {
      if (source !== this.source) return;
      this.closeStream();
      this.reconnect = window.setTimeout(() => this.connect(), this.delay);
      this.delay = Math.min(this.delay * 2, HOME_ASSISTANT_RECONNECT_MAX_DELAY_MS);
    };
    const receive = (event: MessageEvent) => {
      if (source !== this.source) return;
      try {
        const data = JSON.parse(event.data);
        if (event.type === "snapshot") {
          this.accept(data, started);
          this.delay = HOME_ASSISTANT_RECONNECT_INITIAL_DELAY_MS;
        } else if (typeof data?.entity_id === "string") {
          this.accept({ [data.entity_id]: data.state });
        }
      } catch {
        // Reject malformed events. The independent REST poll will request a new snapshot.
      }
    };
    source.addEventListener("snapshot", receive);
    source.addEventListener("state_changed", receive);
  }

  changed(): void {
    this.version++;
    this.request?.abort();
    this.closeStream();
    window.clearTimeout(this.poll);
    window.clearTimeout(this.expiry);
    if (!this.counts.size) {
      servers.delete(this.id);
      return;
    }
    this.scheduleExpiry();
    this.poll = window.setTimeout(() => void this.refresh(), HOME_ASSISTANT_REST_REFRESH_DELAY_MS);
    this.reconnect = window.setTimeout(() => this.connect(), HOME_ASSISTANT_STREAM_REFRESH_DELAY_MS);
  }
}

function server(id: string): LiveServer {
  const current = servers.get(id) ?? new LiveServer(id);
  servers.set(id, current);
  return current;
}

export function watchHomeAssistantLiveStates(serverId: string, entityIds: string[]): () => void {
  const ids = new Set(entityIds.map((id) => id.trim()).filter(Boolean));
  if (!serverId || !ids.size) return () => {};
  const stream = server(serverId);
  const previous = stream.counts.size;
  for (const id of ids) stream.counts.set(id, (stream.counts.get(id) ?? 0) + 1);
  if (previous !== stream.counts.size) stream.changed();
  return () => {
    const size = stream.counts.size;
    for (const id of ids) {
      const count = (stream.counts.get(id) ?? 0) - 1;
      if (count > 0) stream.counts.set(id, count);
      else {
        stream.counts.delete(id);
        stream.readings.delete(id);
      }
    }
    ids.clear();
    if (size !== stream.counts.size) stream.changed();
  };
}

export function subscribeToHomeAssistantLive(serverId: string, listener: () => void): () => void {
  const stream = server(serverId);
  stream.listeners.add(listener);
  return () => { stream.listeners.delete(listener); };
}

export function getHomeAssistantLiveState(serverId: string, entityId: string): HomeAssistantLiveState | null {
  return servers.get(serverId)?.readings.get(entityId, performance.now()) ?? null;
}

export function applyHomeAssistantAction(serverId: string, entityId: string, response: unknown, started: number): void {
  const state = (response as { result?: { live_state?: unknown } })?.result?.live_state;
  servers.get(serverId)?.accept({ [entityId]: state }, started);
}

export function useHomeAssistantLiveStates(serverId: string, entityIds: string[]): Record<string, HomeAssistantLiveState | null> {
  const [, redraw] = useReducer((count: number) => count + 1, 0);
  const key = JSON.stringify(entityIds);
  useEffect(() => {
    if (!serverId || key === "[]") return;
    const stop = watchHomeAssistantLiveStates(serverId, JSON.parse(key));
    const unsubscribe = subscribeToHomeAssistantLive(serverId, redraw);
    return () => { unsubscribe(); stop(); };
  }, [serverId, key]);
  const states = Object.fromEntries(entityIds.map((id) => [id, getHomeAssistantLiveState(serverId, id)]));
  const historical = Object.values(states).some((state) => state?.toposync?.last_known_state != null);
  useEffect(() => {
    if (!historical) return;
    const timer = window.setInterval(redraw, 1000);
    return () => window.clearInterval(timer);
  }, [historical]);
  return states;
}
