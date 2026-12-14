import type { HostI18n, Locale } from "@toposync/plugin-api";
import type { DetectionModelInstallJob } from "./visionModelCatalog";

const en = {
  local: "This computer",
  action: "Prepare detection on this computer",
  remoteAction: "Prepare detection on {{server}}",
  consent: "I authorize Toposync to download and prepare this detector under the provider’s terms.",
  explain: "Toposync will download and prepare the detector. You decide when to start detection afterwards.",
  destination: "Destination",
  title: "Prepare detection",
  details: "Detector details",
  source: "Download source",
  terms: "License",
  size: "Download size",
  slow: "Checking this computer is taking longer than usual. You can save the activity and come back later.",
  longPath: "Windows could not save a file because the folder path is too long. Save the activity and check the installation folder.",
  permission: "Windows could not write a required file. Check access to the folder and try again.",
  packages: "A required tool is not available for this computer. Save the activity and check for updates.",
  checking: "Checking the detector for this activity…",
  missing: "Prepare detection before you start. You can also save this activity paused and come back later.",
  unsupported: "The selected computer cannot prepare this detector automatically. Save the activity paused and check the detector in Flows.",
  unavailable: "We could not check this detector. Check your connection and try again.",
  unknown: "We could not find this detector where the activity will run. Save the activity paused and check the detector in Flows.",
  progress: "Preparing the detector. Keep Toposync running. You decide when to start the activity.",
  queued: "Waiting to start",
  checkingFiles: "Checking files",
  downloading: "Downloading files",
  installing: "Setting up the detector",
  checkingComputer: "Checking the computer",
  dependencies: "Installing required tools",
  converting: "Converting the detector for this computer",
  finishing: "Finishing preparation",
  canceling: "Canceling preparation",
  missingTool: "Install the {{tools}} tool to prepare the detector.",
  missingTools: "Install the {{tools}} tools to prepare the detector.",
  unsupportedReason: "the selected computer cannot prepare this detector",
  readDenied: "You need permission to check the detector. Ask the administrator for access.",
  ready: "The detector is available. Check the activity again before you start.",
  refresh: "Check again",
  retry: "Try again",
  storage: "There is not enough free space. Free up space on the computer running detection and try again.",
  denied: "You need permission to prepare the detector. Ask the administrator for access.",
  network: "Could not reach the download source. Check the connection and try again.",
  error: "Could not prepare this detector. Check its availability and try again.",
  canceled: "Detector preparation was canceled.",
  changed: "The detector details have changed. Close this window and check them again before continuing.",
};

const pt: Record<keyof typeof en, string> = {
  local: "Este computador",
  action: "Preparar detecção neste computador",
  remoteAction: "Preparar detecção em {{server}}",
  consent: "Autorizo o Toposync a baixar e preparar este detector de acordo com os termos da fonte.",
  explain: "O Toposync vai baixar e preparar o detector. Depois, você decide quando iniciar a detecção.",
  destination: "Destino",
  title: "Preparar detecção",
  details: "Detalhes do detector",
  source: "Origem do arquivo",
  terms: "Licença",
  size: "Tamanho do download",
  slow: "A verificação está demorando mais que o habitual. Você pode salvar a atividade e voltar depois.",
  longPath: "O caminho da pasta é longo demais para o Windows gravar um arquivo necessário. Salve a atividade e confira a pasta de instalação.",
  permission: "O Windows não conseguiu gravar um arquivo necessário. Confira a permissão de escrita na pasta e tente novamente.",
  packages: "Uma ferramenta necessária não está disponível para este computador. Salve a atividade e confira se há atualizações.",
  checking: "Verificando o detector desta atividade…",
  missing: "Prepare a detecção antes de iniciar. Você também pode salvar a atividade pausada e voltar depois.",
  unsupported: "O computador selecionado não consegue preparar este detector automaticamente. Salve a atividade pausada e confira o detector em Fluxos.",
  unavailable: "Não foi possível verificar o detector. Confira a conexão e tente novamente.",
  unknown: "Não encontramos o detector no computador que vai analisar as imagens. Salve a atividade pausada e confira o detector em Fluxos.",
  progress: "Preparando o detector. Mantenha o Toposync ligado. A atividade só começa quando você a iniciar.",
  queued: "Aguardando para começar",
  checkingFiles: "Verificando arquivos",
  downloading: "Baixando arquivos",
  installing: "Configurando o detector",
  checkingComputer: "Verificando o computador",
  dependencies: "Instalando as ferramentas necessárias",
  converting: "Adaptando o detector para este computador",
  finishing: "Concluindo o preparo",
  canceling: "Cancelando o preparo",
  missingTool: "Para preparar o detector, instale a ferramenta {{tools}}.",
  missingTools: "Para preparar o detector, instale as ferramentas {{tools}}.",
  unsupportedReason: "o computador selecionado não consegue preparar este detector",
  readDenied: "Você precisa de permissão para verificar o detector. Peça acesso ao administrador.",
  ready: "O detector está disponível. Confira a atividade novamente antes de iniciar.",
  refresh: "Verificar novamente",
  retry: "Tentar novamente",
  storage: "Falta espaço para preparar o detector. Libere espaço no computador que analisa as imagens e tente novamente.",
  denied: "Você precisa de permissão para preparar o detector. Peça acesso ao administrador.",
  network: "Não foi possível baixar o detector. Confira a conexão e tente novamente.",
  error: "Não foi possível preparar este detector. Confira se ele está disponível e tente novamente.",
  canceled: "O preparo do detector foi cancelado.",
  changed: "Os dados do detector mudaram. Feche esta janela e confira os detalhes antes de continuar.",
};

