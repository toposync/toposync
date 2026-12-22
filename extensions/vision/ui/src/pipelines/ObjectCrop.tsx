import React from "react";
import { PipelinesNumberInput } from "../../../../../frontend/packages/pipeline-ui/PipelinesNumberInput";
import { textConfigValue } from "../../../../../frontend/packages/pipeline-ui/format";
import { useManualPanel } from "../../../../../frontend/packages/pipeline-ui/ManualPanel";

export function ObjectCropConfigCard() {
  const { config, showAdvanced, onUpdateConfig, i18n } = useManualPanel();
  const { t } = i18n.useI18n();
  const paddingRatio = Number((config as any).padding_ratio ?? 0.08);
  const minCropSizePx = Number((config as any).min_crop_size_px ?? 8);
  const bboxField = textConfigValue((config as any).bbox_field, "subject.bbox01");
  const cropCloseFrames = Boolean((config as any).crop_close_frames ?? false);

  const clamp = (value: number, min: number, max: number, fallback: number) => {
    if (!Number.isFinite(value)) return fallback;
    return Math.max(min, Math.min(max, value));
  };

  return (
    <div className="pipelinesOperatorConfigCard">
      <div className="pipelinesScalarGrid" style={{ marginTop: 8 }}>
        <label className="pipelinesLabel pipelinesScalarLabel">
          <span>{t("core.ui.pipelines.panels.object_crop.padding")}</span>
          <PipelinesNumberInput
            className="pipelinesInput"
            min={0}
            max={0.5}
            step={0.01}
            value={clamp(paddingRatio, 0, 0.5, 0.08)}
            onChange={(nextValue) => onUpdateConfig((prev) => ({ ...prev, padding_ratio: clamp(nextValue, 0, 0.5, 0.08) }))}
          />
        </label>

        <label className="pipelinesLabel pipelinesScalarLabel">
          <span>{t("core.ui.pipelines.panels.object_crop.min_crop_size_px")}</span>
          <PipelinesNumberInput
            className="pipelinesInput"
            min={1}
            max={4096}
            step={1}
            value={clamp(minCropSizePx, 1, 4096, 8)}
            onChange={(nextValue) => onUpdateConfig((prev) => ({ ...prev, min_crop_size_px: clamp(nextValue, 1, 4096, 8) }))}
          />
        </label>
      </div>
      <div className="pipelinesStepHint" style={{ marginTop: 8 }}>
        {t("core.ui.pipelines.panels.object_crop.hint")}
      </div>

      {showAdvanced ? (
        <>
          <div className="sectionDivider" />

          <label className="pipelinesLabel">
            <span>{t("core.ui.pipelines.panels.object_crop.bbox_field")}</span>
            <input
              className="pipelinesInput"
              type="text"
              value={bboxField}
              onChange={(event) => onUpdateConfig((prev) => ({ ...prev, bbox_field: event.target.value }))}
            />
          </label>

          <label className="pipelinesLabel">
            <span>{t("core.ui.pipelines.panels.object_crop.crop_close_frames")}</span>
            <input
              type="checkbox"
              checked={cropCloseFrames}
              onChange={(event) => onUpdateConfig((prev) => ({ ...prev, crop_close_frames: event.target.checked }))}
            />
          </label>
        </>
      ) : null}
    </div>
  );
}
