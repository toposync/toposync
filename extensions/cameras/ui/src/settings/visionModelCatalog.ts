export const DEFAULT_DETECTION_MODEL_ID = "rfdetr_det_medium";
export const DEFAULT_DETECTION_MODEL_NAME = "RF-DETR Medium";

export type DetectionModelAvailability = "available" | "missing" | "preparing" | "incompatible" | "unknown";

export type DetectionModelInstallJob = {
  status: string;
  phase: string;
  progressPct: number | null;
  error: string;
};

export type DetectionModelCatalogItem = {
  modelId: string;
  displayName: string;
  categories: string[];
  availability: DetectionModelAvailability;
  artifactExists: boolean;
  localBuildSupported: boolean;
  localBuildReason: string;
  localBuildRuntime: string;
  localBuildSourceLabel: string;
  license: string;
  downloadBytes: number | null;
  localBuildMissingTools: string[];
  explicitConsentRequired: boolean;
  installJob: DetectionModelInstallJob | null;
  recommended: boolean;
};

const ACTIVE_INSTALL_STATUSES = new Set(["queued", "running", "downloading", "verifying", "installing", "building", "canceling"]);

function isRecord(value: unknown): value is Record<string, unknown> {
  return Boolean(value && typeof value === "object" && !Array.isArray(value));
}

function readRecord(value: unknown): Record<string, unknown> {
  return isRecord(value) ? value : {};
}

function readString(value: unknown): string {
  return typeof value === "string" ? value.trim() : "";
}

function readBoolean(value: unknown): boolean {
  return value === true;
}

function readNumber(value: unknown): number | null {
  if (typeof value === "number" && Number.isFinite(value)) return value;
  if (typeof value === "string" && value.trim()) {
    const parsed = Number(value);
    return Number.isFinite(parsed) ? parsed : null;
  }
  return null;
}

function readInstallJob(value: unknown): DetectionModelInstallJob | null {
  const raw = readRecord(value);
  const status = readString(raw.status);
  if (!status) return null;
  return {
    status,
    phase: readString(raw.phase),
    progressPct: readNumber(raw.progress_pct ?? raw.progressPct ?? raw.progress),
    error: readString(raw.error),
  };
}

export function isActiveDetectionModelInstall(item: DetectionModelCatalogItem | null | undefined): boolean {
  const status = readString(item?.installJob?.status).toLowerCase();
  return item?.availability === "preparing" || Boolean(status && ACTIVE_INSTALL_STATUSES.has(status));
}

function normalizeAvailability(raw: unknown, artifactExists: boolean, installJob: DetectionModelInstallJob | null): DetectionModelAvailability {
  if (installJob && ACTIVE_INSTALL_STATUSES.has(installJob.status.toLowerCase())) return "preparing";
  const value = readString(raw).toLowerCase();
  if (value === "available" || value === "ready" || value === "installed") return "available";
  if (value === "preparing" || value === "installing" || value === "building") return "preparing";
  if (value === "incompatible" || value === "unsupported") return "incompatible";
  if (value === "missing" || value === "manifest_only" || value === "unavailable" || value === "not_available") return "missing";
  if (artifactExists) return "available";
  return "missing";
}

const portugueseCategories = new Map([
  ["person", "pessoa"], ["cat", "gato"], ["dog", "cão"], ["car", "carro"],
  ["truck", "caminhão"], ["bus", "ônibus"], ["motorcycle", "motocicleta"], ["bicycle", "bicicleta"],
]);

export function observationCategoryLabel(category: string, locale: string): string {
  return locale.startsWith("pt") ? portugueseCategories.get(category) ?? category : category;
}

function detectorCategories(classes: unknown): string[] {
  const labels = readRecord(classes).labels;
  if (!Array.isArray(labels) || !labels.every(label => typeof label === "string"
    && label.trim() && Array.from(label.trim()).length <= 64 && !/\p{C}/u.test(label))) return [];
  return [...new Set(labels.map(label => label.trim().toLowerCase()))];
}

