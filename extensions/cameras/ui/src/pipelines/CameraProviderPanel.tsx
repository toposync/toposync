import React, { useEffect, useState } from "react";
import { useManualPanel } from "../../../../../frontend/packages/pipeline-ui/ManualPanel";
import { PipelinesNumberInput } from "../../../../../frontend/packages/pipeline-ui/PipelinesNumberInput";
import { fetchCameraProviders, type CameraProvider } from "../api/camerasApi";
import type { CameraText } from "../settings/cameraChecklist";

type Capability = "subscribe_objects" | "read_signal" | "recording_reference";

export function ProviderSelector({ text, capability, value, onChange, className }: {
  text: CameraText;
  capability: Capability;
  value: string;
  onChange: (provider?: CameraProvider) => void;
  className: string;
}) {
  const [providers, setProviders] = useState<CameraProvider[]>();
  const [failed, setFailed] = useState(false);
  useEffect(() => {
    const controller = new AbortController();
    fetchCameraProviders(controller.signal).then(setProviders).catch(() => {
      if (!controller.signal.aborted) setFailed(true);
    });
    return () => controller.abort();
  }, []);
  const available = providers?.filter(provider => provider.capabilities.includes(capability));
  const missing = value && !available?.some(provider => provider.id === value);
  return <label className={className === "input" ? "field" : "pipelinesLabel"}>
    <span>{text("Origem dos dados", "Data provider")}</span>
    <select className={className} value={value} disabled={!available?.length}
      onChange={event => onChange(available?.find(provider => provider.id === event.target.value))}>
      <option value="">{text("Selecione a origem", "Select provider")}</option>
      {missing && <option value={value} disabled>{value}{providers && text(" · indisponível", " · unavailable")}</option>}
      {available?.map(provider => <option key={provider.id} value={provider.id}>{provider.name}</option>)}
    </select>
    {failed ? <span role="alert">{text("Não foi possível consultar as origens.", "Could not load data providers.")}</span>
      : !providers ? <span role="status">{text("Consultando origens…", "Loading providers…")}</span>
      : !available?.length ? <span role="status">{text("Configure uma integração compatível.", "Set up a compatible integration.")}</span> : null}
  </label>;
}

export function splitLabels(value: string) {
  return Array.from(new Set(value.split(",").map(item => item.trim()).filter(Boolean)));
}

function LabelList({ values, onChange, label }: { values: unknown; onChange: (values: string[]) => void; label: string }) {
  const saved = Array.isArray(values) ? values.join(", ") : "";
  const [draft, setDraft] = useState(saved);
  useEffect(() => {
    setDraft(current => splitLabels(current).join(", ") === saved ? current : saved);
  }, [saved]);
  return <label className="pipelinesLabel">
    <span>{label}</span>
    <input className="pipelinesInput" value={draft} onChange={event => {
      setDraft(event.target.value);
      onChange(splitLabels(event.target.value));
    }} onBlur={() => setDraft(saved)} />
  </label>;
}

