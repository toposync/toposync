import React from "react";

import type { HostI18n, Locale } from "@toposync/plugin-api";

import { SubModal } from "../ui/SubModal";
import { formatDetectorDownloadSize } from "./detectorTranslations";

type TranslateFn = ReturnType<HostI18n["useI18n"]>["t"];

function downloadHost(raw: string): string {
  try {
    const url = new URL(raw);
    return ["https:", "http:"].includes(url.protocol) ? url.hostname : "";
  } catch {
    return "";
  }
}

export function VisionModelConsentModal({
  open,
  serverLabel,
  modelName,
  runtimeLabel,
  sourceLabel,
  license,
  downloadBytes,
  checked,
  submitting,
  error,
  t,
  locale,
  onToggleChecked,
  onClose,
  onConfirm,
}: {
  open: boolean;
  serverLabel: string;
  modelName: string;
  runtimeLabel: string;
  sourceLabel: string;
  license?: string;
  downloadBytes?: number | null;
  checked: boolean;
  submitting: boolean;
  error: string | null;
  t: TranslateFn;
  locale: Locale;
  onToggleChecked: (checked: boolean) => void;
  onClose: () => void;
  onConfirm: () => void;
}): React.ReactElement | null {
  if (!open) return null;
  const source = downloadHost(sourceLabel);
  const size = formatDetectorDownloadSize(downloadBytes ?? 0, locale);
  return (
    <SubModal
      open={open}
      title={t("ext.cameras.detector.title")}
      closeLabel={t("core.actions.close", {}, "Close")}
      onClose={() => (submitting ? undefined : onClose())}
      panelStyle={{ width: "min(560px, calc(100vw - 28px))" }}
    >
      <div className="settingsPanel">
        {error ? <div role="alert" className="errorText">{error}</div> : null}
        <div>{t("ext.cameras.detector.explain")}</div>
        <div className="settingsList">
          <div className="settingsListItem">
            <span className="settingsListTitle">{t("ext.cameras.detector.destination")}</span>
            <span className="settingsListMeta">{serverLabel}</span>
          </div>
          <div className="settingsListItem">
            <span className="settingsListTitle">{t("ext.cameras.pipeline_preset.model.label", {}, "Detection model")}</span>
            <span className="settingsListMeta">{modelName}</span>
          </div>
          {size ? <div className="settingsListItem">
            <span className="settingsListTitle">{t("ext.cameras.detector.size")}</span>
            <span className="settingsListMeta">{size}</span>
          </div> : null}
          {source && <div className="settingsListItem">
            <span className="settingsListTitle">{t("ext.cameras.detector.source")}</span>
            <span className="settingsListMeta" style={{overflowWrap: "anywhere"}}>{source}</span>
          </div>}
          {license && <div className="settingsListItem">
            <span className="settingsListTitle">{t("ext.cameras.detector.terms")}</span>
            <span className="settingsListMeta" style={{whiteSpace: "normal", overflowWrap: "anywhere"}}>{license}</span>
          </div>}
        </div>
        {runtimeLabel && <details><summary>{t("ext.cameras.detector.details")}</summary>{runtimeLabel}</details>}
        <label className="formChoice">
          <input
            type="checkbox"
            checked={checked}
            disabled={submitting}
            onChange={(event) => onToggleChecked(event.target.checked)}
          />
          {t("ext.cameras.detector.consent")}
        </label>
        <div className="rowWrap" style={{ justifyContent: "flex-end" }}>
          <button className="chipButton" type="button" disabled={submitting} onClick={onClose}>
            {t("core.actions.cancel", {}, "Cancel")}
          </button>
          <button className="primaryButton" type="button" disabled={!checked || submitting} onClick={onConfirm}>
            {submitting
              ? t("ext.cameras.pipeline_preset.model.preparing", {}, "Preparing...")
              : t("ext.cameras.pipeline_preset.model.prepare_auto", {}, "Download and prepare automatically")}
          </button>
        </div>
      </div>
    </SubModal>
  );
}