function normalizeModel(rawValue: unknown): DetectionModelCatalogItem | null {
  const raw = readRecord(rawValue);
  const acquisition = readRecord(raw.acquisition);
  const license = readRecord(raw.license);
  const modelId = readString(raw.model_id ?? raw.modelId ?? raw.id);
  if (!modelId) return null;
  const artifactExists = readBoolean(raw.artifact_exists ?? raw.artifactExists);
  const installJob = readInstallJob(raw.install_job ?? raw.installJob ?? raw.job);
  const localBuildMissingToolsRaw = raw.local_build_missing_tools ?? raw.localBuildMissingTools;
  return {
    modelId,
    categories: detectorCategories(raw.classes),
    displayName: readString(raw.display_name ?? raw.displayName ?? raw.name) || modelId,
    availability: normalizeAvailability(raw.availability ?? raw.status, artifactExists, installJob),
    artifactExists,
    localBuildSupported: readBoolean(raw.local_build_supported ?? raw.localBuildSupported),
    localBuildReason:
      readString(raw.local_build_reason ?? raw.localBuildReason) || (artifactExists ? "ok" : "unsupported"),
    localBuildRuntime: readString(raw.local_build_runtime ?? raw.localBuildRuntime),
    localBuildSourceLabel:
      readString(raw.local_build_source_label ?? raw.localBuildSourceLabel) ||
      readString(acquisition.checkpoint_url ?? acquisition.source_url ?? acquisition.url ?? acquisition.source_label),
    license: readString(license.weights_license) || readString(license.code_license),
    downloadBytes: readNumber(raw.download_size_bytes ?? acquisition.download_size_bytes),
    localBuildMissingTools: Array.isArray(localBuildMissingToolsRaw)
      ? localBuildMissingToolsRaw.map((value: unknown) => readString(value)).filter(Boolean)
      : [],
    explicitConsentRequired: readBoolean(raw.explicit_consent_required ?? acquisition.explicit_consent_required),
    installJob,
    recommended: modelId === DEFAULT_DETECTION_MODEL_ID,
  };
}

export function readDetectionModelCatalog(statusPayload: unknown): DetectionModelCatalogItem[] {
  const root = readRecord(statusPayload);
  const status = readRecord(root.status);
  const source = Object.keys(status).length ? status : root;
  const vision = readRecord(source.vision);
  const taskCatalogs = readRecord(vision.task_catalogs ?? vision.taskCatalogs);
  const detection = readRecord(taskCatalogs.detection);
  const rawItems = Array.isArray(detection.items) ? detection.items : [];
  const byId = new Map<string, DetectionModelCatalogItem>();
  for (const rawItem of rawItems) {
    const item = normalizeModel(rawItem);
    if (item) byId.set(item.modelId, item);
  }
  if (!byId.has(DEFAULT_DETECTION_MODEL_ID)) {
    byId.set(DEFAULT_DETECTION_MODEL_ID, {
      modelId: DEFAULT_DETECTION_MODEL_ID,
      displayName: DEFAULT_DETECTION_MODEL_NAME,
      categories: [],
      availability: "missing",
      artifactExists: false,
      localBuildSupported: false,
      localBuildReason: "catalog_missing",
      localBuildRuntime: "",
      localBuildSourceLabel: "",
      license: "",
      downloadBytes: null,
      localBuildMissingTools: [],
      explicitConsentRequired: true,
      installJob: null,
      recommended: true,
    });
  }
  return [...byId.values()].sort((left, right) => {
    if (left.modelId === DEFAULT_DETECTION_MODEL_ID) return -1;
    if (right.modelId === DEFAULT_DETECTION_MODEL_ID) return 1;
    return left.displayName.localeCompare(right.displayName);
  });
}

export function findDetectionModel(
  items: DetectionModelCatalogItem[],
  modelId: string,
): DetectionModelCatalogItem | null {
  const normalized = String(modelId || "").trim();
  return items.find((item) => item.modelId === normalized) ?? null;
}

export function isDetectionModelReady(item: DetectionModelCatalogItem | null | undefined): boolean {
  return Boolean(item && item.availability === "available");
}

export function canPrepareDetectionModel(item: DetectionModelCatalogItem | null | undefined): boolean {
  return Boolean(item && item.availability === "missing" && !item.artifactExists &&
    !isActiveDetectionModelInstall(item) && item.localBuildSupported);
}
