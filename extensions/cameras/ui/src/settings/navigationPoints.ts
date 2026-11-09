import type { CameraNavigationPoint, CameraNavigationPointJob, CameraNavigationPoints, CameraNavigationPointInput, CameraNavigationPointPersistence } from "../types";

export function isNavigationPointJobRunning(job: CameraNavigationPointJob | null | undefined): boolean {
  return Boolean(job && (job.can_stop || ["queued", "running", "stopping"].includes(job.status)));
}

export function latestNavigationPointJob(jobs: CameraNavigationPointJob[]): CameraNavigationPointJob | null {
  return [...jobs].sort((left, right) => Number(isNavigationPointJobRunning(right)) - Number(isNavigationPointJobRunning(left))
    || right.updated_at - left.updated_at || right.created_at - left.created_at)[0] ?? null;
}

export function acceptNavigationPointJob(jobs: CameraNavigationPointJob[], incoming: CameraNavigationPointJob): CameraNavigationPointJob[] {
  const previous = jobs.find((job) => job.id === incoming.id);
  if (previous && previous.revision >= incoming.revision) return jobs;
  return [...jobs.filter((job) => job.id !== incoming.id), incoming];
}

export function navigationPointInputs(points: CameraNavigationPoint[]): CameraNavigationPointInput[] {
  return points.map(({ id, name, u, v, persistence }) => ({ id, name, u, v, persistence }));
}

export function navigationPointPersistenceOptions(catalog: CameraNavigationPoints | null): CameraNavigationPointPersistence[] {
  const advertised = catalog?.capabilities.status === "announced" ? catalog.capabilities.advertised?.advertisement : null;
  const result: CameraNavigationPointPersistence[] = [];
  if (advertised?.presets === "announced") result.push("preset");
  if (advertised?.absolute === "announced") result.push("absolute");
  return result.length ? result : ["visual"];
}

export function navigationPointInventory(catalog: CameraNavigationPoints | null) {
  const profile = catalog?.capabilities.profile_token;
  return profile ? catalog?.inventory.nodes.find((node) => node.profile_tokens.includes(profile)) ?? null : null;
}

export function pointsToPrepare(points: CameraNavigationPoint[]): string[] {
  return points.filter((point) => ["draft", "pending"].includes(point.status) && point.persistence !== "visual").map((point) => point.id);
}

export function pointsToRecognize(points: CameraNavigationPoint[]): string[] {
  return points.filter((point) => point.resource_present === true && point.source_supported === true
    && (point.status !== "ready" || point.estimated === true)).map((point) => point.id);
}
