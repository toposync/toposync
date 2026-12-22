import React, { useEffect, useMemo, useState } from "react";

import type { HostI18n, Locale } from "@toposync/plugin-api";

import type { ProcessingServer } from "../types";
import { PrepareDetectionModelButton } from "./DetectionModelPreparation";
import { useDetectionModelStatus } from "./useDetectionModelStatus";
import { detectorFailureKey, detectorMissingTools, detectorProgress, detectorReason } from "./detectorTranslations";
import {
  DEFAULT_DETECTION_MODEL_ID,
  DEFAULT_DETECTION_MODEL_NAME,
  canPrepareDetectionModel,
  findDetectionModel,
  isActiveDetectionModelInstall,
  isDetectionModelReady,
  readDetectionModelCatalog,
  type DetectionModelCatalogItem,
} from "./visionModelCatalog";

type TranslateFn = ReturnType<HostI18n["useI18n"]>["t"];

function normalizeServerId(value: string | null | undefined): string {
  return String(value || "local").trim().toLowerCase() || "local";
}

function serverLabel(server: ProcessingServer): string {
  const id = normalizeServerId(server.id);
  const name = String(server.name || "").trim();
  return name ? `${name} (${id})` : id;
}

function processingServerLabel(serverId: string, servers: ProcessingServer[], t: TranslateFn): string {
  const normalized = normalizeServerId(serverId);
  if (normalized === "local") return t("ext.cameras.settings.ingest.host.local", {}, "Main environment");
  const server = servers.find((item) => normalizeServerId(item.id) === normalized);
  return server ? serverLabel(server) : normalized;
}

function modelAvailabilityLabel(item: DetectionModelCatalogItem, t: TranslateFn): string {
  if (isDetectionModelReady(item)) return t("ext.cameras.pipeline_preset.model.state.ready", {}, "ready");
  if (isActiveDetectionModelInstall(item) || item.availability === "preparing") {
    return t("ext.cameras.pipeline_preset.model.state.preparing", {}, "preparing");
  }
  if (item.availability === "incompatible") return t("ext.cameras.pipeline_preset.model.state.incompatible", {}, "incompatible");
  return t("ext.cameras.pipeline_preset.model.state.needs_prepare", {}, "needs preparation");
}

function modelOptionLabel(item: DetectionModelCatalogItem, t: TranslateFn): string {
  const badges = [modelAvailabilityLabel(item, t)];
  if (item.recommended) badges.unshift(t("ext.cameras.pipeline_preset.model.badge.recommended", {}, "recommended"));
  return `${item.displayName} (${badges.join(", ")})`;
}

function modelArtifactLabel(item: DetectionModelCatalogItem | null, t: TranslateFn): string {
  if (!item) {
    return t("ext.cameras.pipeline_preset.model.artifact.unknown", {}, "Artifact status unavailable");
  }
  if (isDetectionModelReady(item) || item.artifactExists) {
    return t("ext.cameras.pipeline_preset.model.artifact.ready", {}, "Artifact present");
  }
  if (item.availability === "incompatible") {
    return t("ext.cameras.pipeline_preset.model.artifact.incompatible", {}, "Incompatible with this server");
  }
  return t("ext.cameras.pipeline_preset.model.artifact.missing", {}, "Artifact missing");
}

function modelPreparationLabel(item: DetectionModelCatalogItem | null, t: TranslateFn, locale: Locale): string {
  if (!item) {
    return t(
      "ext.cameras.pipeline_preset.model.preparation.unavailable",
      { reason: detectorReason("", t) },
      "Automatic preparation is unavailable: {{reason}}.",
    );
  }
  if (isDetectionModelReady(item)) {
    return t("ext.cameras.pipeline_preset.model.preparation.not_needed", {}, "No preparation needed.");
  }
  if (isActiveDetectionModelInstall(item) || item.availability === "preparing") {
    return t(
      "ext.cameras.pipeline_preset.model.preparation.in_progress",
      { progress: detectorProgress(item.installJob, t, locale) },
      "Preparation is running. {{progress}}",
    );
  }
  if (canPrepareDetectionModel(item)) {
    return t(
      "ext.cameras.pipeline_preset.model.preparation.available",
      {},
      "Automatic preparation is available on this server.",
    );
  }
  return t(
    "ext.cameras.pipeline_preset.model.preparation.unavailable",
    { reason: detectorReason(item.localBuildReason, t) },
    "Automatic preparation is unavailable: {{reason}}.",
  );
}

