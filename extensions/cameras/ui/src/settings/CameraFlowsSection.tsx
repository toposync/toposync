import React, { useEffect, useRef, useState } from "react";
import { resolveToposyncUrl, type HostI18n, type HostUi } from "@toposync/plugin-api";
import { CAMERAS_EXTENSION_ID } from "../constants";
import type {
  CameraConfig, CameraContextsResponse, CameraPipelinePreset, CameraPipelinesResponse, CameraSourceHealthResponse,
  ProcessingServer,
} from "../types";
import { SubModal } from "../ui/SubModal";
import { CameraObservationPresetModal } from "./CameraObservationPresetModal";
import { ProviderRecipeModal } from "./ProviderRecipeModal";
import { CameraPipelinePresetModal } from "./CameraPipelinePresetModal";
import { CAMERA_PIPELINE_PRESET_CARDS, canUseRecipe, recipeSources, visibleCameraPipelines } from "./cameraFlowRecipes";

type Correction = "sources" | "mapping" | "general";

type Props = {
  ui: HostUi;
  i18n: HostI18n;
  camera: CameraConfig;
  cameras: CameraConfig[];
  persisted: boolean;
  dirty?: boolean;
  activeSourceId: string;
  cameraContexts: CameraContextsResponse | null;
  cameraContextsLoading: boolean;
  cameraContextsError: string | null;
  cameraPipelines: CameraPipelinesResponse | null;
  cameraPipelinesLoading: boolean;
  cameraPipelinesError: string | null;
  sourceHealth: CameraSourceHealthResponse | null;
  processingServers: ProcessingServer[];
  onReload: () => void;
  onOpenSection: (section: Correction) => void;
};

function openFlow(name: string, cameraId: string, sourceId?: string) {
  const query = new URLSearchParams({ review: "1", return_panel: CAMERAS_EXTENSION_ID, camera_id: cameraId });
  if (sourceId) query.set("source_id", sourceId);
  window.history.pushState(null, "", resolveToposyncUrl(`/settings/pipelines/${encodeURIComponent(name)}?${query}`));
  window.dispatchEvent(new Event("popstate"));
}

// Only the recipe key and a short expiry survive a trip to another settings section.
function recallRecipe(storageKey: string): CameraPipelinePreset | null {
  try {
    const saved = JSON.parse(sessionStorage.getItem(storageKey) || "null");
    return saved?.until > Date.now() ? CAMERA_PIPELINE_PRESET_CARDS.find(card => card.preset === saved.preset)?.preset ?? null : null;
  } catch { return null; }
}

