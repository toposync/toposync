import React, { useEffect, useId, useState } from "react";
import { requestJson, type PipelineCamera } from "@toposync/plugin-api";
import { fetchHomeAssistantRegistry } from "../api/homeAssistantApi";
import { createUniqueId } from "../parsing";
import type { HomeAssistantRegistryEntity } from "../types";

type Sensor = { kind: string; entity_id: string };
export type CameraBinding = {
  id: string;
  camera_id: string;
  source_id: string;
  server_id: string;
  sensors: Sensor[];
  active_max_age_seconds?: number;
};

type Props = {
  bindings: CameraBinding[];
  servers: Array<{ id: string; label: string }>;
  text: (pt: string, en: string) => string;
  onChange: (bindings: CameraBinding[]) => void;
};

export function CameraEventBindings({ bindings, servers, text, onChange }: Props) {
  const [expanded, setExpanded] = useState(false);
  const [cameras, setCameras] = useState<PipelineCamera[]>();
  const [failed, setFailed] = useState(false);
  useEffect(() => {
    if (!expanded) return;
    const controller = new AbortController();
    setFailed(false);
    requestJson<{ cameras: PipelineCamera[] }>("/api/cameras/index", { signal: controller.signal })
      .then(data => { if (!controller.signal.aborted) setCameras(data.cameras); })
      .catch(() => { if (!controller.signal.aborted) setFailed(true); });
    return () => controller.abort();
  }, [expanded]);
  const available = cameras?.filter(camera => camera.enabled !== false && camera.sources?.some(canBind));
  return <details onToggle={event => setExpanded(event.currentTarget.open)}>
    <summary>{text("Sinais para câmeras", "Signals for cameras")} ({bindings.length})</summary>
    {expanded && <div style={{ display: "grid", gap: 14, marginTop: 12 }}>
      <p className="settingsDescription">{text(
        "Vincule sensores binários a uma fonte. Ao configurar o fluxo, selecione esta integração e informe o identificador do vínculo.",
        "Link binary sensors to a source. When setting up a flow, select this integration and enter the binding identifier.")}</p>
      {failed ? <p role="alert">{text("Não foi possível carregar as câmeras.", "Could not load cameras.")}</p>
        : !servers.length ? <p role="status">{text("Configure um servidor para vincular sensores.", "Set up a server to link sensors.")}</p>
        : !available?.length && <p role="status">{available ? text("Ative uma fonte de câmera.", "Enable a camera source.")
          : text("Consultando câmeras…", "Loading cameras…")}</p>}
      {bindings.map(binding => <BindingFields key={binding.id} binding={binding} cameras={available ?? []}
        servers={servers} text={text} update={patch => onChange(bindings.map(item => item.id === binding.id ? { ...item, ...patch } : item))}
        remove={() => onChange(bindings.filter(item => item.id !== binding.id))} />)}
      <button className="chipButton" type="button" disabled={!available?.length || !servers.length}
        onClick={() => onChange([...bindings, { id: createUniqueId(), server_id: servers[0].id, camera_id: "",
          source_id: "", sensors: [{ kind: "motion", entity_id: "" }] }])}>
        {text("Adicionar vínculo", "Add binding")}
      </button>
    </div>}
  </details>;
}

function canBind(source: NonNullable<PipelineCamera["sources"]>[number]) {
  return source.enabled !== false && (!source.kind || source.kind === "video" || source.kind === "data");
}

