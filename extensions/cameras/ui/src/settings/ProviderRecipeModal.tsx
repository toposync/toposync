import React, { useState } from "react";
import type { HostI18n } from "@toposync/plugin-api";
import { createCameraPipelinePreset, type CameraProvider } from "../api/camerasApi";
import { ProviderSelector, splitLabels } from "../pipelines/CameraProviderPanel";
import type { CameraConfig, CameraContextComposition, CameraSourceConfig, ProcessingServer } from "../types";
import { SubModal } from "../ui/SubModal";
import { mappedForSource, recipeCreationError, recipeTitle } from "./cameraFlowRecipes";
import { useRecipeProcessing } from "./useRecipeProcessing";

type Props = {
  preset: "external_objects" | "event_detection";
  camera: CameraConfig;
  sources: CameraSourceConfig[];
  activeSourceId: string;
  mappedCompositions: CameraContextComposition[];
  processingServers: ProcessingServer[];
  suggestedName: string;
  suggestedId?: string;
  i18n: HostI18n;
  onClose: () => void;
  onCreated: (name: string, sourceId: string) => void;
};

export function ProviderRecipeModal({ preset, camera, sources, activeSourceId, mappedCompositions, processingServers,
  suggestedName, suggestedId, i18n, onClose, onCreated }: Props) {
  const { t, locale } = i18n.useI18n();
  const text = (pt: string, en: string) => locale.startsWith("pt") ? pt : en;
  const [name, setName] = useState(suggestedName);
  const [sourceId, setSourceId] = useState(activeSourceId);
  const [provider, setProvider] = useState<CameraProvider>();
  const [binding, setBinding] = useState("");
  const [classes, setClasses] = useState("person");
  const [signals, setSignals] = useState("motion");
  const [minLong, setMinLong] = useState("");
  const [minShort, setMinShort] = useState("");
  const [compositionId, setCompositionId] = useState("");
  const [recording, setRecording] = useState(false);
  const [creating, setCreating] = useState(false);
  const [error, setError] = useState("");
  const local = preset === "event_detection";
  const processing = useRecipeProcessing(local, processingServers, t, locale, creating);
  const compositions = mappedForSource(mappedCompositions, sourceId);
  const selectedClasses = splitLabels(classes);
  const selectedSignals = splitLabels(signals);
  const canRecord = provider?.capabilities.includes("recording_reference");
  const unknownClasses = local && processing.categories.length
    ? selectedClasses.filter(item => !processing.categories.includes(item)) : [];
  const canCreate = provider && name.trim() && selectedClasses.length && sources.some(item => item.id === sourceId)
    && (!compositionId || compositions.some(item => item.id === compositionId))
    && (!local || (processing.ready && selectedSignals.length && !unknownClasses.length
      && [minLong, minShort].every(value => Number.isInteger(Number(value)) && Number(value) >= 0 && Number(value) <= 16384)));

  async function create() {
    if (!provider || !canCreate || creating) return;
    setCreating(true);
    setError("");
    try {
      const result = await createCameraPipelinePreset(camera.id, {
        preset, source_id: sourceId, provider_id: provider.id, binding_id: binding.trim(),
        classes: selectedClasses, composition_id: compositionId, recording_reference: Boolean(canRecord && recording),
        display_name: name.trim(), pipeline_name: name.trim() === suggestedName ? "" : name.trim(), enabled: false,
        ...(local ? { signals: selectedSignals, min_long_px: Number(minLong), min_short_px: Number(minShort),
          model_id: processing.modelId, processing_server_id: processing.processingServerId } : {}),
      }, undefined, suggestedId);
      onCreated(result.pipeline_name, sourceId);
      onClose();
    } catch (failure) {
      setError(recipeCreationError(failure, locale));
    } finally {
      setCreating(false);
    }
  }

  return <SubModal open title={recipeTitle(preset, locale) || suggestedName} closeLabel={t("core.actions.close")}
    onClose={() => !creating && onClose()} panelStyle={{ width: "min(640px, calc(100vw - 28px))" }}>
    <fieldset disabled={creating} className="settingsPanel" style={{ display: "grid", gap: 16, border: 0, minWidth: 0 }}>
      <legend>{camera.name || camera.id}</legend>
      <label className="field">{t("ext.cameras.pipeline_preset.pipeline_name")}
        <input className="input" value={name} maxLength={160} onChange={event => setName(event.target.value)} />
      </label>
      <label className="field">{t("ext.cameras.pipeline_preset.source")}
        <select className="input" value={sourceId} onChange={event => {
          setSourceId(event.target.value); setCompositionId(""); setBinding("");
        }}>
          {sources.map(source => <option key={source.id} value={source.id}>{source.name || source.id}</option>)}
        </select>
      </label>
      <ProviderSelector className="input" text={text} capability={local ? "read_signal" : "subscribe_objects"}
        value={provider?.id || ""} onChange={value => { setProvider(value); setBinding(""); setRecording(false); }} />
      <label className="field">{text("Identificador do vínculo, se exigido pela integração", "Binding identifier, if required by the integration")}
        <input className="input" maxLength={200} value={binding} onChange={event => setBinding(event.target.value)} />
      </label>
      <label className="field">{text("Classes separadas por vírgula", "Comma-separated classes")}
        <input className="input" value={classes} placeholder="person, dog, cat" onChange={event => setClasses(event.target.value)} />
      </label>
      {local && <>
        {processing.fields}
        {unknownClasses.length > 0 && <div role="alert">{text("Classes ausentes no modelo", "Classes missing from the model")} · {unknownClasses.join(", ")}</div>}
        <label className="field">{text("Ativar com qualquer um destes sinais", "Activate on any of these signals")}
          <input className="input" value={signals} placeholder="motion, person" onChange={event => setSignals(event.target.value)} />
        </label>
        <div className="rowWrap">
          <label className="field">{text("Lado maior mínimo (px)", "Minimum long side (px)")}
            <input className="input" type="number" min={0} max={16384} step={1} value={minLong} placeholder="0" onChange={event => setMinLong(event.target.value)} />
          </label>
          <label className="field">{text("Lado menor mínimo (px)", "Minimum short side (px)")}
            <input className="input" type="number" min={0} max={16384} step={1} value={minShort} placeholder="0" onChange={event => setMinShort(event.target.value)} />
          </label>
        </div>
      </>}
      {compositions.length > 0 && <label className="field">{text("Mapeamento", "Mapping")}
        <select className="input" value={compositionId} onChange={event => setCompositionId(event.target.value)}>
          <option value="">{text("Sem projeção na planta", "No floor plan projection")}</option>
          {compositions.map(item => <option key={item.id} value={item.id}>{item.name}</option>)}
        </select>
      </label>}
      {canRecord && <label className="rowWrap">
        <input type="checkbox" checked={recording} onChange={event => setRecording(event.target.checked)} />
        {text("Vincular gravação da origem quando disponível", "Link provider recording when available")}
      </label>}
      <p className="settingsDescription">{text("O fluxo será criado desativado. Revise antes de ativar.",
        "The flow will be created disabled. Review it before enabling.")}</p>
      {error && <div role="alert" className="errorText">{error}</div>}
      <button type="button" className="primaryButton" disabled={!canCreate || creating} onClick={() => void create()}>
        {text("Criar e revisar", "Create and review")}
      </button>
    </fieldset>
  </SubModal>;
}