export function CameraFlowsSection({
  ui, i18n, camera, cameras, persisted, dirty, activeSourceId, cameraContexts, cameraContextsLoading, cameraContextsError,
  cameraPipelines, cameraPipelinesLoading, cameraPipelinesError, sourceHealth, processingServers, onReload, onOpenSection,
}: Props) {
  const { t, locale } = i18n.useI18n();
  const language = locale.startsWith("pt") ? 0 : 1;
  const text = (pt: string, en: string) => language === 0 ? pt : en;
  const storageKey = `toposync.camera.recipe.${window.location.pathname}.${camera.id}`;
  const [preset, setPreset] = useState<CameraPipelinePreset | null>(() => recallRecipe(storageKey));
  const [expanded, setExpanded] = useState(Boolean(preset));
  const mounted = useRef(false);
  useEffect(() => {
    mounted.current = true;
    try { sessionStorage.removeItem(storageKey); } catch { /* Storage can be unavailable. */ }
    return () => { mounted.current = false; };
  }, [storageKey]);

  const list = cameraPipelines?.camera_id === camera.id ? cameraPipelines : null;
  const flows = visibleCameraPipelines(list);
  const catalogOpen = expanded || Boolean(list && !cameraPipelinesError && !flows.length);
  const contexts = cameraContexts?.camera_id === camera.id ? cameraContexts : null;
  const compositions = contexts?.compositions ?? [];
  const sources = recipeSources(camera.sources, preset);
  const dataOnly = camera.sources.some(item => item.kind === "data") && !camera.sources.some(item => item.kind === "video");
  const cards = dataOnly ? CAMERA_PIPELINE_PRESET_CARDS.filter(item => item.preset === "external_objects") : CAMERA_PIPELINE_PRESET_CARDS;
  const card = CAMERA_PIPELINE_PRESET_CARDS.find(item => item.preset === preset);
  const eligible = card ? sources.filter(source => canUseRecipe(card, compositions, source.id)) : [];
  const source = eligible.find(item => item.id === activeSourceId) || eligible.find(item => item.is_default) || eligible[0];
  const saveFirst = !persisted || dirty;
  const waiting = card?.requirement && cameraContextsLoading && !contexts;
  const needsOnvif = preset === "doorbell_visitor" && camera.control.type !== "onvif";
  const unavailable = saveFirst || !source || needsOnvif || Boolean(card?.requirement && cameraContextsError);
  const correction: Correction = needsOnvif ? "general" : !sources.length ? "sources" : "mapping";
  function correct(section: Correction) {
    try {
      sessionStorage.setItem(storageKey, JSON.stringify({ preset, until: Date.now() + 15 * 60_000 }));
    } catch { /* Navigation is still available with storage disabled. */ }
    setPreset(null);
    onOpenSection(section);
  }
  const baseName = card ? `${card.title[language]} · ${camera.name || camera.id}`.slice(0, 150) : "";
  let suggestedName = baseName;
  for (let suffix = 2; flows.some(flow => (flow.display_name || flow.name) === suggestedName); suffix++) {
    suggestedName = `${baseName} (${suffix})`;
  }
  const modalProps = {
    suggestedName, suggestedId: preset ? list?.suggested_pipeline_names?.[preset] : undefined,
    open: true, preset, camera, activeSourceId: source?.id || "", mappedCompositions: compositions,
    processingServers, i18n,
    onClose: () => setPreset(null),
    onMapping: () => correct("mapping"),
    onCreated: (name: string, selectedSourceId?: string) => {
      if (!mounted.current) return;
      onReload();
      openFlow(name, camera.id, selectedSourceId || source?.id);
    },
  };
  return <div style={{ display: "grid", gap: 20, minWidth: 0 }}>
    {saveFirst ? <p role="status" className="settingsDescription">{text("Salve a câmera para configurar os fluxos.", "Save this camera to configure flows.")}</p> : null}
    {cameraPipelinesError ? <div role="alert" className="rowWrap">
      <span className="errorText">{t(cameraPipelinesError)}</span>
      <button type="button" className="chipButton" disabled={cameraPipelinesLoading} onClick={onReload}>{text("Tentar novamente", "Try again")}</button>
    </div> : !list && persisted ? <div role="status">{t("core.ui.loading")}</div> : null}
    {flows.length > 0 && <>
      <div className="settingsList" role="list">
        {flows.map(flow => {
          const services = (sourceHealth?.sources ?? []).filter(item => item.pipeline_name === flow.name && item.camera_id === camera.id);
          const serverId = flow.processing_server_id || "local";
          const server = serverId === "local" ? t("ext.cameras.settings.ingest.host.local") : processingServers.find(item => item.id === serverId)?.name || serverId;
          const state = !flow.enabled ? "ext.cameras.pipelines.disabled" : flow.activation_blocked ? "ext.cameras.recipe.execution_blocked"
            : flow.execution ? `ext.cameras.pipelines.execution.${flow.execution.state}` : "ext.cameras.recipe.execution_unknown";
          const completed = flow.execution?.last_completed_at;
          const timestamp = completed || flow.execution?.last_received_at;
          const date = timestamp ? new Date(timestamp * 1000) : null;
          const sourceNames = (flow.source_ids ?? []).map(id => camera.sources.find(item => item.id === id)?.name || id);
          return <div key={flow.name} role="listitem" className="settingsListItem" style={{ display: "grid", gap: 10, padding: 16 }}>
            <div className="rowWrap" style={{ alignItems: "center", justifyContent: "space-between" }}>
              <div style={{ display: "grid", gap: 6, minWidth: 0 }}>
                <strong style={{ overflowWrap: "anywhere" }}>{flow.display_name || flow.name}</strong>
                <span className="settingsListMeta" style={{ whiteSpace: "normal" }}>{[t(state), ...sourceNames].join(" · ")}</span>
                {date && Number.isFinite(date.getTime()) && <span className="settingsListMeta">
                  {t(completed ? "ext.cameras.pipelines.last_processed" : "ext.cameras.pipelines.last_received")}{" "}
                  <time dateTime={date.toISOString()}>{date.toLocaleString(locale)}</time>
                </span>}
              </div>
              <button type="button" className={flow.enabled ? "chipButton" : "primaryButton"} disabled={saveFirst}
                onClick={() => openFlow(flow.name, camera.id, flow.source_ids?.[0] || activeSourceId)}>
                {flow.enabled ? text("Abrir fluxo", "Open flow") : text("Revisar e ativar", "Review and activate")}
              </button>
            </div>
            <details className="settingsDescription">
              <summary>{text("Processamento", "Processing")}</summary>
              <div style={{ marginTop: 8 }}>{t("ext.cameras.pipeline_preset.processing_server")} · {server}</div>
              {flow.enabled && !flow.activation_blocked && services.map(item => <div key={item.source_id} style={{ marginTop: 8 }}>
                {item.camera_source_name || item.camera_source_id} · {t(`ext.cameras.settings.source_health.status.${item.status}`)}
                {item.last_frame_at_unix ? ` · ${t("ext.cameras.settings.source_health.last_frame")} ${new Date(item.last_frame_at_unix * 1000).toLocaleString(locale)}` : ""}
              </div>)}
            </details>
          </div>;
        })}
      </div>
      <button type="button" className="chipButton" style={{ justifySelf: "start" }} aria-expanded={catalogOpen}
        disabled={saveFirst} onClick={() => setExpanded(!catalogOpen)}>
        <i className={catalogOpen ? "fa-solid fa-chevron-up" : "fa-solid fa-plus"} aria-hidden="true" />
        {catalogOpen ? text("Ocultar receitas", "Hide recipes") : text("Criar fluxo", "Create flow")}
      </button>
    </>}
    {catalogOpen && <div style={{ display: "grid", gap: 14, minWidth: 0 }}>
      {!flows.length && <strong>{text("Escolha uma receita para criar o primeiro fluxo", "Choose a recipe for your first flow")}</strong>}
      <div className="cameraPipelinePresetGrid" style={{ gridTemplateColumns: "repeat(auto-fit, minmax(min(100%, 240px), 1fr))", gap: 12 }}>
        {cards.map((recipe, index) => {
          const hintId = `camera-recipe-${recipe.preset}-hint`;
          return <button key={recipe.preset} type="button" className="cameraPipelinePresetCard"
            aria-label={recipe.title[language]} aria-describedby={hintId} aria-haspopup="dialog"
            style={{ padding: 16, minHeight: 0, gap: 12, gridTemplateRows: "auto 1fr auto" }}
            disabled={saveFirst} onClick={() => setPreset(recipe.preset)} data-testid={`camera-recipe-${recipe.preset}`}>
            <span className="cameraPipelinePresetTop">
              <span className="cameraPipelinePresetTitle" style={{ fontSize: 14 }}>{recipe.title[language]}</span>
              <i className="fa-solid fa-chevron-right" style={{ fontSize: 11, marginTop: 3, color: "var(--color-text-muted)" }} aria-hidden="true" />
            </span>
            <span id={hintId} style={{ display: "grid", gridRow: "span 2", gap: 12, alignContent: "space-between" }}>
              <span className="cameraPipelinePresetDescription" style={{ fontSize: 13, lineHeight: 1.45 }}>{recipe.purpose[language]}</span>
              <span className="rowWrap" style={{ gap: 6 }}>
                {recipe.tags.map((tag, position) => <span key={tag[1]} style={{ maxWidth: "100%", whiteSpace: "normal" }}
                  className={`cameraPipelinePresetState${index < 2 && !position ? "" : " isDisabled"}`}>{tag[language]}</span>)}
              </span>
            </span>
          </button>;
        })}
      </div>
    </div>}
    {card && (unavailable ? <SubModal title={card.title[language]} closeLabel={t("core.actions.close")} open onClose={modalProps.onClose}
      panelStyle={{ width: "min(480px, calc(100vw - 28px))" }} bodyStyle={{ display: "grid", gap: 20 }}>
      <div role="status">{saveFirst ? text("Salve a câmera antes de continuar.", "Save the camera before continuing.")
        : !sources.length && preset === "external_objects" ? text("Ative uma fonte de dados ou de vídeo.", "Enable a data or video source.")
        : !sources.length ? t("ext.cameras.pipelines.no_video_source")
        : needsOnvif ? text("Configure o controle ONVIF para escolher o sinal da campainha.", "Set up ONVIF control to choose a doorbell signal.")
        : waiting ? t("core.ui.loading")
        : cameraContextsError ? t(cameraContextsError)
        : card.requirement === "area" ? text("Mapeie a câmera em um espaço com uma área desenhada.", "Map the camera in a space with a drawn area.")
        : text("Adicione a câmera a um espaço e calibre a imagem para medir distâncias.", "Place the camera in a space and calibrate its image to measure distances.")}</div>
      {!saveFirst && !waiting && <button type="button" style={{ justifySelf: "end" }} className="primaryButton" onClick={() => correct(correction)}>
        {correction === "general" ? text("Configurar ONVIF", "Set up ONVIF") : correction === "sources" ? text("Configurar fontes", "Set up sources") : text("Abrir mapeamento", "Open mapping")}
      </button>}
    </SubModal> : preset === "external_objects" || preset === "event_detection"
      ? <ProviderRecipeModal {...modalProps} preset={preset} sources={sources} />
      : card.observation ? <CameraObservationPresetModal {...modalProps} ui={ui} cameras={cameras} />
      : <CameraPipelinePresetModal {...modalProps}
          ptzPresets={cameraPipelinesLoading || cameraPipelinesError ? undefined : list?.ptz_attention_presets} />)}
  </div>;
}
