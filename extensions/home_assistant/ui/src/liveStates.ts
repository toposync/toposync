import { useEffect, useReducer } from "react";
import { resolveToposyncUrl, type HostApi } from "@toposync/plugin-api";

import {
  HOME_ASSISTANT_RECONNECT_INITIAL_DELAY_MS,
  HOME_ASSISTANT_RECONNECT_MAX_DELAY_MS,
  HOME_ASSISTANT_REST_REFRESH_DELAY_MS,
  HOME_ASSISTANT_STREAM_MAX_ENTITY_IDS,
  HOME_ASSISTANT_STREAM_REFRESH_DELAY_MS,
} from "./constants";
import { fetchHomeAssistantStates } from "./api/homeAssistantApi";
import { boolStateForDomain, domainFromEntityId, isToggleDomain, requiresExplicitAction } from "./domain";
import { LiveReadings } from "./liveReadings";
import type { HomeAssistantLiveState } from "./types";

const servers = new Map<string, LiveServer>();

class LiveServer {
  counts = new Map<string, number>();
  listeners = new Set<() => void>();
  readings = new LiveReadings();
  private pending = new Map<string, Promise<boolean>>();
  private failures = new Map<string, {
    generation: number; sequence: number; denied: boolean; expectedState?: string; expiry?: number;
  }>();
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

  // A dialog may be the only subscriber. Retain its failure briefly across remounts,
  // without keeping a live connection, the reading itself or any server error text.
  releaseAction(id: string): void {
    if (this.counts.has(id) || this.pending.has(id)) return;
    const failure = this.failures.get(id);
    if (failure) {
      window.clearTimeout(failure.expiry);
      failure.expiry = window.setTimeout(() => {
        if (this.counts.has(id) || this.failures.get(id) !== failure) return;
        this.failures.delete(id);
        this.releaseAction(id);
      }, 30_000);
    } else if (!this.counts.size && !this.pending.size && !this.failures.size) {
      servers.delete(this.id);
    }
  }

  actionStatus(id: string): "pending" | "checking" | "unconfirmed" | "denied" | undefined {
    if (this.pending.has(id)) return "pending";
    const failed = this.failures.get(id);
    if (!failed) return;
    if (failed.denied) return "denied";
    // A cached response can still be current, but cannot confirm a failed toggle.
    const reading = this.readings.get(id, performance.now());
    if (failed.expectedState && boolStateForDomain(domainFromEntityId(id), reading?.state ?? "") === null) return "checking";
    const current = reading?.toposync;
    return current?.status === "current" && (current.generation > failed.generation ||
      (current.generation === failed.generation && current.sequence > failed.sequence)) ? "unconfirmed" : "checking";
  }

  canToggle(id: string): boolean {
    const action = this.actionStatus(id);
    const domain = domainFromEntityId(id);
    const reading = this.readings.get(id, performance.now());
    return (!action || action === "unconfirmed") && isToggleDomain(domain) && reading?.toposync?.status === "current" &&
      (!requiresExplicitAction(domain) || boolStateForDomain(domain, reading.state ?? "") !== null);
  }

  toggle(api: HostApi, id: string, displayedState?: string): Promise<boolean> {
    const pending = this.pending.get(id);
    if (pending) return pending;
    const started = performance.now();
    const before = this.readings.get(id, started);
    const validity = before?.toposync;
    if (!validity || !this.canToggle(id)) return Promise.resolve(false);
    const domain = domainFromEntityId(id);
    const expectedState = requiresExplicitAction(domain) ? before.state : undefined;
    if (expectedState && expectedState !== displayedState) return Promise.resolve(false);

    // Register before emitting, even if a listener triggers another shortcut or the dialog remounts.
    window.clearTimeout(this.failures.get(id)?.expiry);
    this.failures.delete(id);
    let denied = false;
    const action = Promise.resolve().then(async () => {
      const response = await api.emitEvent("home_assistant.primary_action_requested", {
        server_id: this.id, entity_id: id,
        ...(expectedState && { expected_state: expectedState }),
      });
      const state = response?.result?.live_state;
      this.accept({ [id]: state }, started);
      const after = this.readings.get(id, performance.now());
      return state?.entity_id === id && state.toposync?.status === "current" &&
        after?.toposync?.status === "current" && after.state !== before.state &&
        (!expectedState || boolStateForDomain(domain, after.state ?? "") !== null);
    }).catch(error => {
      denied = error?.status === 401 || error?.status === 403;
      return false;
    }).then(confirmed => {
      if (!confirmed) {
        const { generation, sequence } = this.readings.get(id, performance.now())?.toposync ?? validity;
        this.failures.set(id, { generation, sequence, denied, expectedState });
      }
      return confirmed;
    }).finally(() => {
      this.pending.delete(id);
      this.releaseAction(id);
      this.notify();
    });
    this.pending.set(id, action);
    this.notify();
    return action;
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
      if (!this.counts.has(key)) continue;
      const failure = this.failures.get(key);
      const checking = failure && this.actionStatus(key) === "checking";
      if (this.readings.apply(key, raw, now, started)) changed = true;
      if (failure && this.actionStatus(key) === "unconfirmed") {
        // A cover or lock can finish moving after the command response.
        if (failure.expectedState && this.readings.get(key, now)?.state !== failure.expectedState) {
          this.failures.delete(key);
          changed = true;
        }
        if (checking) changed = true;
      }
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
    if (!this.counts.size) return;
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
        stream.releaseAction(id);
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

export function canToggleHomeAssistantEntity(serverId: string, entityId: string): boolean {
  return servers.get(serverId)?.canToggle(entityId) ?? false;
}

export function toggleHomeAssistantEntity(api: HostApi, serverId: string, entityId: string, displayedState?: string): Promise<boolean> {
  return servers.get(serverId)?.toggle(api, entityId, displayedState) ?? Promise.resolve(false);
}

export function homeAssistantActionStatus(serverId: string, entityId: string) {
  return servers.get(serverId)?.actionStatus(entityId);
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
