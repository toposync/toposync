import { resolveToposyncUrl, type CompositionElement, type Notification } from "@toposync/plugin-api";
import { requestJson } from "./api";

export type ActivityEvidence = {
  participant_id: string; camera_id: string; source_id: string; camera_name?: string; source_name?: string;
  observed_at: number; clock_domain: string; gap: boolean;
  position: [number, number] | null; coordinate_reference: string | null;
  mapping_revision: string | null; position_error_metres: number | null;
  image_box?: { width: number; height: number; box: [number, number, number, number] };
  image_box_reason?: "missing_box" | "invalid_box" | "missing_dimensions";
};
export type ActivityParticipant = {
  id: string; category: string;
  identification: { status: "recognized" | "unknown" | "restricted" | "unavailable"; name?: string; provenance?: string };
};
export type ActivityImage = ActivityEvidence & {
  id: string; sequence: number; evidence_id: string; expires_at: number; size_bytes: number;
  available: boolean; image_href: string | null; width: number; height: number;
  kind: "rectangle" | "segmentation"; anchor?: [number, number]; members?: string[]; rate?: number;
  capture_instance: string; capture_generation: number; frame_sequence: number;
  selection_gap?: boolean;
};
export type ActivityImagePage = { capture?: { state: "available" | "unknown" | "text_only" | "pending" | "failed" | "expired" | "unavailable" }; images: ActivityImage[]; next_cursor: number | null };
export type ActivityNotice = {
  id: string; objective_id: string; title: string; created_at: number; expires_at: number;
  status: "OPEN" | "UPDATE" | "CLOSE"; show_in_app?: boolean; in_app_notification_id: string | null;
  observation_state?: "observing" | "interrupted";
};
type NoticePage = { occurrences: ActivityNotice[]; next_cursor: string | null };
type NoticeQuery = { since: number; before?: never } | { since?: never; before?: string };

export function listActivityNotices(objectiveId: string, query: NoticeQuery, signal: AbortSignal): Promise<NoticePage> {
  return listActivity(objectiveId, query, signal, "notifications");
}

export function listActivity(objectiveId: string, query: NoticeQuery, signal: AbortSignal,
  mode: "notifications" | "occurrences"): Promise<NoticePage> {
  const params = new URLSearchParams({ objective_id: objectiveId, in_app_only: String(mode === "notifications") });
  if (query.since !== undefined) {
    params.set("created_after", String(query.since));
    params.set("order", "oldest");
    params.set("limit", "1");
  } else {
    params.set("limit", "20");
    if (query.before) params.set("before", query.before);
  }
  return requestJson(resolveToposyncUrl(`/api/activity?${params}`), { signal, cache: "no-store" }, "Activity history unavailable");
}

export function matchesActivityNotice(item: ActivityNotice, objectiveId: string, since = 0): boolean {
  return matchesOccurrence(item, objectiveId) && item.show_in_app === true && item.created_at >= since;
}

export function matchesOccurrence(item: ActivityNotice, objectiveId: string): boolean {
  return item.objective_id === objectiveId && /^[a-f0-9]{64}$/.test(item.id);
}
export function getActivityImages(identifier: string, after: number, signal: AbortSignal): Promise<ActivityImagePage> {
  return requestJson(activityUrl(identifier, `/images?after=${after}&limit=60`), { signal, cache: "no-store" }, "Images unavailable");
}
export type ActivityDetail = {
  occurrence: {
    id: string; title: string; revision: number; status: "OPEN" | "UPDATE" | "CLOSE";
    started_at: number; created_at: number; ended_at: number | null; last_observed_at: number;
    duration_seconds: number | null; duration_status: string; clock_domain: string;
    observation_state?: "observing" | "interrupted";
    visit_update_sequence?: number; initial_inventory?: boolean; continuity_uncertain?: boolean;
    origins?: [string, string][]; active_origins?: [string, string][];
    close_reason: string | null; expires_at: number; enrichment_allowed: boolean;
    participants: Record<string, ActivityParticipant>; evidence: Record<string, ActivityEvidence>;
    coverage: { gaps: boolean; continuous_video: boolean; samples_truncated?: boolean };
    artifacts: Array<{ id: string; evidence_id: string; participant_id: string; name: string; expires_at: number; image_href: string | null }>;
    retention: {
      event_text: { state: string; expires_at: number };
      images: { state: string };
      private_identity: { state: string; gallery_retention?: { enabled: boolean; transient_days: number; reference_days: number; curation_history_days: number }; maintenance_error?: string | null };
      diagnostics: { state: string; sample_maximum_age_seconds: number; session_lease_seconds: number };
      video: { state: string };
    };
    enrichments: Array<{ kind: string; text: string | null; status: string; participant_id: string; observed_at: number; recorded_at: number }>;
  };
  permissions: { manage: boolean };
  maintenance_error: string | null;
  revisions: Array<{ revision: number; kind: string; recorded_at: number }>;
  deliveries: Array<{ id: string; status: string; simulated: boolean; reason: string | null }>;
};

