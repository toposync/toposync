import React from "react";
import { installProcessingServerVisionModel } from "../../../../../util/api";
import { i18n } from "../../../../../util/i18n";
import { VisionPreparationProgress, parsePreparationProgress, type PreparationProgress } from "../../../../VisionPreparationProgress";
import { selectPalmModels } from "./visionCatalogSelection";

export type VisionModelCatalogItem = {
  modelId: string;
  displayName: string;
  artifactPath: string;
  availability: "available" | "manifest_only" | "incompatible";
  availabilityReason: string;
  badgeIds: string[];
  runtime: string;
  artifactFormat: string;
  sourceKind: "official" | "custom";
  custom: boolean;
  artifactExists: boolean;
  validation?: { state?: string; artifact_bytes?: number; sha256?: string; checksum_source?: string; reason?: string };
  acquisitionMode: "guided_upload" | "auto_download" | "local_build_assisted";
  acquisitionSupported: boolean;
  acquisitionReason: string;
  acquisitionSourceKind: string;
  acquisitionSourceLabel: string;
  acquisitionArtifactSource: string;
  acquisition: VisionModelAcquisition;
  installSupported: boolean;
  installReason: string;
  installSourceKind: string;
  installSourceLabel: string;
  installJob: VisionModelInstallJob | null;
  localBuildSupported: boolean;
  localBuildReason: string;
  localBuildBackend: string;
  localBuildRuntime: string;
  localBuildCost?: { minimum_disk_free_bytes?: number; environment_bytes?: number | null; environment_reusable?: boolean; environment_present?: boolean };
  localBuildSourceLabel: string;
  localBuildMissingTools: string[];
  compatibleProviderIds: string[];
  acceleratorIds: string[];
  inputWidth: number;
  inputHeight: number;
  inputDtype: string;
  classesSource: string;
  classesCount: number;
  codeLicense: string;
  weightsLicense: string;
  commercialUseStatus: string;
  resourceTier: string;
  notes: string[];
};

export type VisionModelAcquisition = {
  mode: "guided_upload" | "auto_download" | "local_build_assisted";
  artifactSource: string;
  guideUrl: string;
  exportGuideUrl: string;
  sourceUrl: string;
  checkpointUrl: string;
  configUrl: string;
  metafileUrl: string;
  paperUrl: string;
  builderBackend: string;
  supportedPlatforms: string[];
  explicitConsentRequired: boolean;
};

type VisionModelInstallJob = PreparationProgress & {
  jobId: string;
  modelId: string;
  displayName: string;
  status: string;
  phase: string;
  progressPct: number;
  bytesCompleted: number;
  bytesTotal: number;
  error: string;
};

type VisionTaskCatalog = {
  task: string;
  profile: string;
  items: VisionModelCatalogItem[];
};

function isRecord(value: unknown): value is Record<string, any> {
  return !!value && typeof value === "object" && !Array.isArray(value);
}

function parseInstallJob(raw: unknown): VisionModelInstallJob | null {
  if (!isRecord(raw)) return null;
  const jobId = String(raw.job_id || "").trim();
  const modelId = String(raw.model_id || "").trim();
  if (!jobId || !modelId) return null;
  return {
    jobId,
    modelId,
    displayName: String(raw.display_name || raw.model_id || "").trim() || modelId,
    status: String(raw.status || "").trim(),
    phase: String(raw.phase || "").trim(),
    progressPct: Number(raw.progress_pct ?? 0),
    ...parsePreparationProgress(raw),
    bytesCompleted: Number(raw.bytes_completed ?? 0),
    bytesTotal: Number(raw.bytes_total ?? 0),
    error: String(raw.error || "").trim(),
  };
}

export function installPoseArtifact(serverId: string, item: VisionModelCatalogItem) {
  return installProcessingServerVisionModel(serverId, item.modelId, { force: canRepairPoseArtifact(item) });
}

