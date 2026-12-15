// @ts-check
const { defineConfig } = require("@playwright/test");
const { execFileSync } = require("node:child_process");
const { mkdirSync, mkdtempSync } = require("node:fs");
const { homedir } = require("node:os");
const path = require("node:path");

const installed = process.env.TOPOSYNC_ONBOARDING_DESKTOP_PYTHON;
const python = process.env.TOPOSYNC_ONBOARDING_RUNNER_PYTHON || (process.platform === "win32" ? ".venv/Scripts/python.exe" : ".venv/bin/python");
if (installed) {
  if (!path.isAbsolute(installed)) throw new Error("Informe o caminho absoluto do Python do Desktop.");
  process.env.TOPOSYNC_ONBOARDING_MODEL ||= "clean";
  process.env.TOPOSYNC_ONBOARDING_DISCOVERY ||= "manual";
  process.env.TOPOSYNC_ONBOARDING_STREAMING = "disabled";
  process.env.TOPOSYNC_ONBOARDING_RESTART = "1";
}
const camera = process.env.TOPOSYNC_ONBOARDING_CAMERA || "virtual";
const legacy = process.env.TOPOSYNC_ONBOARDING_LEGACY === "1";
const recipe = process.env.TOPOSYNC_ONBOARDING_RECIPE || "presence_area";
if (!["presence_area", "people_simple"].includes(recipe) || (legacy && recipe === "people_simple"))
  throw new Error("Escolha presence_area ou people_simple para a jornada de espaços.");
const locale = process.env.TOPOSYNC_ONBOARDING_LOCALE || "pt-BR";
if (!["pt-BR", "en"].includes(locale)) throw new Error("Escolha pt-BR ou en para a jornada.");
const discovery = process.env.TOPOSYNC_ONBOARDING_DISCOVERY || "auto";
const multiple = process.env.TOPOSYNC_ONBOARDING_MULTIPLE === "1";
if (multiple && (legacy || camera !== "virtual" || discovery !== "auto" || recipe !== "presence_area"))
  throw new Error("O ensaio com dois espaços e duas fontes exige câmera virtual por descoberta e receita espacial.");
if (!["auto", "manual", "empty"].includes(discovery) || (camera !== "virtual" && discovery === "empty")) {
  throw new Error("Escolha auto, manual ou empty. O cenário sem respostas exige a câmera virtual.");
}
if (installed && (discovery !== "manual" || (camera !== "virtual" && !process.env.TOPOSYNC_ONBOARDING_CAMERA_CONFIG) || process.env.TOPOSYNC_ONBOARDING_MODEL !== "clean"))
  throw new Error("No Desktop, use endereço manual, perfil sem detector e configuração explícita para câmera física.");
const delay = Number(process.env.TOPOSYNC_ONBOARDING_PASSAGE_SECONDS || 0);
if (!Number.isInteger(delay) || delay < 0 || delay > 480) throw new Error("Invalid passage delay");
if (delay && camera === "virtual" && (!installed || !process.env.TOPOSYNC_ONBOARDING_MEDIAMTX))
  throw new Error("Delayed virtual passage requires the Desktop test publisher");
const localDiscovery = camera === "virtual" && discovery !== "manual";
const modelMode = process.env.TOPOSYNC_ONBOARDING_MODEL ||= "auto";
const supplied = process.env.TOPOSYNC_ONBOARDING_DETECTOR_ARTIFACT;
if (!["auto", "clean", "ready"].includes(modelMode) || (modelMode === "clean" && supplied)) {
  throw new Error("Escolha auto, clean ou ready. O modo clean não aceita um detector fornecido.");
}
const width = Number(process.env.TOPOSYNC_ONBOARDING_VIEWPORT || 1440);
const height = Number(process.env.TOPOSYNC_ONBOARDING_HEIGHT || (width === 390 ? 844 : 1000));
if (![390, 1366, 1440].includes(width) || !Number.isInteger(height) || height < 500 || height > 2160)
  throw new Error("Use largura 390, 1366 ou 1440 e altura entre 500 e 2160.");
