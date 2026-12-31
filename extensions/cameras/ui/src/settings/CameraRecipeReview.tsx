import React, { useEffect, useState } from "react";
import type { HostI18n, PipelineReviewPanel } from "@toposync/plugin-api";
import { fetchCameraContexts, fetchCameraProviders, fetchCamerasIndex, type CameraProvider } from "../api/camerasApi";
import type { CameraContextsResponse, CamerasIndex } from "../types";
import { observationCategoryLabel } from "./visionModelCatalog";

type Node = { id: string; operator: string; config: Record<string, unknown> };
type SavedArea = { id?: string; name?: string; points?: Array<{ x: number; z: number }> };
function areasOf(node: Node): SavedArea[] {
  return Array.isArray(node.config.areas) ? node.config.areas.filter(area => area && typeof area === "object") : [];
}
function nodesOf(graph: unknown): Node[] {
  const nodes = (graph as { nodes?: Node[] } | null)?.nodes;
  return Array.isArray(nodes) && nodes.every(node => node && typeof node === "object" && typeof node.operator === "string" && node.config && typeof node.config === "object" && !Array.isArray(node.config)) ? nodes : [];
}
const objectOperators = new Set([
  "camera.tracked_objects", "vision.tracked_object_activity", "camera.event_gate", "camera.source", "vision.detect",
  "vision.filter_size", "camera.camera_mapping", "vision.track", "camera.frame_occurrence", "vision.activity_evidence",
  "camera.recording_reference", "core.record_occurrence",
]);
const known = new Set([
  "camera.source", "camera.audio_source", "camera.audio_features", "camera.audio_occurrence", "camera.audio_group", "camera.audio_correlation",
  "camera.area_occurrence", "camera.area_restriction", "camera.recent_onvif_event", "camera.onvif_state_gate", "camera.camera_mapping", "camera.image_crop", "camera.image_resize", "camera.motion_gate", "camera.velocity_estimation",
  "core.category_gate", "core.velocity_throttle", "core.debounce", "core.fps_reducer", "core.notify", "core.stationary_event", "core.store_images", "core.throttle",
  "ai.condition_filter", "ai.smart_crop", "vision.crop_objects", "vision.detect", "vision.group_events", "vision.spatial_relation_event", "vision.track", "ptz_attention.request",
]);
export function supportsRecipeReview(graph: unknown): boolean {
  const nodes = nodesOf(graph);
  const has = (operator: string) => nodes.some(node => node.operator === operator);
  if (has("core.record_occurrence") && nodes.every(node => objectOperators.has(node.operator))) {
    return has("camera.tracked_objects") ? has("vision.tracked_object_activity") && !has("camera.source")
      : has("camera.event_gate") && has("camera.source") && has("vision.detect") && has("vision.activity_evidence");
  }
  return nodes.some(node => node.operator === "camera.source" || node.operator === "camera.audio_source")
    && nodes.some(node => node.operator === "core.notify")
    && nodes.every(node => known.has(node.operator) && node.config && typeof node.config === "object");
}
export function createCameraRecipeReview(i18n: HostI18n): PipelineReviewPanel {
  return { id: "com.toposync.cameras.recipe", supports: supportsRecipeReview,
    render: graph => <CameraRecipeReview graph={graph} i18n={i18n} /> };
}
function CameraRecipeReview({ graph, i18n }: { graph: unknown; i18n: HostI18n }) {
  const { locale } = i18n.useI18n();
  const text = (portuguese: string, english: string) => locale.startsWith("pt") ? portuguese : english;
  const nodes = nodesOf(graph);
  const [cameras, setCameras] = useState<CamerasIndex["cameras"] | null>(null);
  const [failed, setFailed] = useState(false);
  const [areaContexts, setAreaContexts] = useState<CameraContextsResponse[] | null>(null);
  const [areaContextFailed, setAreaContextFailed] = useState(false);
  const objectSource = nodes.find(node => node.operator === "camera.tracked_objects" || node.operator === "camera.event_gate");
  const mapping = nodes.find(node => node.operator === "camera.camera_mapping");
  const size = nodes.find(node => node.operator === "vision.filter_size");
  const recording = nodes.find(node => node.operator === "camera.recording_reference");
  const providerId = String(objectSource?.config.provider_id ?? "");
  const [providers, setProviders] = useState<CameraProvider[]>();
  useEffect(() => {
    if (!providerId) return;
    const controller = new AbortController();
    fetchCameraProviders(controller.signal).then(setProviders).catch(() => {
      if (!controller.signal.aborted) setProviders([]);
    });
    return () => controller.abort();
  }, [providerId]);
  const provider = providers?.find(item => item.id === providerId);
  const boundAreas = nodes.some(node => ["camera.area_occurrence", "camera.area_restriction"].includes(node.operator) && node.config.composition_id);
  const contextCameraIds = JSON.stringify(boundAreas || (objectSource && mapping) ? [...new Set(nodes.filter(node => node.operator === "camera.camera_mapping")
    .map(node => String(node.config.camera_id || "")).filter(Boolean))] : []);
  const areaReferenceKey = JSON.stringify(nodes.filter(node => ["camera.area_occurrence", "camera.area_restriction"].includes(node.operator))
    .map(node => [node.config.composition_id, (node.config.area as SavedArea | undefined)?.id,
      areasOf(node).map(area => area.id)]));
  useEffect(() => {
    let controller: AbortController | null = null;
    const refresh = () => {
      controller?.abort();
      const current = new AbortController();
      controller = current;
      setAreaContexts(null); setAreaContextFailed(false);
      Promise.all((JSON.parse(contextCameraIds) as string[]).map(id => fetchCameraContexts(id, current.signal)))
        .then(value => { if (!current.signal.aborted) setAreaContexts(value); })
        .catch(() => { if (!current.signal.aborted) setAreaContextFailed(true); });
    };
    refresh();
    window.addEventListener("focus", refresh);
    return () => { controller?.abort(); window.removeEventListener("focus", refresh); };
  }, [contextCameraIds, areaReferenceKey]);
  useEffect(() => { const controller = new AbortController();
    fetchCamerasIndex(controller.signal).then(value => setCameras(value.cameras)).catch(() => { if (!controller.signal.aborted) setFailed(true); });
    return () => controller.abort();
  }, []);
  const sources = nodes.filter(node => ["camera.source", "camera.audio_source", "camera.tracked_objects"].includes(node.operator));
  const categories = nodes.find(node => node.operator === "core.category_gate" && node.config.mode === "include")?.config.categories;
  const hasSpatialRelation = nodes.some(node => node.operator === "vision.spatial_relation_event");
  const storedImages = nodes.filter(node => node.operator === "core.store_images");
  const savesSceneAndCrop = storedImages.some(node => node.config.input_artifact_name === "main") &&
    storedImages.some(node => node.config.input_artifact_name === "subject_crop");
  const priority = nodes.find(node => node.operator === "core.notify")?.config.priority;
  const priorityLabel = priority === "high" ? text("Alta", "High") : priority === "low" ? text("Baixa", "Low") :
    priority === "medium" ? text("Média", "Medium") : null;
  const physical = nodes.some(node => node.operator === "ptz_attention.request");
  function areaName(node: Node, area = node.config.area as SavedArea | undefined): string {
    if (!node.config.composition_id) return area?.name || text("Área sem nome", "Unnamed area");
    if (areaContextFailed) return text("Não foi possível conferir a área", "Area could not be checked");
    if (areaContexts === null) return text("Conferindo área…", "Checking area…");
    const current = areaContexts.flatMap(context => context.compositions)
      .filter(composition => composition.id === node.config.composition_id)
      .flatMap(composition => composition.areas).find(item => item.id === area?.id);
    if (current && node.operator === "camera.area_restriction" && (current.name !== area?.name
      || !Array.isArray(current.vertices) || current.vertices.length !== area?.points?.length
      || !current.vertices.every((point, index) => point.x === area?.points?.[index]?.x && point.z === area?.points?.[index]?.z))) {
      return text("Área alterada; crie uma nova receita", "Area changed; create a new recipe");
    }
    return current?.name || text("Área indisponível ou sem acesso", "Area unavailable or inaccessible");
  }
  return <section className="card" aria-label={text("Revisar fluxo", "Review flow")}><div className="cardBody" style={{ display: "grid", gap: 16 }}>
    <strong>{text("Revisar fluxo", "Review flow")}</strong>
    {sources.map(node => { const camera = cameras?.find(item => item.id === node.config.camera_id); const source = camera?.sources?.find(item => item.id === node.config.source_id);
      return <div key={node.id}><strong>{text("Fonte", "Source")}</strong><div>{cameras === null && !failed ? text("Conferindo fonte…", "Checking source…") : camera?.name || text("Câmera indisponível ou sem nome", "Camera unavailable or unnamed")} · {source?.name || text("Fonte indisponível ou sem nome", "Source unavailable or unnamed")}</div></div>;
    })}
    {failed && <p role="status">{text("Não foi possível conferir as fontes. Revise a câmera antes de habilitar.", "Sources could not be checked. Review the camera before enabling.")}</p>}
    <div><strong>{text("O que será observado", "What will be observed")}</strong>
      {objectSource && <>
        <p>{text("Origem dos dados", "Data provider")} · {provider?.name || providerId}
          {objectSource.config.binding_id ? ` · ${String(objectSource.config.binding_id)}` : ""}</p>
        {providers && !provider && <p role="alert">{text("Origem indisponível. Revise a integração antes de ativar.",
          "Provider unavailable. Check the integration before enabling.")}</p>}
        {objectSource.operator === "camera.tracked_objects" ? <p>
          {text("Rastreamento na origem, sem captura de vídeo", "Provider tracking without video capture")}
          {Array.isArray(objectSource.config.classes) && " · " + objectSource.config.classes.map(value => observationCategoryLabel(String(value), locale)).join(", ")}
        </p> : <>
          <p>{objectSource.config.match === "all" ? text("Exige todos os sinais", "Requires all signals")
            : text("Ativar com qualquer sinal", "Activate on any signal")}
            {Array.isArray(objectSource.config.signals) && " · " + objectSource.config.signals.join(", ")}
            {Number(objectSource.config.hold_seconds) > 0 && ` · ${String(objectSource.config.hold_seconds)} s`}</p>
          {objectSource.config.fail_open === true && <p role="alert">{text("O vídeo será analisado mesmo se o sinal ficar indisponível.",
            "Video will be analyzed even when the signal becomes unavailable.")}</p>}
        </>}
        {size && <p>{text("Mínimos do lado maior e do menor", "Minimum long and short sides")} · {Number(size.config.min_long_px ?? 100)} px · {Number(size.config.min_short_px ?? 0)} px</p>}
        <p>{mapping ? text("Mapa", "Map") + " · " + (areaContexts?.flatMap(context => context.compositions)
          .find(item => item.id === mapping.config.composition_id)?.name || (areaContexts === null && !areaContextFailed
            ? text("Conferindo espaço…", "Checking space…") : text("Espaço indisponível ou sem acesso", "Space unavailable or inaccessible")))
          : text("Sem projeção na planta.", "No floor plan projection.")}</p>
      </>}
      {nodes.filter(node => ["ai.condition_filter", "vision.detect", "camera.area_occurrence", "core.stationary_event", "camera.audio_features", "vision.spatial_relation_event", "vision.group_events"].includes(node.operator) && !(hasSpatialRelation && node.operator === "vision.group_events")).map(node => <p key={node.id} style={{ margin: "8px 0 0" }}>
        {node.operator === "camera.audio_features" ? text("Som acima da referência fornecida. Suporte de áudio ainda não verificado.", "Sound above the supplied baseline. Audio support has not been verified.")
          : node.operator === "ai.condition_filter" ? String(node.config.condition_description || text("Condição sem descrição", "Condition has no description"))
          : node.operator === "core.stationary_event" ? (node.config.require_arrival ? text("Parada após chegada observada; exige evidência contínua", "Stop after observed arrival; requires continuous evidence") : text("Parada observada", "Observed stop"))
          : node.operator === "vision.spatial_relation_event" ? text("Proximidade observada", "Observed proximity")
          : node.operator === "vision.group_events" ? (node.config.mode === "proximity" ? text("Agrupamento por proximidade", "Grouping by proximity") : text("Atividade agrupada", "Grouped activity"))
          : node.operator === "camera.area_occurrence" ? `${node.config.mode === "entry" ? text("Entrada", "Entry") : text("Presença", "Presence")} · ${areaName(node)}`
          : text("Detecção visual", "Visual detection")}
        {Array.isArray(node.config.categories) ? ` · ${(node.operator === "vision.detect" && Array.isArray(categories) ? categories : node.config.categories).map(category => observationCategoryLabel(String(category), locale)).join(", ")}` : ""}
        {node.operator === "vision.group_events" && node.config.mode === "proximity" &&
          typeof node.config.group_distance_meters === "number" && Number.isFinite(node.config.group_distance_meters) &&
          <span> · {new Intl.NumberFormat(locale).format(node.config.group_distance_meters)} m.
            {" "}{text("Essa distância pode reunir pessoas e pets de cômodos diferentes.", "This distance may group people and pets in different rooms.")}</span>}
        {typeof (node.config.minimum_duration_seconds ?? node.config.min_stationary_seconds ?? node.config.dwell_seconds) === "number" ? ` · ${text("duração mínima", "minimum duration")}: ${new Intl.NumberFormat(locale, { maximumFractionDigits: 3 }).format((node.config.minimum_duration_seconds ?? node.config.min_stationary_seconds ?? node.config.dwell_seconds) as number)} s` : ""}
      </p>)}
      {nodes.filter(node => node.operator === "camera.area_restriction").map(node => <p key={node.id} style={{ margin: "8px 0 0" }}>{text("Área", "Area")}: {node.config.composition_id
        ? areasOf(node).map(area => areaName(node, area)).join(", ")
        : String(node.config.area_label || node.config.area_name || text("Área mapeada selecionada", "Selected mapped area"))}</p>)}
      {nodes.filter(node => node.operator === "camera.recent_onvif_event" || node.operator === "camera.onvif_state_gate").map(node =>
        <p key={node.id} style={{ margin: "8px 0 0" }}>{text("Sinal ONVIF", "ONVIF signal")} · {String(node.config.topic || node.config.item_name || "")}
          {typeof node.config.hold_seconds === "number" ? ` · ${node.config.hold_seconds} s` : ""}</p>)}
      {nodes.filter(node => node.operator === "camera.image_crop" && ["left", "top", "right", "bottom"].every(field => typeof node.config[field] === "number")).map(node => <p key={node.id} style={{ margin: "8px 0 0" }}>{text("Região fixa na imagem", "Fixed image region")}: {String(node.config.left)}–{String(node.config.right)}% {text("da largura", "of width")}; {String(node.config.top)}–{String(node.config.bottom)}% {text("da altura", "of height")}. {text("Revise a região se a câmera mudou de posição.", "Review this region if the camera moved.")}</p>)}
    </div>
    <div><strong>{text("Saída", "Output")}</strong><p style={{ margin: "8px 0 0" }}>{text("Ocorrência no histórico", "History occurrence")}{savesSceneAndCrop ? text(" com a cena e o recorte do grupo", " with the scene and a crop of the group")
      : storedImages.length ? text(" com imagem registrada", " with a saved image") : ""}.</p>
      {recording && <p>{text("Vincula a gravação da origem quando disponível.", "Links the provider recording when available.")}</p>}
      {priorityLabel && <p style={{ margin: "8px 0 0" }}>{text("Prioridade do aviso", "Notification priority")} · {priorityLabel}</p>}
      {nodes.filter(node => ["camera.audio_occurrence", "camera.audio_group"].includes(node.operator)).map(node => <p key={node.id} style={{ margin: "8px 0 0" }}>{node.config.retain_audio ? text("Trecho privado de áudio retido por até 24 horas.", "Private audio clip retained for up to 24 hours.") : text("Sem retenção de áudio para escuta posterior.", "No audio retention for later playback.")}</p>)}
    </div>
    {physical && <p role="alert">{text("Esta receita solicita movimento da câmera. Revise o controle físico e a autorização antes de habilitar.", "This recipe requests camera movement. Review physical control and authorization before enabling.")}</p>}
    <p style={{ margin: 0 }}>{text("Ativar o fluxo inicia o processamento. A configuração não comprova reconhecimento. Confira as primeiras detecções.", "Activating the flow starts processing. Configuration does not prove recognition. Review the first detections.")}</p>
  </div></section>;
}
