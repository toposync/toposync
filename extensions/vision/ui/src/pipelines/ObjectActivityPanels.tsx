import React from "react";
import { useManualPanel } from "../../../../../frontend/packages/pipeline-ui/ManualPanel";
import { PipelinesNumberInput } from "../../../../../frontend/packages/pipeline-ui/PipelinesNumberInput";

export function FilterSizeConfigCard() {
  const { i18n, config, onUpdateConfig } = useManualPanel();
  const { locale } = i18n.useI18n();
  const text = (pt: string, en: string) => locale.startsWith("pt") ? pt : en;
  return <div className="pipelinesOperatorConfigCard">
    {(["min_long_px", "min_short_px"] as const).map(field => <label key={field} className="pipelinesLabel">
      <span>{field === "min_long_px" ? text("Mínimo do lado maior (px)", "Minimum long side (px)")
        : text("Mínimo do lado menor (px)", "Minimum short side (px)")}</span>
      <PipelinesNumberInput className="pipelinesInput" min={0} max={16384} step={1} value={Number(config[field] ?? (field === "min_long_px" ? 100 : 0))}
        onChange={value => onUpdateConfig(previous => ({ ...previous, [field]: value }))} />
    </label>)}
    <div className="pipelinesStepHint">{text("O valor zero desativa o limite daquele lado.", "Zero disables the limit for that side.")}</div>
  </div>;
}

export function TrackedObjectActivityCard() {
  const { i18n, cameras = [], config, onUpdateConfig } = useManualPanel();
  const { locale } = i18n.useI18n();
  const text = (pt: string, en: string) => locale.startsWith("pt") ? pt : en;
  const scope = (config.scope ?? {}) as { camera_ids?: string[] };
  const cameraIds = Array.isArray(scope.camera_ids) ? scope.camera_ids : [];
  const update = (patch: Record<string, unknown>) => onUpdateConfig(previous => ({ ...previous, ...patch }));
  return <div className="pipelinesOperatorConfigCard">
    <div className="pipelinesStepHint">{text("Use o mesmo objetivo, tipo e escopo do registro de ocorrências.",
      "Match the objective, kind and scope of the occurrence recorder.")}</div>
    <label className="pipelinesLabel">
      <span>{text("Identificador do objetivo", "Objective identifier")}</span>
      <input className="pipelinesInput" value={String(config.objective_id ?? "")}
        onChange={event => update({ objective_id: event.target.value })} />
    </label>
    <label className="pipelinesLabel">
      <span>{text("Tipo de ocorrência", "Occurrence kind")}</span>
      <input className="pipelinesInput" value={String(config.kind ?? "")}
        onChange={event => update({ kind: event.target.value })} />
    </label>
    <fieldset className="pipelinesLabel">
      <legend>{text("Câmeras do escopo", "Cameras in scope")}</legend>
      {Array.from(new Set([...cameras.map(camera => camera.id), ...cameraIds])).map(id => (
        <label key={id}>
          <input type="checkbox" checked={cameraIds.includes(id)} onChange={event => update({
            scope: { ...scope, camera_ids: event.target.checked ? [...cameraIds, id] : cameraIds.filter(item => item !== id) },
          })} />
          {cameras.find(camera => camera.id === id)?.name || id}
        </label>
      ))}
    </fieldset>
    <label className="pipelinesLabel">
      <span>{text("Máximo de objetos ativos", "Maximum active objects")}</span>
      <PipelinesNumberInput className="pipelinesInput" min={1} max={4096} step={1}
        value={Number(config.maximum_active_members ?? 256)} onChange={value => update({ maximum_active_members: value })} />
    </label>
  </div>;
}
