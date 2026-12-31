import type {
  CameraConfig, CameraContextsResponse, CameraPipelineSummary, CameraSourceConfig, CameraSourcePanorama,
  CameraSourceHealthStatus,
} from "../types";
import { type VideoStage, videoAddressValid } from "./cameraVideoSetup";
import { isPanoramaJobRunning } from "./useCameraSourcePanorama";

export const cameraSections = ["general", "sources", "panorama", "mapping", "pipelines"] as const;
export type CameraSection = typeof cameraSections[number];
export type CameraPage = CameraSection | "overview" | "add" | "list";
export type CameraText = (portuguese: string, english: string) => string;

export function cameraPage(parameters: URLSearchParams): CameraPage {
  const section = parameters.get("section");
  if (section === "add" || section === "list" || section === "overview" ||
      cameraSections.some(key => key === section)) return section as CameraPage;
  if (section) return "overview";
  return parameters.get("camera_id") && (parameters.has("return_element_id") ||
    parameters.has("source_id") || parameters.get("guided") === "1") ? "panorama" : "overview";
}

export function primaryVideo(camera: CameraConfig, preferredId?: string) {
  const videos = camera.sources.filter(item => item.kind === "video" && item.enabled);
  return videos.find(item => item.id === preferredId) ?? videos.find(item => item.is_default)
    ?? videos.find(item => item.role === "main") ?? videos[0];
}

export function validSource(source: CameraSourceConfig) {
  return source.origin.type === "rtsp" ? videoAddressValid(source.origin.rtsp_url)
    : Boolean(source.origin.profile_token?.trim() || source.origin.rtsp_url);
}

export function usableReference(value?: CameraSourcePanorama | null) {
  const active = value?.active;
  return Boolean(active && active.camera_id === value?.camera_id && active.source_id === value.source_id &&
    !active.stale && active.quality_approved !== false && active.quality?.status === "ready" &&
    Array.isArray(active.quality.reasons) && !active.quality.reasons.length);
}

type Tone = "ok" | "pending" | "muted" | "error";
export type ChecklistBadge = { label: string; tone: Tone };
type CameraFacts = {
  camera: CameraConfig;
  persisted: boolean;
  changed: boolean;
  contexts: CameraContextsResponse | null;
  contextError: boolean;
  contextDenied?: boolean;
  pipelineDenied?: boolean;
  pipelines: CameraPipelineSummary[] | null;
  pipelineError: boolean;
  panorama: CameraSourcePanorama | null;
  panoramaError: boolean;
  sourceStatus?: CameraSourceHealthStatus;
  publicationError: boolean;
  healthError: boolean;
  testStage?: VideoStage;
};