function BindingFields({ binding, cameras, servers, text, update, remove }: Pick<Props, "servers" | "text"> & {
  binding: CameraBinding; cameras: PipelineCamera[]; update: (patch: Partial<CameraBinding>) => void; remove: () => void;
}) {
  const [entities, setEntities] = useState<HomeAssistantRegistryEntity[]>([]);
  const [failed, setFailed] = useState(false);
  const suggestions = useId();
  const { camera_id, source_id, server_id, sensors } = binding;
  const sources = cameras.find(camera => camera.id === camera_id)?.sources?.filter(canBind) ?? [];
  const unavailable = text("indisponível", "unavailable");
  useEffect(() => {
    const controller = new AbortController();
    setEntities([]);
    setFailed(false);
    if (server_id) fetchHomeAssistantRegistry(server_id, controller.signal).then(data => {
      if (!controller.signal.aborted) setEntities(data.entities.filter(item => item.entity_id.startsWith("binary_sensor.")));
    }).catch(() => { if (!controller.signal.aborted) setFailed(true); });
    return () => controller.abort();
  }, [server_id]);
  const setSensor = (index: number, patch: Partial<Sensor>) =>
    update({ sensors: sensors.map((sensor, position) => position === index ? { ...sensor, ...patch } : sensor) });
  return <div className="card"><div className="cardBody" style={{ display: "grid", gap: 12 }}>
    <label className="field">{text("Identificador do vínculo", "Binding identifier")}
      <input className="input" readOnly value={binding.id} onFocus={event => event.target.select()} />
    </label>
    <label className="field">{text("Servidor", "Server")}
      <select className="input" value={server_id} onChange={event =>
        update({ server_id: event.target.value, sensors: sensors.map(sensor => ({ ...sensor, entity_id: "" })) })}>
        {!servers.some(item => item.id === server_id) && <option value={server_id} disabled>{server_id} · {unavailable}</option>}
        {servers.map(item => <option key={item.id} value={item.id}>{item.label}</option>)}
      </select>
    </label>
    <label className="field">{text("Câmera", "Camera")}
      <select className="input" value={camera_id} onChange={event => update({ camera_id: event.target.value, source_id: "" })}>
        <option value="">{text("Escolha a câmera", "Select camera")}</option>
        {camera_id && !cameras.some(item => item.id === camera_id) && <option value={camera_id} disabled>{camera_id} · {unavailable}</option>}
        {cameras.map(item => <option key={item.id} value={item.id}>{item.name || item.id}</option>)}
      </select>
    </label>
    <label className="field">{text("Fonte", "Source")}
      <select className="input" value={source_id} disabled={!sources.length} onChange={event => update({ source_id: event.target.value })}>
        <option value="">{text("Escolha a fonte", "Select source")}</option>
        {source_id && !sources.some(item => item.id === source_id) && <option value={source_id} disabled>{source_id} · {unavailable}</option>}
        {sources.map(item => <option key={item.id} value={item.id}>{item.name || item.id}</option>)}
      </select>
    </label>
    <datalist id={suggestions}>{entities.map(item => <option key={item.entity_id} value={item.entity_id}>{item.name}</option>)}</datalist>
    {failed && <span role="status">{text("Sem sugestões de sensores. Informe a entidade completa.", "Sensor suggestions unavailable. Enter the full entity ID.")}</span>}
    {sensors.map((sensor, index) => {
      const duplicate = sensors.some((other, position) => position !== index &&
        (other.kind === sensor.kind || Boolean(other.entity_id && other.entity_id === sensor.entity_id)));
      return <div key={index} className="rowWrap">
        <label className="field">{text("Sinal", "Signal")}
          <input className="input" required maxLength={64} pattern="[a-z][a-z0-9_]*" placeholder="motion, person, pet"
            value={sensor.kind} onChange={event => setSensor(index, { kind: event.target.value })} />
        </label>
        <label className="field" style={{ flex: 1, minWidth: 180 }}>{text("Sensor binário", "Binary sensor")}
          <input className="input" required maxLength={255} pattern="binary_sensor[.][a-z0-9_]+" list={suggestions}
            placeholder="binary_sensor.motion" value={sensor.entity_id} onChange={event => setSensor(index, { entity_id: event.target.value })} />
        </label>
        {sensors.length > 1 && <button type="button" className="chipButton"
          onClick={() => update({ sensors: sensors.filter((_, position) => position !== index) })}>{text("Remover sensor", "Remove sensor")}</button>}
        {duplicate && <span className="errorText" role="alert">{text("Use sinais e sensores distintos.", "Use unique signals and sensors.")}</span>}
      </div>;
    })}
    <div className="rowWrap">
      <button type="button" className="chipButton" disabled={sensors.length >= 32}
        onClick={() => update({ sensors: [...sensors, { kind: "", entity_id: "" }] })}>{text("Adicionar sensor", "Add sensor")}</button>
      <button type="button" className="dangerButton" onClick={() => {
        if (window.confirm(text("Remover o vínculo? Fluxos que dependem dele perderão o sinal.",
          "Remove this binding? Flows using it will lose their signal."))) remove();
      }}>{text("Remover vínculo", "Remove binding")}</button>
    </div>
  </div></div>;
}
