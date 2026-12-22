import React from "react";
import { NumberField, prefix } from "../../../../../frontend/packages/pipeline-ui/HumanMotionField";
import { useManualPanel } from "../../../../../frontend/packages/pipeline-ui/ManualPanel";

export function GestureConfigCard(): React.ReactElement {
  const { i18n, config, onUpdateConfig, showAdvanced, editors: { contexts } } = useManualPanel();
  const { t } = i18n.useI18n();
  const set = (name: string, value: unknown) => onUpdateConfig(previous => ({ ...previous, [name]: value }));
  return <div className="pipelinesOperatorConfigCard pipelinesHumanMotionCard">
    <p className="pipelinesStepHint">{t(`${prefix}gesture_help`)}</p>
    <p className="pipelinesStepHint">{t(`${prefix}wave_timing`)}</p>
    <label className="pipelinesCheckboxRow"><span>{t(`${prefix}enabled`)}</span>
      <input type="checkbox" checked={config.enabled !== false} onChange={event => set("enabled", event.target.checked)} />
    </label>
    <label className="pipelinesLabel"><span>{t(`${prefix}output`)}</span>
      <select className="pipelinesSelect" value={String(config.output_mode ?? "annotate")} onChange={event => set("output_mode", event.target.value)}>
        <option value="annotate">{t(`${prefix}annotate`)}</option>
        <option value="events">{t(`${prefix}events`)}</option>
      </select>
    </label>
    <p className="pipelinesStepHint">{t(`${prefix}no_physical_actions`)}</p>
    <NumberField label={t(`${prefix}minimum_duration`)} value={Number(config.minimum_duration_seconds ?? .4)} minimum={.05} maximum={10} onChange={value => set("minimum_duration_seconds", value)} />
    <NumberField label={t(`${prefix}release`)} value={Number(config.release_seconds ?? .3)} minimum={0} maximum={10} onChange={value => set("release_seconds", value)} />
    {showAdvanced && <>
      <NumberField label={t(`${prefix}cooldown`)} value={Number(config.cooldown_seconds ?? 1)} minimum={0} maximum={60} onChange={value => set("cooldown_seconds", value)} />
      <NumberField label={t(`${prefix}gap`)} value={Number(config.maximum_gap_seconds ?? 1)} minimum={.1} maximum={30} onChange={value => set("maximum_gap_seconds", value)} />
      <NumberField label={t(`${prefix}score`)} value={Number(config.minimum_landmark_score ?? .6)} minimum={0} maximum={1} onChange={value => set("minimum_landmark_score", value)} />
      <NumberField label={t(`${prefix}frame_age_seconds`)} value={Number(config.maximum_frame_age_seconds ?? 2)} minimum={.1} maximum={30} onChange={value => set("maximum_frame_age_seconds", value)} />
      <NumberField label={t(`${prefix}wave_window`)} value={Number(config.wave_window_seconds ?? 2)} minimum={.3} maximum={10} onChange={value => set("wave_window_seconds", value)} />
      <NumberField label={t(`${prefix}wave_reversals`)} value={Number(config.wave_minimum_reversals ?? 2)} minimum={2} maximum={6} step={1} onChange={value => set("wave_minimum_reversals", value)} />
    </>}
  </div>;
}