export function cameraChecklist(text: CameraText, facts: CameraFacts) {
  const { camera } = facts;
  const contexts = facts.contexts?.camera_id === camera.id ? facts.contexts : null;
  const pipelines = facts.pipelines?.filter(flow => !flow.implicit) ?? null;
  const panorama = facts.panorama?.camera_id === camera.id ? facts.panorama : null;
  const badge = (label: string, tone: Tone = "muted"): ChecklistBadge => ({ label, tone });
  const checking = badge(text("Verificando…", "Checking…"));
  const retry = badge(text("Tentar novamente", "Try again"), "error");
  const denied = badge(text("Sem acesso", "Access restricted"));
  const save = badge(text("Salvar câmera", "Save camera"));
  const videos = camera.sources.filter(item => item.kind === "video" && item.enabled);
  const dataOnly = !videos.length && camera.sources.some(item => item.kind === "data" && item.enabled);
  const source = primaryVideo(camera);
  const available = Boolean(camera.enabled && source && validSource(source));
  const mapped = new Set(contexts?.compositions?.filter(space => space.camera_elements?.some(item =>
    item.has_mapping && (!item.mapping || item.mapping.mapping === "active"))).map(space => space.id));
  const elements = contexts?.compositions?.flatMap(space => space.camera_elements ?? []) ?? [];
  const job = panorama?.job;
  const physicalAlert = job?.physical_state === "stop_unconfirmed" || job?.physical_state === "ownership_lost";
  const usable = usableReference(panorama);
  const active = pipelines?.filter(flow => flow.enabled) ?? [];
  const blocked = active.filter(flow => flow.activation_blocked ||
    flow.execution?.state === "interrupted" || flow.execution?.state === "unavailable");
  const running = active.filter(flow => !flow.activation_blocked && flow.execution?.state === "observed");
  const badVideo = ["stale", "connection", "missing", "service", "network", "port", "slow"].includes(facts.testStage ?? "");
  const badges: Record<CameraSection, ChecklistBadge> = {
    general: !camera.name.trim() || (camera.control.type === "onvif" && !camera.onvif?.xaddr?.trim())
      ? badge(text("Completar", "Complete"), "pending")
      : !facts.persisted || facts.changed ? badge(text("Rascunho", "Draft"), "pending")
      : !camera.enabled ? badge(text("Desativada", "Disabled"), "pending")
      : (facts.sourceStatus === "unauthorized" || facts.testStage === "access") ? badge(text("Revisar acesso", "Check access"), "error")
      : badge(text("Configurada", "Configured"), "ok"),
    sources: !camera.sources.length ? badge(text("Adicionar fonte", "Add source"), "pending")
      : !camera.enabled ? badge(text("Câmera desativada", "Camera disabled"))
      : dataOnly ? badge(text("Dados da integração", "Integration data"), "ok")
      : !videos.length ? badge(text("Ativar fonte", "Enable source"), "pending")
      : !available || badVideo || ["stale", "error", "unreachable", "unauthorized"].includes(facts.sourceStatus ?? "")
        ? badge(text("Verificar vídeo", "Check video"), "error")
      : facts.publicationError ? badge(text("Ver transmissão", "Check streaming"), "error")
      : facts.healthError ? retry
      : facts.sourceStatus === "starting" ? badge(text("Preparando", "Preparing"))
      : !videos.some(item => item.is_default) ? badge(text("Escolher principal", "Choose main"), "pending")
      : badge(text(videos.length === 1 ? "1 ativa" : videos.length + " ativas",
          videos.length + " active"), facts.persisted && !facts.changed ? "ok" : "muted"),
    panorama: physicalAlert ? badge(text("Verificar controle", "Check control"), "error")
      : !facts.persisted ? save : !available ? badge(text("Falta vídeo", "Needs video"))
      : facts.panoramaError ? retry : !panorama ? checking
      : isPanoramaJobRunning(job) ? badge(job?.status === "processing"
          ? text("Processando", "Processing") : text("Capturando", "Capturing"), "pending")
      : panorama.candidate || panorama.replacement_pending || (panorama.active && !usable)
        ? badge(text("Revisar imagem", "Review image"), "pending")
      : !usable ? badge(text("Preparar imagem", "Prepare image"), "pending")
      : panorama.active?.projection === "image_plane" ? badge(text("Foto de referência", "Reference photo"), "ok")
      : panorama.active?.status === "partial" || panorama.active?.coverage?.acquisition_complete === false
        ? badge(text("Cobertura parcial", "Partial coverage"), "pending")
      : badge(text("Imagem disponível", "Image available"), "ok"),
    mapping: !facts.persisted ? save : facts.contextDenied ? denied : facts.contextError ? retry : !contexts ? checking
      : mapped.size ? badge(text(mapped.size === 1 ? "1 espaço mapeado" : mapped.size + " espaços mapeados",
        mapped.size === 1 ? "1 space mapped" : mapped.size + " spaces mapped"), "ok")
      : !available ? badge(text("Falta vídeo", "Needs video"))
      : !panorama && !facts.panoramaError ? checking
      : !usable ? badge(text("Falta imagem", "Needs image"))
      : !elements.length ? badge(text("Posicionar no espaço", "Place in space"), "pending")
      : elements.some(item => item.mapping?.mapping === "review_required") ? badge(text("Revisar mapa", "Review map"), "pending")
      : badge(elements.some(item => item.mapping?.mapping === "draft")
        ? text("Retomar calibração", "Resume calibration") : text("Calibrar", "Calibrate"), "pending"),
    pipelines: !facts.persisted ? save : facts.pipelineDenied ? denied : facts.pipelineError ? retry : !pipelines ? checking
      : !pipelines.length ? badge(text("Criar primeiro fluxo", "Create first flow"), "pending")
      : !active.length ? badge(text("Revisar e ativar", "Review and enable"), "pending")
      : blocked.length ? badge(text("Revisar fluxos", "Review flows"), "error")
      : running.length ? badge(text(running.length + " em execução", running.length + " running"), "ok")
      : badge(text(active.length === 1 ? "1 ativado" : active.length + " ativados", active.length + " enabled")),
  };
  const coverageOnly = usable && !panorama?.candidate && !panorama?.replacement_pending && !isPanoramaJobRunning(job);
  const next = physicalAlert ? "panorama" : cameraSections.find(id => badges[id].tone === "error")
    ?? cameraSections.find(id => badges[id].tone === "pending" && !(id === "panorama" && coverageOnly));
  return { badges, next };
}
