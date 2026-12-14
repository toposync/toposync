import React, { useEffect, useRef, useState } from "react";
import type { HostI18n, Locale, SettingsPanel } from "@toposync/plugin-api";

import { fetchProcessingServerStatus, installProcessingServerVisionModel } from "../api/camerasApi";
import { VisionModelConsentModal } from "./VisionModelConsentModal";
import { useDetectionModelStatus } from "./useDetectionModelStatus";
import { detectorFailureKey, detectorMissingTools, detectorProgress } from "./detectorTranslations";
import {
  canPrepareDetectionModel, findDetectionModel, isActiveDetectionModelInstall,
  isDetectionModelReady, readDetectionModelCatalog, type DetectionModelCatalogItem,
} from "./visionModelCatalog";

type Translate = HostI18n["t"];

export function PrepareDetectionModelButton({ model, serverId, refresh, t, locale, label }: {
  model: DetectionModelCatalogItem;
  serverId: string;
  refresh: () => void;
  t: Translate;
  locale: Locale;
  label: string;
}) {
  const [open, setOpen] = useState(false);
  const [checked, setChecked] = useState(false);
  const [submitting, setSubmitting] = useState(false);
  const [error, setError] = useState<ReturnType<typeof detectorFailureKey> | null>(null);
  const pending = useRef<AbortController | null>(null);
  useEffect(() => () => pending.current?.abort(), [serverId, model.modelId]);
  useEffect(() => {
    setChecked(false);
  }, [serverId, model.modelId, model.displayName, model.localBuildSourceLabel, model.license, model.downloadBytes]);

  function close() {
    if (error) refresh();
    setChecked(false);
    setError(null);
    setOpen(false);
  }

  async function confirm() {
    if (!open || !checked || pending.current) return;
    const controller = new AbortController();
    pending.current = controller;
    setSubmitting(true);
    setError(null);
    try {
      // Another view may have started preparation while the consent dialog was open.
      const payload = await fetchProcessingServerStatus(serverId, AbortSignal.any([controller.signal, AbortSignal.timeout(30000)]), model.modelId);
      if (controller.signal.aborted) return;
      const current = findDetectionModel(readDetectionModelCatalog(payload), model.modelId);
      if (current && canPrepareDetectionModel(current)) {
        if (current.license !== model.license || current.localBuildSourceLabel !== model.localBuildSourceLabel ||
            current.downloadBytes !== model.downloadBytes || current.displayName !== model.displayName) {
          setError("changed");
          setChecked(false);
          return;
        }
        await installProcessingServerVisionModel(serverId, current.modelId, {
          mode: "local_build", acknowledge_upstream_terms: true,
        }, controller.signal);
      }
      if (controller.signal.aborted) return;
      setOpen(false);
      setChecked(false);
      refresh();
    } catch (reason) {
      if (controller.signal.aborted) return;
      setError(detectorFailureKey(reason));
      setChecked(false);
    } finally {
      pending.current = null;
      if (!controller.signal.aborted) setSubmitting(false);
    }
  }

  return <>
    <button type="button" className="primaryButton" disabled={submitting} onClick={() => setOpen(true)}>{label}</button>
    <VisionModelConsentModal
      open={open} serverLabel={serverId === "local" ? t("ext.cameras.detector.local") : serverId}
      modelName={model.displayName} runtimeLabel={model.localBuildRuntime} sourceLabel={model.localBuildSourceLabel}
      license={model.license} downloadBytes={model.downloadBytes}
      checked={checked} submitting={submitting} error={error ? t(`ext.cameras.detector.${error}`) : null} t={t} locale={locale}
      onToggleChecked={setChecked} onClose={close} onConfirm={() => void confirm()}
    />
  </>;
}

function AutomaticDetector({ modelId, serverId, i18n, onRefresh }: {
  modelId: string;
  serverId: string;
  i18n: HostI18n;
  onRefresh: () => void;
}) {
  const { t, locale } = i18n.useI18n();
  const { payload, loading, slow, error, refresh } = useDetectionModelStatus(serverId && modelId ? serverId : null, modelId);
  const model = findDetectionModel(readDetectionModelCatalog(payload), modelId);
  const ready = Boolean(model?.artifactExists && isDetectionModelReady(model));
  const preparing = isActiveDetectionModelInstall(model);
  const failed = model?.installJob?.status === "failed" || model?.installJob?.status === "canceled";
  const state = loading ? "checking" : error ? "unavailable" : ready ? "ready" : preparing ? "preparing"
    : failed ? "failed" : canPrepareDetectionModel(model) ? "missing" : "unsupported";
  const canInstall = canPrepareDetectionModel(model);
  const reviewed = useRef(false);
  useEffect(() => {
    if (ready && !reviewed.current) {
      reviewed.current = true;
      onRefresh();
    }
  }, [ready, onRefresh]);

  const progress = preparing && model ? detectorProgress(model.installJob, t, locale) : "";
  const missingTools = !loading && !error && model && !ready && !preparing
    ? detectorMissingTools(model.localBuildMissingTools, t, locale) : "";
  const message = loading ? t(slow ? "ext.cameras.detector.slow" : "ext.cameras.detector.checking")
    : error ? t(`ext.cameras.detector.${error}`)
    : !model || model.localBuildReason === "catalog_missing" ? t("ext.cameras.detector.unknown")
    : ready ? t("ext.cameras.detector.ready")
    : preparing ? t("ext.cameras.detector.progress")
    : model.installJob?.status === "canceled" ? t("ext.cameras.detector.canceled")
    : model.localBuildReason === "builder_path_too_long" ? t("ext.cameras.detector.longPath")
    : failed ? t(`ext.cameras.detector.${detectorFailureKey(model.installJob?.error)}`)
    : model.localBuildReason === "insufficient_disk_space" ? t("ext.cameras.detector.storage")
    : canInstall ? t("ext.cameras.detector.missing") : t("ext.cameras.detector.unsupported");

  return <div className="cameraPipelineModelNotice isAttention" data-detector-state={state} data-detector-phase={model?.installJob?.phase}>
    <div role="status" aria-live="polite" style={{ minBlockSize: "2lh" }}>
      {message}{progress && ` ${progress}`}{missingTools && ` ${missingTools}`}
    </div>
    <div className="rowWrap" style={{ minBlockSize: 40 }}>
      {model && canInstall && <PrepareDetectionModelButton
        model={model} serverId={serverId} t={t} locale={locale} refresh={refresh}
        label={failed ? t("ext.cameras.detector.retry") : serverId === "local"
          ? t("ext.cameras.detector.action") : t("ext.cameras.detector.remoteAction", { server: serverId })}
      />}
      {!loading && !preparing && <button type="button" className="chipButton"
        onClick={ready || !modelId || !serverId ? onRefresh : refresh}>{t("ext.cameras.detector.refresh")}</button>}
    </div>
  </div>;
}

export function createAutomaticPreparation(i18n: HostI18n): NonNullable<SettingsPanel["renderAutomaticPreparation"]> {
  return ({ issue, onRefresh }) => {
    if (issue.operator !== "vision.detect" ||
        !["vision_model_artifact_missing", "vision_model_unresolved"].includes(issue.code)) return null;
    return <AutomaticDetector key={JSON.stringify([issue.processing_server_id, issue.model_id])}
      serverId={issue.processing_server_id} modelId={issue.model_id || ""} i18n={i18n} onRefresh={onRefresh} />;
  };
}