export function activityIdentifier(notification: Notification): string | null {
  const payload = notification.payload;
  const value = payload && typeof payload === "object" && "occurrence_id" in payload ? payload.occurrence_id : null;
  return notification.type === "occurrences.activity" && typeof value === "string" && /^[a-f0-9]{64}$/.test(value) ? value : null;
}
export function activityUrl(identifier: string, suffix = ""): string {
  return resolveToposyncUrl(`/api/activity/${encodeURIComponent(identifier)}${suffix}`);
}
export type ActivityMap = {
  composition_id: string;
  map_revision: string;
  elements: CompositionElement[];
  position: [number, number];
};

export function getActivityMap(identifier: string, evidenceId: string, signal: AbortSignal): Promise<ActivityMap> {
  const url = activityUrl(identifier, `/evidence/${encodeURIComponent(evidenceId)}/map`);
  return requestJson(url, { signal, cache: "no-store" }, "Activity map unavailable");
}

export async function getActivity(identifier: string, signal: AbortSignal): Promise<ActivityDetail> {
  // A live event can advance between the two authorization checks on a read.
  // Fetch a fresh, fully authorized snapshot. Never retry writes or access failures.
  for (let attempt = 0; ; attempt++) {
    try {
      return await requestJson<ActivityDetail>(activityUrl(identifier), { signal, cache: "no-store" }, "Activity unavailable");
    } catch (error) {
      if (signal.aborted || activityError(error) !== "changed" || attempt >= 2) throw error;
    }
  }
}
export function changeActivity(identifier: string, revision: number, action: "delete" | "revoke", signal: AbortSignal): Promise<unknown> {
  return requestJson(activityUrl(identifier, action === "revoke" ? "/revoke-enrichment" : ""), {
    signal, method: action === "delete" ? "DELETE" : "POST", cache: "no-store",
    headers: { "content-type": "application/json" }, body: JSON.stringify({ expected_revision: revision }),
  }, "Activity change unavailable");
}
export function activityError(error: unknown): "expired" | "deleted" | "timeExpired" | "unavailable" | "changed" | "failed" | "storageUnavailable" {
  const status = error && typeof error === "object" && "status" in error ? error.status : null;
  if (status === 503 && error instanceof Error && error.message === "occurrence_storage_unavailable") return "storageUnavailable";
  if (status === 410 && error && typeof error === "object" && "message" in error) {
    if (error.message === "deleted") return "deleted";
    if (error.message === "expired") return "timeExpired";
  }
  return status === 410 ? "expired" : status === 401 || status === 403 || status === 404 ? "unavailable" : status === 409 ? "changed" : "failed";
}
export function participantEvidence(document: ActivityDetail["occurrence"], participant: string): Array<[string, ActivityEvidence]> {
  return Object.entries(document.evidence).filter(([, item]) => item.participant_id === participant)
    .sort(([leftId, left], [rightId, right]) => left.clock_domain.localeCompare(right.clock_domain)
      || left.observed_at - right.observed_at || leftId.localeCompare(rightId));
}
