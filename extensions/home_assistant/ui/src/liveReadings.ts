import type { HomeAssistantLiveState } from "./types";

export type StateValidity = {
  generation: number;
  sequence: number;
  status: "current" | "expired" | "unavailable" | "removed";
  reason: string | null;
  age_ms: number | null;
  valid_for_ms: number;
  last_known_state?: string;
};

type Reading = {
  value: HomeAssistantLiveState;
  meta: StateValidity;
  observed: number | null;
  expires: number;
};

function visible(value: HomeAssistantLiveState | undefined): string {
  return JSON.stringify([value?.state, value?.attributes, value?.toposync?.reason, value?.toposync?.last_known_state]);
}

export class LiveReadings {
  private generation = -1;
  private records = new Map<string, Reading>();

  delete(id: string): void { this.records.delete(id); }

  apply(id: string, raw: unknown, now: number, started = now): boolean {
    const value = raw as HomeAssistantLiveState | null;
    const meta = value?.toposync;
    if (!value || value.entity_id !== id || !meta || !Number.isSafeInteger(meta.generation) ||
        !Number.isSafeInteger(meta.sequence) || meta.generation < this.generation ||
        !Number.isFinite(meta.valid_for_ms) || typeof value.state !== "string") return false;

    const replaced = meta.generation > this.generation;
    if (replaced) {
      this.records.clear();
      this.generation = meta.generation;
    }
    const previous = this.records.get(id);
    if (previous && previous.meta.sequence > meta.sequence) return false;
    const repeated = previous?.meta.sequence === meta.sequence;
    const expires = Math.min(repeated ? previous.expires : Infinity, started + Math.max(0, meta.valid_for_ms));
    const observed = meta.age_ms == null ? null :
      Math.min(repeated ? previous.observed ?? Infinity : Infinity, started - meta.age_ms);
    const reading = { value, meta, observed, expires: meta.status === "current" ? expires : 0 };
    this.records.set(id, reading);
    this.expire(reading, now);
    return replaced || visible(previous?.value) !== visible(reading.value);
  }

  private expire(reading: Reading, now: number): void {
    if (reading.meta.status !== "current" || reading.expires > now) return;
    reading.meta = { ...reading.meta, status: "expired", reason: "expired", valid_for_ms: 0,
      last_known_state: reading.value.state };
    reading.value = { entity_id: reading.value.entity_id, state: "unavailable", toposync: reading.meta };
  }

  // Called on a timer and on read, including when the browser throttled timers in the background.
  get(id: string, now: number): HomeAssistantLiveState | null {
    const reading = this.records.get(id);
    if (!reading) return null;
    this.expire(reading, now);
    return { ...reading.value, toposync: { ...reading.meta,
      age_ms: reading.observed === null ? null : Math.max(0, now - reading.observed),
      valid_for_ms: Math.max(0, reading.expires - now) } };
  }

  expireDue(now: number): void {
    for (const reading of this.records.values()) this.expire(reading, now);
  }

  deadline(): number {
    let next = Infinity;
    for (const reading of this.records.values()) {
      if (reading.meta.status === "current") next = Math.min(next, reading.expires);
    }
    return next;
  }
}