export function canRepairPoseArtifact(item: VisionModelCatalogItem): boolean {
  return item.availability === "incompatible" && item.artifactExists && item.compatibleProviderIds.length > 0;
}

function parseCatalogItem(raw: unknown): VisionModelCatalogItem | null {
  if (!isRecord(raw)) return null;
  const modelId = String(raw.model_id || "").trim();
  if (!modelId) return null;
  const input = isRecord(raw.input) ? raw.input : null;
  const classes = isRecord(raw.classes) ? raw.classes : null;
  const license = isRecord(raw.license) ? raw.license : null;
  const acquisition = isRecord(raw.acquisition) ? raw.acquisition : null;
  const availability = String(raw.availability || "").trim();
  const normalizedAvailability =
    availability === "available" || availability === "manifest_only" || availability === "incompatible"
      ? availability
      : "incompatible";
  const artifactSource = String(raw.acquisition_artifact_source || acquisition?.artifact_source || "onnx_ready").trim() || "onnx_ready";
  const rawMode = String(raw.acquisition_mode || acquisition?.mode || "guided_upload").trim();
  const mode: VisionModelAcquisition["mode"] =
    rawMode === "auto_download" || rawMode === "local_build_assisted" ? rawMode : "guided_upload";
  const builderBackend = String(acquisition?.builder_backend || "").trim();
  return {
    modelId,
    displayName: String(raw.display_name || raw.model_id || "").trim() || modelId,
    artifactPath: String(raw.artifact_path || "").trim(),
    availability: normalizedAvailability,
    availabilityReason: String(raw.availability_reason || "").trim(),
    badgeIds: Array.isArray(raw.badge_ids) ? raw.badge_ids.map((value) => String(value || "").trim()).filter(Boolean) : [],
    runtime: String(raw.runtime || "").trim(),
    artifactFormat: String(raw.artifact_format || "").trim(),
    sourceKind: String(raw.source_kind || "").trim() === "custom" ? "custom" : "official",
    custom: !!raw.custom,
    artifactExists: !!raw.artifact_exists,
    validation: isRecord(raw.validation) ? raw.validation : undefined,
    acquisitionMode: mode,
    acquisitionSupported: !!raw.acquisition_supported,
    acquisitionReason: String(raw.acquisition_reason || "").trim(),
    acquisitionSourceKind: String(raw.acquisition_source_kind || "").trim(),
    acquisitionSourceLabel: String(raw.acquisition_source_label || "").trim(),
    acquisitionArtifactSource: artifactSource,
    acquisition: {
      mode,
      artifactSource,
      guideUrl: String(acquisition?.guide_url || "").trim(),
      exportGuideUrl: String(acquisition?.export_guide_url || "").trim(),
      sourceUrl: String(acquisition?.source_url || "").trim(),
      checkpointUrl: String(acquisition?.checkpoint_url || "").trim(),
      configUrl: String(acquisition?.config_url || "").trim(),
      metafileUrl: String(acquisition?.metafile_url || "").trim(),
      paperUrl: String(acquisition?.paper_url || "").trim(),
      builderBackend,
      supportedPlatforms: Array.isArray(acquisition?.supported_platforms)
        ? acquisition.supported_platforms.map((value: unknown) => String(value || "").trim().toLowerCase()).filter(Boolean)
        : [],
      explicitConsentRequired: !!acquisition?.explicit_consent_required,
    },
    installSupported: !!raw.install_supported,
    installReason: String(raw.install_reason || "").trim(),
    installSourceKind: String(raw.install_source_kind || "").trim(),
    installSourceLabel: String(raw.install_source_label || "").trim(),
    installJob: parseInstallJob(raw.install_job),
    localBuildSupported: !!raw.local_build_supported,
    localBuildReason: String(raw.local_build_reason || "").trim(),
    localBuildBackend: String(raw.local_build_backend || "").trim(),
    localBuildRuntime: String(raw.local_build_runtime || "").trim(),
    localBuildCost: isRecord(raw.local_build_cost) ? raw.local_build_cost : undefined,
    localBuildSourceLabel: String(acquisition?.checkpoint_url || raw.local_build_source_label || acquisition?.source_url || "").trim(),
    localBuildMissingTools: Array.isArray(raw.local_build_missing_tools)
      ? raw.local_build_missing_tools.map((value) => String(value || "").trim()).filter(Boolean)
      : [],
    compatibleProviderIds: Array.isArray(raw.compatible_provider_ids)
      ? raw.compatible_provider_ids.map((value) => String(value || "").trim()).filter(Boolean)
      : [],
    acceleratorIds: Array.isArray(raw.accelerator_ids)
      ? raw.accelerator_ids.map((value) => String(value || "").trim()).filter(Boolean)
      : [],
    inputWidth: Number(input?.width ?? 0),
    inputHeight: Number(input?.height ?? 0),
    inputDtype: String(input?.dtype || "").trim(),
    classesSource: String(classes?.source || "").trim(),
    classesCount: Number(classes?.count ?? 0),
    codeLicense: String(license?.code_license || "").trim(),
    weightsLicense: String(license?.weights_license || "").trim(),
    commercialUseStatus: String(license?.commercial_use_status || "").trim(),
    resourceTier: String(raw.resource_tier || "").trim(),
    notes: Array.isArray(raw.notes) ? raw.notes.map((value) => String(value || "").trim()).filter(Boolean) : [],
  };
}

