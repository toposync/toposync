import type { ActivityEvidence, ActivityImage } from "../../util/activity";

// A text observation can outlive its picture. Its coordinates are governed
// by the occurrence lifetime, never by an unavailable media record.
export type PlaybackPoint = ActivityEvidence & Pick<ActivityImage, "expires_at" | "available"> &
  Partial<Pick<ActivityImage, "capture_instance" | "capture_generation" | "anchor" | "rate" | "selection_gap">>;
export type PlaybackSample = { image: PlaybackPoint; url?: string; trail: PlaybackPoint[] };
export type Playback = PlaybackSample & { occurrence: string; companions?: PlaybackSample[] };
let current: Playback | null = null;
const listeners = new Set<() => void>();
export const playback = () => current;
export function publishPlayback(value: Playback | null): void { current = value; listeners.forEach(listener => listener()); }
export function subscribePlayback(listener: () => void): () => void { listeners.add(listener); return () => { listeners.delete(listener); }; }
export function sameImageSource(left: PlaybackPoint, right: PlaybackPoint): boolean {
  return ["camera_id", "source_id", "clock_domain", "capture_instance", "capture_generation", "coordinate_reference", "mapping_revision"]
    .every(key => left[key as keyof PlaybackPoint] === right[key as keyof PlaybackPoint]);
}
export function sameImageScope(left: PlaybackPoint, right: PlaybackPoint): boolean {
  return left.participant_id === right.participant_id && sameImageSource(left, right);
}
export function imageAvailable(image: PlaybackPoint): boolean {
  return image.available === true && image.expires_at * 1000 > Date.now();
}
export function hasPosition(image: PlaybackPoint): boolean {
  return !!image.coordinate_reference && !!image.mapping_revision && image.position?.length === 2
    && image.position.every(Number.isFinite) && Number.isFinite(image.observed_at) && imageAvailable(image);
}

// A source reset or a missing observation ends a trail even when a later
// observation happens to use the same camera and calibration again.
export function selectionSamples(points: PlaybackPoint[]): PlaybackSample[] {
  const samples: PlaybackSample[] = [];
  const active = new Map<string, PlaybackSample>();
  for (const point of [...points].sort((a, b) => a.observed_at - b.observed_at)) {
    if (!hasPosition(point)) { active.delete(point.participant_id); continue; }
    const sample = active.get(point.participant_id);
    if (sample && sameImageScope(sample.image, point)) {
      sample.trail.push(point);
      sample.image = point;
    } else {
      const next = { image: point, trail: [point] };
      samples.push(next);
      active.set(point.participant_id, next);
    }
  }
  return samples.sort((a, b) => b.image.observed_at - a.image.observed_at);
}
export function imageHoldDuration(image: PlaybackPoint): number { return 1.5 / (image.rate || 1); }
export function imageAt(images: ActivityImage[], time: number): ActivityImage | null {
  const image = images.filter(item => item.observed_at <= time).at(-1);
  return image && time - image.observed_at <= imageHoldDuration(image) && imageAvailable(image) ? image : null;
}