const namespace = (values: typeof en) => Object.fromEntries(
  Object.entries(values).map(([key, value]) => [`ext.cameras.detector.${key}`, value]),
);
export const detectorTranslations = { en: namespace(en), "pt-BR": namespace(pt) };

type Translate = HostI18n["t"];

export function formatDetectorDownloadSize(bytes: number, locale: Locale): string {
  if (!Number.isFinite(bytes) || bytes <= 0) return "";
  const [scale, unit] = bytes >= 1_000_000_000 ? [1_000_000_000, "gigabyte"]
    : bytes >= 1_000_000 ? [1_000_000, "megabyte"]
    : bytes >= 1_000 ? [1_000, "kilobyte"] : [1, "byte"];
  return new Intl.NumberFormat(locale, {
    style: "unit", unit, unitDisplay: unit === "byte" ? "long" : "short", maximumFractionDigits: 2,
  }).format(bytes / scale);
}

const phases: Record<string, keyof typeof en> = {
  queued: "queued", preflight: "checkingComputer", downloading: "downloading", copying: "installing",
  installing: "installing", building_image: "installing", setting_up_python: "dependencies",
  installing_dependencies: "dependencies", exporting_onnx: "converting", verifying: "checkingFiles",
  verifying_output: "checkingFiles", registering_artifact: "finishing", cleaning_up: "finishing",
  finalizing: "finishing", canceling: "canceling",
};

export function detectorProgress(job: DetectionModelInstallJob | null, t: Translate, locale: Locale): string {
  if (!job) return "";
  const phase = Object.hasOwn(phases, job.phase) ? phases[job.phase]
    : Object.hasOwn(phases, job.status) ? phases[job.status] : null;
  const percent = job.progressPct;
  const amount = percent != null && percent >= 0 && percent <= 100
    ? new Intl.NumberFormat(locale, { style: "percent", maximumFractionDigits: 2 }).format(percent / 100) : "";
  return [phase ? t(`ext.cameras.detector.${phase}`) : "", amount].filter(Boolean).join(" · ");
}

export function detectorMissingTools(names: string[], t: Translate, locale: Locale): string {
  if (!names.length) return "";
  const tools = new Intl.ListFormat(locale, { type: "conjunction" }).format(names);
  return t(names.length === 1 ? "ext.cameras.detector.missingTool" : "ext.cameras.detector.missingTools", { tools });
}

export function detectorReason(reason: string, t: Translate): string {
  const fallback = t("ext.cameras.detector.unsupportedReason");
  const code = reason.trim().toLowerCase();
  if (!/^[a-z_]+$/.test(code) || code.startsWith("builder_") || code === "task_unsupported") return fallback;
  return t(`ext.cameras.pipeline_preset.model.reason.${code}`, {}, fallback);
}

// Never pass paths, URLs or untrusted server text into the interface. Translate at render time.
export function detectorFailureKey(error: unknown): keyof typeof en {
  const message = error instanceof Error ? error.message : String(error);
  if (message === "builder_path_too_long") return "longPath";
  if (message === "builder_permission_denied") return "permission";
  if (message === "builder_package_unavailable") return "packages";
  if (/enospc|no space left|disk full|insufficient[ _](disk[ _])?space/i.test(message)) return "storage";
  if ([401, 403].includes(Number((error as { status?: number })?.status))) return "denied";
  if (error instanceof TypeError || /network|download failed|connection|timed? ?out/i.test(message)) return "network";
  if (/cancell?ed/i.test(message)) return "canceled";
  return "error";
}
