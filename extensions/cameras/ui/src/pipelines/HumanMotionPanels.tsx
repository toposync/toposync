import React from "react";
import { NumberField, prefix } from "../../../../../frontend/packages/pipeline-ui/HumanMotionField";
import { useManualPanel } from "../../../../../frontend/packages/pipeline-ui/ManualPanel";

export function PersonGroundConfigCard(): React.ReactElement {
  const { i18n, config, onUpdateConfig, showAdvanced, editors: { contexts } } = useManualPanel();
  const { t } = i18n.useI18n();
  const mapping = config.mapping && typeof config.mapping === "object" ? config.mapping as Record<string, unknown> : {};
  const set = (name: string, value: unknown) => onUpdateConfig(previous => ({ ...previous, [name]: value }));
  const minimum = Number(config.height_min_meters ?? .8);
  const maximum = Number(config.height_max_meters ?? 2.2);
  return <div className="pipelinesOperatorConfigCard pipelinesHumanMotionCard">
    <p className="pipelinesStepHint">{t(`${prefix}ground_help`)}</p>
    <label className="pipelinesCheckboxRow"><span>{t(`${prefix}enabled`)}</span>
      <input type="checkbox" checked={config.enabled !== false} onChange={event => set("enabled", event.target.checked)} />
    </label>
    <label className="pipelinesLabel"><span>{t(`${prefix}composition`)}</span>
      <select className="pipelinesSelect" value={String(mapping.composition_id ?? "")} onChange={event => onUpdateConfig(previous => ({
        ...previous, mapping: { ...(previous.mapping as Record<string, unknown> ?? {}), composition_id: event.target.value },
      }))}>
        <option value="">{t(`${prefix}composition_from_camera`)}</option>
        {(contexts?.compositions ?? []).map(composition => <option key={composition.id} value={composition.id}>{composition.name}</option>)}
        {mapping.composition_id && !contexts?.compositions.some(item => item.id === mapping.composition_id)
          ? <option value={String(mapping.composition_id)}>{t(`${prefix}saved_composition`, { id: String(mapping.composition_id) })}</option> : null}
      </select>
    </label>
    <p className="pipelinesStepHint">{t(`${prefix}metric_help`)}</p>
    <label className="pipelinesCheckboxRow"><span>{t(`${prefix}complete_feet`)}</span>
      <input type="checkbox" checked={config.complete_hidden_feet === true} onChange={event => set("complete_hidden_feet", event.target.checked)} />
    </label>
    <p className="pipelinesStepHint">{t(`${prefix}completion_help`)}</p>
    <NumberField label={t(`${prefix}height_min`)} value={minimum} minimum={.4} maximum={2.5} onChange={value => set("height_min_meters", value)} />
    <NumberField label={t(`${prefix}height_max`)} value={maximum} minimum={.4} maximum={2.5} onChange={value => set("height_max_meters", value)} />
    {minimum > maximum && <p className="pipelinesInlineError" role="status">{t(`${prefix}height_order`)}</p>}
    <p className="pipelinesStepHint">{t(`${prefix}height_help`)}</p>
    {showAdvanced && <>
      <NumberField label={t(`${prefix}history`)} value={Number(config.maximum_history_seconds ?? .8)} minimum={.05} maximum={3} onChange={value => set("maximum_history_seconds", value)} />
      <NumberField label={t(`${prefix}score`)} value={Number(config.minimum_model_score ?? .65)} minimum={0} maximum={1} onChange={value => set("minimum_model_score", value)} />
      <NumberField label={t(`${prefix}frame_age_ms`)} value={Number(config.maximum_frame_age_ms ?? 750)} minimum={1} maximum={5000} step={50} onChange={value => set("maximum_frame_age_ms", value)} />
    </>}
  </div>;
}

export function PointingConfigCard(): React.ReactElement {
  const { i18n, config, onUpdateConfig, showAdvanced, editors: { contexts } } = useManualPanel();
  const { t } = i18n.useI18n();
  const set = (name: string, value: unknown) => onUpdateConfig(previous => ({ ...previous, [name]: value }));
  return <div className="pipelinesOperatorConfigCard pipelinesHumanMotionCard">
    <p className="pipelinesStepHint">{t(`${prefix}pointing_help`)}</p>
    <label className="pipelinesCheckboxRow"><span>{t(`${prefix}enabled`)}</span>
      <input type="checkbox" checked={config.enabled !== false} onChange={event => set("enabled", event.target.checked)} />
    </label>
    <label className="pipelinesLabel"><span>{t(`${prefix}pointing_arm`)}</span>
      <select className="pipelinesSelect" value={String(config.arm ?? "auto")} onChange={event => set("arm", event.target.value)}>
        <option value="auto">{t(`${prefix}arm_auto`)}</option>
        <option value="gesture">{t(`${prefix}arm_gesture`)}</option>
        <option value="left">{t(`${prefix}arm_left`)}</option>
        <option value="right">{t(`${prefix}arm_right`)}</option>
      </select>
    </label>
    <label className="pipelinesLabel"><span>{t(`${prefix}ray_method`)}</span>
      <select className="pipelinesSelect" value={String(config.ray_method ?? "forearm")} onChange={event => set("ray_method", event.target.value)}>
        <option value="forearm">{t(`${prefix}ray_forearm`)}</option>
        <option value="head_index">{t(`${prefix}ray_head_index`)}</option>
      </select>
    </label>
    {config.ray_method === "head_index" && <p className="pipelinesStepHint">{t(`${prefix}head_index_hint`)}</p>}
    <NumberField label={t(`${prefix}pointing_distance`)} value={Number(config.maximum_distance_meters ?? 20)} minimum={.1} maximum={100} step={1} onChange={value => set("maximum_distance_meters", value)} />
    <p className="pipelinesStepHint">{t(`${prefix}pointing_limits`)}</p>
    {showAdvanced && <>
      <NumberField label={t(`${prefix}pointing_cone`)} value={Number(config.cone_half_angle_degrees ?? 12)} minimum={5} maximum={30} step={1} onChange={value => set("cone_half_angle_degrees", value)} />
      <NumberField label={t(`${prefix}reprojection`)} value={Number(config.maximum_reprojection_error ?? .02)} minimum={.001} maximum={.03} step={.001} onChange={value => set("maximum_reprojection_error", value)} />
      <NumberField label={t(`${prefix}score`)} value={Number(config.minimum_model_score ?? .65)} minimum={0} maximum={1} onChange={value => set("minimum_model_score", value)} />
      <NumberField label={t(`${prefix}frame_age_ms`)} value={Number(config.maximum_frame_age_ms ?? 750)} minimum={1} maximum={5000} step={50} onChange={value => set("maximum_frame_age_ms", value)} />
    </>}
  </div>;
}