export function CameraProviderPanel() {
  const { i18n, operatorId, config, cameras = [], onUpdateConfig, showAdvanced } = useManualPanel();
  const { locale } = i18n.useI18n();
  const text: CameraText = (pt, en) => locale.startsWith("pt") ? pt : en;
  const event = operatorId === "camera.event_gate";
  const recording = operatorId === "camera.recording_reference";
  const capability = recording ? "recording_reference" : event ? "read_signal" : "subscribe_objects";
  const cameraId = String(config.camera_id ?? "");
  const sourceId = String(config.source_id ?? "");
  const camera = cameras.find(item => item.id === cameraId);
  const sources = (camera?.sources ?? []).filter(source => source.enabled !== false &&
    (source.kind === "data" || !source.kind || source.kind === "video"));
  const update = (patch: Record<string, unknown>) => onUpdateConfig(previous => ({ ...previous, ...patch }));
  const unavailable = text("indisponível", "unavailable");
  return <div className="pipelinesOperatorConfigCard">
    <ProviderSelector text={text} capability={capability} value={String(config.provider_id ?? "")}
      className="pipelinesSelect" onChange={provider => update({ provider_id: provider?.id ?? "", binding_id: "" })} />
    {!recording && <>
      <label className="pipelinesLabel">
        <span>{text("Câmera", "Camera")}</span>
        <select className="pipelinesSelect" value={cameraId}
          onChange={change => update({ camera_id: change.target.value, source_id: "", binding_id: "" })}>
          <option value="">{text("Selecione a câmera", "Select camera")}</option>
          {cameraId && !camera && <option value={cameraId} disabled>{cameraId} · {unavailable}</option>}
          {cameras.map(item => <option key={item.id} value={item.id} disabled={item.enabled === false}>{item.name || item.id}</option>)}
        </select>
      </label>
      <label className="pipelinesLabel">
        <span>{text("Fonte da câmera", "Camera source")}</span>
        <select className="pipelinesSelect" value={sourceId} disabled={!sources.length}
          onChange={change => update({ source_id: change.target.value, binding_id: "" })}>
          <option value="">{text("Selecione a fonte", "Select source")}</option>
          {sourceId && !sources.some(item => item.id === sourceId) && <option value={sourceId} disabled>{sourceId} · {unavailable}</option>}
          {sources.map(item => <option key={item.id} value={item.id}>{item.name || item.id}</option>)}
        </select>
      </label>
    </>}
    <label className="pipelinesLabel">
      <span>{text("Identificador do vínculo, se exigido pela integração", "Binding identifier, if required by the integration")}</span>
      <input className="pipelinesInput" value={String(config.binding_id ?? "")}
        onChange={change => update({ binding_id: change.target.value })} />
    </label>
    {recording ? <div className="pipelinesStepHint">
      {text("Usa a câmera, a fonte e o horário da observação. O acesso à gravação depende da integração.",
        "Uses the camera, source and time of the observation. Playback depends on the integration.")}
    </div> : event ? <>
      <LabelList label={text("Sinais separados por vírgula", "Comma-separated signals")}
        values={config.signals ?? ["motion"]} onChange={signals => update({ signals })} />
      <label className="pipelinesLabel">
        <span>{text("Ativar quando", "Activate when")}</span>
        <select className="pipelinesSelect" value={String(config.match ?? "any")}
          onChange={change => update({ match: change.target.value })}>
          <option value="any">{text("Qualquer sinal estiver ativo", "Any signal is active")}</option>
          <option value="all">{text("Todos os sinais estiverem ativos", "All signals are active")}</option>
        </select>
      </label>
      <label className="pipelinesLabel">
        <span>{text("Manter ativo por (s)", "Hold open for (s)")}</span>
        <PipelinesNumberInput className="pipelinesInput" min={0} max={300} step="any" value={Number(config.hold_seconds ?? 0)}
          onChange={hold_seconds => update({ hold_seconds })} />
      </label>
      {showAdvanced && <label className="pipelinesLabel">
        <span>{text("Intervalo de consulta (ms)", "Polling interval (ms)")}</span>
        <PipelinesNumberInput className="pipelinesInput" min={100} max={60000} step={1} value={Number(config.poll_interval_ms ?? 500)}
          onChange={poll_interval_ms => update({ poll_interval_ms })} />
      </label>}
      <label className="pipelinesLabel">
        <input type="checkbox" checked={config.fail_open === true} onChange={change => update({ fail_open: change.target.checked })} />
        {text("Processar vídeo se o sinal ficar indisponível", "Process video when the signal is unavailable")}
      </label>
    </> : <>
      <LabelList label={text("Classes da origem separadas por vírgula", "Comma-separated source classes")}
        values={config.classes} onChange={classes => update({ classes })} />
      <div className="pipelinesStepHint">{text("Exemplo: person, dog, cat. O rastreamento é feito na origem.",
        "Example: person, dog, cat. Tracking is performed by the provider.")}</div>
    </>}
  </div>;
}