export function useRecipeProcessing(
  open: boolean, processingServers: ProcessingServer[], t: TranslateFn, locale: Locale, creating: boolean,
) {
  const formId = React.useId();
  const [processingServerId, setProcessingServerId] = useState("local");
  const [modelId, setModelId] = useState(DEFAULT_DETECTION_MODEL_ID);
  const [modelDetailsOpen, setModelDetailsOpen] = useState(false);

  useEffect(() => {
    setProcessingServerId("local");
    setModelId(DEFAULT_DETECTION_MODEL_ID);
    setModelDetailsOpen(false);
  }, [open]);
  const normalizedProcessingServerId = normalizeServerId(processingServerId);
  const { payload: modelStatusPayload, error: modelStatusError, loading: modelStatusLoading, refresh: refreshModels } =
    useDetectionModelStatus(open ? normalizedProcessingServerId : null);
  const detectionModels = useMemo(() => readDetectionModelCatalog(modelStatusPayload), [modelStatusPayload]);
  const selectedModel = findDetectionModel(detectionModels, modelId);
  const selectedModelReady = isDetectionModelReady(selectedModel);

  const selectedServerLabel = processingServerLabel(normalizedProcessingServerId, processingServers, t);
  const selectedModelName = selectedModel?.displayName || modelId || DEFAULT_DETECTION_MODEL_NAME;
  const selectedModelId = selectedModel?.modelId || modelId || DEFAULT_DETECTION_MODEL_ID;
  const selectedModelReason = selectedModel ? detectorReason(selectedModel.localBuildReason, t) : "";
  const selectedModelMissingTools = selectedModel?.localBuildMissingTools ?? [];
  const modelStatusHasPayload = Boolean(modelStatusPayload);
  const modelStatusUnavailable = Boolean(modelStatusError && !modelStatusHasPayload && !selectedModelReady);
  const modelStatusWaiting = Boolean(!modelStatusHasPayload && !modelStatusError);
  const showModelReadinessNotice = modelStatusWaiting || modelStatusUnavailable || !selectedModelReady;
  const modelReadinessStatus = modelStatusWaiting
    ? t("core.ui.loading", {}, "Loading...")
    : modelStatusUnavailable
      ? t(
          "ext.cameras.pipeline_preset.model.status_unavailable",
          { server: selectedServerLabel },
          "Could not load model status from {{server}}.",
        )
      : selectedModelReady
        ? t(
            "ext.cameras.pipeline_preset.model.ready",
            { model: selectedModelName, server: selectedServerLabel },
            "{{model}} is ready on {{server}}.",
          )
        : isActiveDetectionModelInstall(selectedModel)
          ? t(
              "ext.cameras.pipeline_preset.model.preparing_status",
              { model: selectedModelName, progress: selectedModel ? detectorProgress(selectedModel.installJob, t, locale) : "" },
              "{{model}} is being prepared. {{progress}}",
            )
          : canPrepareDetectionModel(selectedModel)
            ? t(
                "ext.cameras.pipeline_preset.model.missing_actionable",
                { model: selectedModelName, server: selectedServerLabel },
                "{{model}} needs preparation on {{server}} before this recipe can create a pipeline.",
              )
            : t(
                "ext.cameras.pipeline_preset.model.missing_manual",
                { model: selectedModelName, server: selectedServerLabel, reason: selectedModelReason },
                "{{model}} is not ready on {{server}} and automatic preparation is unavailable: {{reason}}.",
              );

  const fields = <details open={(showModelReadinessNotice && !modelStatusWaiting) || undefined}>
    <summary style={{ cursor: "pointer", lineHeight: 1.6 }}>
      {locale.startsWith("pt") ? "Processamento" : "Processing"} · {modelStatusWaiting
        ? t("ext.cameras.pipeline_preset.model.notice_checking")
        : selectedModelReady ? selectedModelName : selectedServerLabel}
    </summary>
    <div style={{ display: "grid", gap: 16, paddingTop: 12 }}>
      <div className="field">
        <label className="label" htmlFor={`${formId}-processing-server`}>{t("ext.cameras.pipeline_preset.processing_server", {}, "Processing server")}</label>
        <select id={`${formId}-processing-server`} className="input" value={processingServerId} onChange={(event) => {
          setProcessingServerId(event.target.value);
        }} disabled={creating}>
          <option value="local">{t("ext.cameras.settings.ingest.host.local", {}, "Main environment")}</option>
          {processingServers
            .filter((server) => normalizeServerId(server.id) !== "local")
            .map((server) => {
              const id = normalizeServerId(server.id);
              return (
                <option key={id} value={id}>
                  {serverLabel(server)}
                </option>
              );
            })}
        </select>
      </div>
      <div className="field">
        <label className="label" htmlFor={`${formId}-model-label`}>{t("ext.cameras.pipeline_preset.model.label", {}, "Detection model")}</label>
        <div className="cameraPipelineModelSelectRow">
          <select id={`${formId}-model-label`}
            className="input"
            value={selectedModelId}
            onChange={(event) => {
              setModelId(event.target.value);
            }}
            disabled={creating}
          >
            {!selectedModel && <option value={selectedModelId} disabled>{selectedModelId}</option>}
            {detectionModels.map((item) => (
              <option key={item.modelId} value={item.modelId}>
                {modelStatusHasPayload ? modelOptionLabel(item, t) : item.displayName}
              </option>
            ))}
          </select>
          <button
            className={`iconButton${modelDetailsOpen ? " iconButtonPrimary" : ""}`}
            type="button"
            aria-label={
              modelDetailsOpen
                ? t("ext.cameras.pipeline_preset.model.details_hide", {}, "Hide model details")
                : t("ext.cameras.pipeline_preset.model.details_show", {}, "Show model details")
            }
            title={
              modelDetailsOpen
                ? t("ext.cameras.pipeline_preset.model.details_hide", {}, "Hide model details")
                : t("ext.cameras.pipeline_preset.model.details_show", {}, "Show model details")
            }
            onClick={() => setModelDetailsOpen((value) => !value)}
            disabled={creating || !modelStatusHasPayload}
          >
            <i className="fa-solid fa-circle-info" aria-hidden="true" />
          </button>
        </div>
        {showModelReadinessNotice ? (
          <div className={`cameraPipelineModelNotice${modelStatusWaiting ? "" : " isAttention"}`} role="status">
            <div className="cameraPipelineModelNoticeMain">
              <span className="cameraPipelineModelNoticeIcon" aria-hidden="true">
                <i
                  className={`fa-solid ${
                    modelStatusWaiting || isActiveDetectionModelInstall(selectedModel)
                      ? "fa-circle-notch"
                      : "fa-triangle-exclamation"
                  }`}
                />
              </span>
              <div>
                <div className="settingsListTitle">
                  {modelStatusWaiting
                    ? t("ext.cameras.pipeline_preset.model.notice_checking", {}, "Checking model")
                    : isActiveDetectionModelInstall(selectedModel)
                      ? t("ext.cameras.pipeline_preset.model.notice_preparing", {}, "Preparing model")
                      : modelStatusUnavailable
                        ? t(
                            "ext.cameras.pipeline_preset.model.notice_unavailable",
                            {},
                            "Model status unavailable",
                          )
                        : t("ext.cameras.pipeline_preset.model.notice_required", {}, "Detection model required")}
                </div>
                <div className="settingsStatusMuted">{modelReadinessStatus}</div>
              </div>
            </div>
            {modelStatusError ? <div className="errorText">{t(`ext.cameras.detector.${modelStatusError}`)}</div> : null}
            {selectedModel?.installJob?.error ? <div className="errorText">{t(`ext.cameras.detector.${detectorFailureKey(selectedModel.installJob.error)}`)}</div> : null}
            {!selectedModelReady && selectedModelMissingTools.length ? (
              <div className="settingsStatusMuted">
                {detectorMissingTools(selectedModelMissingTools, t, locale)}
              </div>
            ) : null}
            {modelStatusHasPayload && !selectedModelReady && selectedModel && !canPrepareDetectionModel(selectedModel) && !isActiveDetectionModelInstall(selectedModel) ? (
              <div className="settingsStatusMuted">
                {t(
                  "ext.cameras.pipeline_preset.model.manual_next_step",
                  {},
                  "Choose another ready model, use another processing server, or prepare the model manually in the detection operator.",
                )}
              </div>
            ) : null}
            <div className="rowWrap">
              {selectedModel && canPrepareDetectionModel(selectedModel) && <PrepareDetectionModelButton
                key={JSON.stringify([normalizedProcessingServerId, selectedModel.modelId])}
                model={selectedModel} serverId={normalizedProcessingServerId}
                refresh={refreshModels} t={t} locale={locale} label={locale.startsWith("pt") ? "Baixar e preparar" : "Download and prepare"} />}
              {!modelStatusWaiting ? (
                <button className="chipButton" type="button" disabled={modelStatusLoading || creating} onClick={refreshModels}>
                  {t("ext.cameras.pipeline_preset.model.refresh", {}, "Refresh models")}
                </button>
              ) : null}
            </div>
          </div>
        ) : null}
        {modelDetailsOpen && modelStatusHasPayload ? (
          <div className="cameraPipelineModelDetails">
            <div className="settingsList" role="list">
              <div className="settingsListItem" role="listitem">
                <span className="settingsListTitle">
                  {t("ext.cameras.pipeline_preset.model.selected_server", {}, "Selected server")}
                </span>
                <span className="settingsListMeta">{selectedServerLabel}</span>
              </div>
              <div className="settingsListItem" role="listitem">
                <span className="settingsListTitle">
                  {t("ext.cameras.pipeline_preset.model.selected_model", {}, "Selected model")}
                </span>
                <span className="settingsListMeta">
                  {selectedModelName} ({selectedModelId})
                </span>
              </div>
              <div className="settingsListItem" role="listitem">
                <span className="settingsListTitle">{t("ext.cameras.pipeline_preset.model.artifact", {}, "Artifact")}</span>
                <span className="settingsListMeta">{modelArtifactLabel(selectedModel, t)}</span>
              </div>
              <div className="settingsListItem" role="listitem">
                <span className="settingsListTitle">
                  {t("ext.cameras.pipeline_preset.model.preparation", {}, "Preparation")}
                </span>
                <span className="settingsListMeta">{modelPreparationLabel(selectedModel, t, locale)}</span>
              </div>
            </div>
            {!showModelReadinessNotice && selectedModel?.installJob?.error ? (
              <div className="errorText">{t(`ext.cameras.detector.${detectorFailureKey(selectedModel.installJob.error)}`)}</div>
            ) : null}
            {!showModelReadinessNotice ? (
              <div className="rowWrap">
                <button className="chipButton" type="button" disabled={modelStatusLoading || creating} onClick={refreshModels}>
                  {t("ext.cameras.pipeline_preset.model.refresh", {}, "Refresh models")}
                </button>
              </div>
            ) : null}
          </div>
        ) : null}
      </div>
    </div>
  </details>;
  return {
    fields, processingServerId, modelId: selectedModelId,
    categories: selectedModel?.categories ?? [],
    ready: Boolean(modelStatusHasPayload && !modelStatusError && selectedModelReady),
  };
}
