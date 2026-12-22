import type { i18n } from "../../util/i18n";
import type { ActivityDetail, ActivityEvidence } from "../../util/activity";

type Translate = typeof i18n.t;

// Only server timestamps use wall time. Observation clocks may be relative to a recording.
export function activityDate(locale: string, seconds: number): string {
  const value = new Date(seconds * 1000);
  if (!Number.isFinite(seconds) || !Number.isFinite(value.getTime())) return "—";
  return value.toLocaleString(locale, { dateStyle: "medium", timeStyle: "medium" });
}

export function activityNumber(locale: string, value: number, decimals?: number): string {
  if (!Number.isFinite(value)) return "—";
  return value.toLocaleString(locale, { minimumFractionDigits: decimals, maximumFractionDigits: decimals ?? 3 });
}

export function activityMeasure(t: Translate, locale: string, value: number, unit: "second" | "day" | "metre"): string {
  if (!Number.isFinite(value)) return "—";
  return t(`activity.${unit}${Math.abs(value) === 1 ? "" : "s"}`, { count: activityNumber(locale, value) });
}

export function activityState(t: Translate, occurrence?: { status: string; observation_state?: string }): string {
  if (occurrence?.observation_state === "interrupted" && occurrence.status !== "CLOSE") return t("activity.interrupted");
  const status = occurrence?.status;
  return t(status === "OPEN" || status === "UPDATE" || status === "CLOSE" ? `activity.${status}` : "activity.unknownState");
}

export type RecordedSource = Pick<ActivityEvidence, "camera_id" | "source_id" | "camera_name" | "source_name">;

// Preserve the recorded labels when a camera has since been renamed. An identifier is
// only a join key, never a substitute for a user-facing name.
export function activitySourceLabel(t: Translate, sample: RecordedSource, sources?: RecordedSource[]): string {
  const matched = sources?.find(item => item.camera_id === sample.camera_id && item.source_id === sample.source_id);
  const camera = sample.camera_name || matched?.camera_name;
  const source = sample.source_name || matched?.source_name;
  if (camera && source) return t("activity.source", { camera, source });
  if (camera) return t("activity.cameraOnly", { camera });
  if (source) return t("activity.sourceOnly", { source });
  return t("activity.unnamedSource");
}

export function activityOriginLabels(t: Translate, occurrence: ActivityDetail["occurrence"], sources?: RecordedSource[]) {
  const recorded = Object.values(occurrence.evidence);
  const labels = (origins: [string, string][]) => origins.map(([camera_id, source_id]) => {
    const sample = recorded.find(item => item.camera_id === camera_id && item.source_id === source_id);
    return activitySourceLabel(t, sample ?? { camera_id, source_id }, sources);
  });
  return {
    all: labels(occurrence.origins ?? []),
    active: occurrence.status === "CLOSE" || occurrence.observation_state === "interrupted"
      ? [] : labels(occurrence.active_origins ?? []),
  };
}