export function readTaskCatalog(
  status: Record<string, unknown> | undefined,
  task: "classification" | "detection" | "segmentation" | "pose" | "palm_detection" | "hand_landmarks",
): VisionTaskCatalog | null {
  if (!status || !isRecord(status)) return null;
  const vision = isRecord(status.vision) ? status.vision : null;
  const taskCatalogs = vision && isRecord(vision.task_catalogs) ? vision.task_catalogs : null;
  const catalog = taskCatalogs && isRecord(taskCatalogs[task]) ? taskCatalogs[task] : null;
  if (!catalog) return null;
  const itemsRaw = Array.isArray(catalog.items) ? catalog.items : [];
  const items = itemsRaw.map(parseCatalogItem).filter((item): item is VisionModelCatalogItem => !!item);
  return {
    task,
    profile: String(catalog.profile || "").trim(),
    items,
  };
}

export function readPalmModels(status: Record<string, unknown> | undefined) {
  return selectPalmModels(task => readTaskCatalog(status, task)?.items);
}

export function PalmModelControls({ models, busy, onInstall }: {
  models: ReturnType<typeof readPalmModels>; busy: boolean; onInstall: (item: VisionModelCatalogItem) => void;
}) {
  const { t } = i18n.useI18n();
  return <>{models.map(({ modelId, item, ready, installing }) => {
    const installable = item?.installSupported && !item.acquisition.explicitConsentRequired
      && (item.availability !== "incompatible" || canRepairPoseArtifact(item));
    return <div className="pipelinesProvisionActions" key={modelId}>
      {ready && item ? <span>{item.displayName} · {t("core.ui.processing_servers.custom_catalog.availability.available")}</span>
        : item && installable ? <button type="button" className="pillButton" disabled={busy || installing}
          onClick={() => onInstall(item)}>{installing ? item.displayName + " · " + t("core.ui.pipelines.panels.yolo.installing_model")
            : t(canRepairPoseArtifact(item) ? "core.ui.pipelines.panels.pose.reinstall_model" : "core.ui.pipelines.panels.yolo.install_model", { model: item.displayName })}</button>
        : <span>{item?.displayName ?? modelId} · {item ? t("core.ui.pipelines.panels.pose.unavailable", { reason: item.availabilityReason })
          : t("core.ui.pipelines.human_motion.unlisted")}</span>}
      {installing && item?.installJob && <VisionPreparationProgress job={item.installJob} />}
      {item?.installJob?.error && <span role="alert">{item.installJob.error}</span>}
    </div>;
  })}</>;
}
