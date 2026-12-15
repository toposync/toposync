import React, { useEffect, useState } from "react";
import { requestJson } from "@toposync/plugin-api";
import type { CameraConfig } from "../types";
import { cameraSections, type CameraSection, type CameraPage, type CameraText, type cameraChecklist } from "./cameraChecklist";

export function CameraIcon({ name }: { name: string }) {
  return <i aria-hidden="true" className={"fa-solid fa-" + name} />;
}

export function sectionTitles(text: CameraText): Record<CameraSection, string> {
  return {
    general: text("Configurações principais", "Main settings"),
    sources: text("Fontes da câmera", "Camera sources"),
    panorama: text("Panorâmica", "Panorama"),
    mapping: text("Mapeamento", "Mapping"),
    pipelines: text("Fluxos e detecções", "Flows and detections"),
  };
}

const icons = { general: "sliders", sources: "video", panorama: "panorama", mapping: "map-location-dot", pipelines: "diagram-project" };

export function CameraOverview({ camera, selected, text, summary, onSelect, onList, onAdd, multiple }: {
  camera: CameraConfig; text: CameraText; multiple: boolean;
  selected: CameraPage;
  summary: ReturnType<typeof cameraChecklist>;
  onSelect: (value: CameraSection) => void; onList: () => void; onAdd: () => void;
}) {
  const labels = sectionTitles(text);
  const count = camera.sources.length;
  return <div className="cameraOverview" data-testid={selected === "overview" ? "camera-overview" : "camera-rail"}>
    <header className="cameraIdentity">
      <div className="cameraIdentityName">
        <span className="cameraIdentityIcon"><CameraIcon name="video" /></span>
        <div>
          <h2 tabIndex={-1}>{camera.name || text("Nova câmera", "New camera")}</h2>
          <span className="settingsDescription">
            {camera.control.type === "onvif" ? "ONVIF" : text("Só vídeo", "Video only")}
            {" · "}{text(count === 1 ? "1 fonte" : count + " fontes", count === 1 ? "1 source" : count + " sources")}
          </span>
        </div>
      </div>
      <div className="rowWrap">
        {multiple && <button type="button" className="chipButton" onClick={onList}>
          <CameraIcon name="list" />{text("Trocar câmera", "Switch camera")}
        </button>}
        <button type="button" className="chipButton" data-testid="camera-add" onClick={onAdd}>
          <CameraIcon name="plus" />{text("Adicionar câmera", "Add camera")}
        </button>
      </div>
    </header>
    <nav aria-label={text("Configuração da câmera", "Camera setup")} className="cameraMenu">
      {cameraSections.map(key => {
        const item = summary.badges[key];
        const tone = key === summary.next && item.tone !== "error" ? "next" : item.tone;
        return <button key={key} type="button" data-testid={"camera-section-" + key}
          className="cameraMenuItem" aria-current={selected === key ? "page" : undefined} data-tone={tone} onClick={() => onSelect(key)}>
          <CameraIcon name={icons[key]} />
          <span className="cameraMenuLabel">{labels[key]}</span>
          <span className="cameraBadge">
            {tone === "ok" && <CameraIcon name="check" />}
            {tone === "error" && <CameraIcon name="circle-exclamation" />}
            {item.label}
          </span>
          <CameraIcon name="chevron-right" />
        </button>;
      })}
    </nav>
  </div>;
}

type PrivacyResponse = { revision: number; blocked_camera_ids: string[]; pending_privacy_restriction?: boolean };
const privacyEndpoint = "/api/automatic/privacy";

export function CameraPrivacy({ id, text }: {id: string; text: CameraText}) {
  const [state, setState] = useState<PrivacyResponse>();
  const [failed, setFailed] = useState(false);
  const [busy, setBusy] = useState(false);
  const [reload, setReload] = useState(0);
  useEffect(() => {
    const controller = new AbortController();
    void requestJson<PrivacyResponse>(privacyEndpoint, { signal: controller.signal }).then(value => {
      if (!controller.signal.aborted && Array.isArray(value.blocked_camera_ids)) setState(value);
    }).catch(error => {
      if (!controller.signal.aborted && ![401,403,404].includes(error?.status)) setFailed(true);
    });
    return () => controller.abort();
  }, [id, reload]);
  const blocked = state?.blocked_camera_ids.includes(id) === true;
  async function toggle() {
    if (busy || !state) return;
    setBusy(true);
    setFailed(false);
    try {
      setState(await requestJson<PrivacyResponse>(privacyEndpoint, {
        method: "PATCH", headers: { "content-type": "application/json" },
        body: JSON.stringify({ expected_revision: state.revision, camera_id: id, blocked: !blocked }),
      }));
    } catch {
      setFailed(true);
      setReload(value => value + 1);
    } finally { setBusy(false); }
  }
  if (!state && !failed) return null;
  return <div className="cameraSafety">
    {state && <label className="cameraAutomationLabel">
      <input type="checkbox" checked={blocked} disabled={busy} onChange={() => void toggle()} />
      {text("Bloquear análises desta câmera", "Block analysis for this camera")}
    </label>}
    {state && <span className="settingsDescription">{text("A alteração é imediata. O vídeo continua disponível.", "This takes effect immediately. Video stays available.")}</span>}
    {state?.pending_privacy_restriction && <span role="alert">{text("Há uma restrição temporária pendente de gravação.", "A temporary restriction is pending a successful save.")}</span>}
    {failed && <button type="button" className="chipButton" onClick={() => { setFailed(false); setReload(value => value + 1); }}>
      {text("Verificar privacidade novamente", "Check privacy again")}
    </button>}
  </div>;
}

type SpaceIndex = { active_composition_id: string; compositions: {id: string; name: string; default_name_key?: string}[] };

export function PositionCamera({ text, onPosition, defaultId }: {
  text: CameraText; onPosition: (space: string) => void; defaultId?: string;
}) {
  const [spaces, setSpaces] = useState<SpaceIndex>();
  const [selection, setSelection] = useState("");
  const [failed, setFailed] = useState(false);
  const [attempt, setAttempt] = useState(0);
  useEffect(() => {
    const controller = new AbortController();
    void requestJson<SpaceIndex>("/api/compositions", { signal: controller.signal }).then(data => {
      if (controller.signal.aborted) return;
      setSpaces(data);
      setSelection(data.compositions.find(item => item.id === defaultId)?.id || data.active_composition_id || data.compositions[0]?.id || "");
    }).catch(() => { if (!controller.signal.aborted) setFailed(true); });
    return () => controller.abort();
  }, [attempt, defaultId]);
  if (failed) return <button type="button" className="chipButton" onClick={() => { setFailed(false); setAttempt(v => v + 1); }}>
    {text("Recarregar espaços", "Reload spaces")}
  </button>;
  return <div className="rowWrap cameraAligned">
    {spaces && spaces.compositions.length > 1 && <label className="field">
      <span className="label">{text("Espaço", "Space")}</span>
      <select className="input" value={selection} onChange={event => setSelection(event.target.value)}>
        {spaces.compositions.map(space => <option key={space.id} value={space.id}>
          {space.default_name_key === "ground" ? text("Térreo", "Ground floor") : space.name}
        </option>)}
      </select>
    </label>}
    <button type="button" data-testid="camera-position" className="primaryButton"
      disabled={!selection} onClick={() => onPosition(selection)}>
      <CameraIcon name="location-dot" />{text("Posicionar no espaço", "Place in space")}
    </button>
  </div>;
}