const minutes = Number(process.env.TOPOSYNC_ONBOARDING_TIMEOUT_MINUTES || 20);
if (!Number.isInteger(minutes) || minutes < 1 || minutes > 60) throw new Error("Use entre 1 e 60 minutos.");
for (const [index, argument] of process.argv.entries()) {
  const [option, value] = argument.split("=");
  if (option !== "--repeat-each" && option !== "--retries") continue;
  if (Number(value ?? process.argv[index + 1]) > (option === "--retries" ? 0 : 1)) {
    throw new Error("Execute o comando novamente para repetir com dados vazios.");
  }
}
const backendPort = Number(process.env.TOPOSYNC_ONBOARDING_BACKEND_PORT || 18173);
const frontendPort = Number(process.env.TOPOSYNC_ONBOARDING_FRONTEND_PORT || 15173);
const cameraPort = Number(process.env.TOPOSYNC_ONBOARDING_RTSP_PORT || 18554);
const onvifPort = Number(process.env.TOPOSYNC_ONBOARDING_ONVIF_PORT || 18555);
const ports = [backendPort, ...(installed ? [] : [frontendPort]), ...(camera === "virtual" ? [cameraPort] : []), ...(localDiscovery ? [onvifPort] : [])];
if (new Set(ports).size !== ports.length) throw new Error("Use portas distintas para os servidores da rodada.");
for (const port of ports) {
  if (!Number.isInteger(port) || port < 1024 || port > 65535) throw new Error("Porta da rodada inválida.");
}
const backend = "http://127.0.0.1:" + backendPort;
const frontend = installed ? backend : "http://127.0.0.1:" + frontendPort;
const quote = value => {
  if (process.platform === "win32") {
    if (/["%!\r\n]/.test(value)) throw new Error("Caminho de teste inválido.");
    return '"' + value + '"';
  }
  return "'" + value.replace(/'/g, "'\"'\"'") + "'";
};
const artifactRoot = path.join(homedir(), ".codex", "task-artifacts", "toposync", "onboarding-primeira-notificacao");
// The Playwright worker loads this configuration again after its servers start.
// Only a child of this invocation may inherit the directory created below.
const child = typeof process.send === "function" && process.env.TOPOSYNC_ONBOARDING_RUN_OWNER === String(process.ppid);
if (!child) {
  if (process.env.TOPOSYNC_ONBOARDING_RUN_DIRECTORY) throw new Error("A rodada precisa de um diretório novo.");
  mkdirSync(artifactRoot, { recursive: true, mode: 0o700 });
  process.env.TOPOSYNC_ONBOARDING_RUN_DIRECTORY = mkdtempSync(
    path.join(artifactRoot, new Date().toISOString().replace(/[:.]/g, "-") + "-"),
  );
  process.env.TOPOSYNC_ONBOARDING_RUN_OWNER = String(process.pid);
}
const runDirectory = process.env.TOPOSYNC_ONBOARDING_RUN_DIRECTORY;
if (!runDirectory || path.dirname(runDirectory) !== artifactRoot) throw new Error("Diretório da rodada inválido.");
const windowsProfile = process.env.TOPOSYNC_ONBOARDING_WINDOWS_PROFILE;
if (windowsProfile && (!installed || process.platform !== "win32" || !["normal", "long"].includes(windowsProfile)))
  throw new Error("Perfil de teste inválido para este sistema.");
if (!child && windowsProfile) {
  process.env.TOPOSYNC_ONBOARDING_PROFILE_ROOT = execFileSync(python, ["e2e/onboarding_environment.py", "--profile"],
    { encoding: "utf8" }).trim();
}
const profileRoot = windowsProfile ? process.env.TOPOSYNC_ONBOARDING_PROFILE_ROOT : runDirectory;
const dataDirectory = path.join(profileRoot, "data");
const backendEnvironment = {
  TOPOSYNC_AUTH_MODE: "enforced",
  TOPOSYNC_DATA_DIR: dataDirectory,
  TOPOSYNC_VISION_MANIFEST_PATHS: "",
  TOPOSYNC_VISION_MANIFESTS_DIR: "",
  PYTHONPATH: modelMode === "clean" || supplied
    ? path.join(runDirectory, "vision", "src")
    : path.join(__dirname, "extensions", "vision", "src"),
  PYTHONDONTWRITEBYTECODE: "1",
  // A virtual run must never solicit devices on the user's network.
  ...(camera === "virtual" ? {
    TOPOSYNC_ONVIF_DISCOVERY_MULTICAST: "0",
    TOPOSYNC_ONVIF_DISCOVERY_LIMITED_BROADCAST: "0",
    TOPOSYNC_ONVIF_DISCOVERY_SUPERVISOR_NETWORK: "0",
    TOPOSYNC_ONVIF_DISCOVERY_TARGETS: localDiscovery ? "127.0.0.1:" + onvifPort : "",
  } : {}),
};
if (!child) {
  const checkPorts = process.argv.includes("--list") ? [] : ports.map(String);
  const source = execFileSync(python, ["e2e/onboarding_environment.py", ...checkPorts], {
    cwd: __dirname, env: { ...process.env, ...backendEnvironment }, encoding: "utf8",
  }).trim();
  if (!["extension", "supplied", "missing"].includes(source)) throw new Error("Origem do detector desconhecida.");
  process.env.TOPOSYNC_ONBOARDING_MODEL_SOURCE = source;
}
const video = process.env.TOPOSYNC_ONBOARDING_VIDEO;
const cameraCommand = video
  ? "scripts/rtsp_video_server.py --video " + quote(path.resolve(video))
  : "scripts/rtsp_image_server.py";

const servers = [
  {
    command: process.env.TOPOSYNC_ONBOARDING_RESTART === "1"
      ? quote(python) + " e2e/onboarding_server.py " + backendPort
      : quote(python) + " -m toposync serve --host 127.0.0.1 --port " + backendPort +
      " --data-dir " + quote(dataDirectory) + " --log-level warning",
    url: backend + "/api/health",
    env: backendEnvironment,
  },
  {
    command: "npm --workspace @toposync/frontend run dev -- --host 127.0.0.1 --no-live-reload --no-hot",
    url: frontend,
    env: {
      TOPOSYNC_FRONTEND_PORT: String(frontendPort),
      TOPOSYNC_BACKEND_HOST: "127.0.0.1",
      TOPOSYNC_BACKEND_PORT: String(backendPort),
      TOPOSYNC_BACKEND_TARGET: backend,
    },
  },
];
if (installed) servers.pop(); // The installed server owns its compiled interface.
if (camera === "virtual") {
  const media = process.env.TOPOSYNC_ONBOARDING_MEDIAMTX;
  const fixture = media && installed
    ? quote(installed) + " -I -B e2e/onboarding_stream.py " + quote(media) + " " + cameraPort + " " + quote(runDirectory)
    : !installed && !legacy && !video
      ? quote(python) + " -B e2e/onboarding_stream.py bundled " + cameraPort + " " + quote(runDirectory) : null;
  servers.push({
    command: fixture || quote(python) + " " + cameraCommand + " --port " + cameraPort +
      " --strict-port --path onboarding --data-dir " + quote(path.join(runDirectory, "virtual-camera")),
    port: cameraPort,
    env: fixture ? { FFMPEG_EXE: process.env.FFMPEG_EXE || "" } : {},
  });
}
if (localDiscovery) {
  servers.push({
    command: quote(python) + " e2e/onboarding_onvif.py --port " + onvifPort +
      " --rtsp-port " + cameraPort + (discovery === "empty" ? " --silent" : "") + (multiple ? " --multiple" : ""),
    url: "http://127.0.0.1:" + onvifPort + "/health",
    env: {},
  });
}

module.exports = defineConfig({
  testDir: "./e2e",
  testMatch: "onboarding.journey.js",
  outputDir: path.join(runDirectory, "playwright"),
  timeout: minutes * 60_000,
  expect: { timeout: 15_000 },
  workers: 1,
  retries: 0,
  reporter: "list",
  use: {
    ...(process.env.TOPOSYNC_ONBOARDING_CHROME === "1" ? { channel: "chrome" } : {}),
    baseURL: frontend,
    locale,
    timezoneId: "America/Sao_Paulo",
    viewport: { width, height },
    trace: "off",
    actionTimeout: 15_000,
    navigationTimeout: 40_000,
  },
  webServer: servers.map(server => ({
    ...server, timeout: 120_000, reuseExistingServer: false, stdout: "ignore", stderr: camera === "virtual" ? "pipe" : "ignore",
  })),
});
