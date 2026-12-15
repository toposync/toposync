const { test, expect } = require("@playwright/test");
const { createHash, randomBytes } = require("node:crypto");
const { execFileSync } = require("node:child_process");
const fs = require("node:fs/promises");
const path = require("node:path");
const { verifyPanorama } = require("./onboarding.panorama");

const directory = process.env.TOPOSYNC_ONBOARDING_RUN_DIRECTORY;
const profileRoot = process.env.TOPOSYNC_ONBOARDING_WINDOWS_PROFILE
  ? process.env.TOPOSYNC_ONBOARDING_PROFILE_ROOT : directory;
const profile = process.env.TOPOSYNC_ONBOARDING_CAMERA || "virtual";
const locale = process.env.TOPOSYNC_ONBOARDING_LOCALE || "pt-BR";
// Expectations are independent from the product catalog. Missing translations must fail.
const local = (portuguese, english) => locale === "en" ? english : portuguese;
const number = new Intl.NumberFormat(locale, { maximumFractionDigits: 1 });
const discoveryMode = process.env.TOPOSYNC_ONBOARDING_DISCOVERY || "auto";
const virtualOnvif = "http://127.0.0.1:" + (process.env.TOPOSYNC_ONBOARDING_ONVIF_PORT || 18555);
// Correspondences for the rectangular test area and the bundled RTSP image.
// The region includes the sidewalk where the person appears.
const sampleMapping = [
  { plan: [0.42, 0.34], image: [0.24, 0.40] },
  { plan: [0.63, 0.34], image: [0.70, 0.40] },
  { plan: [0.63, 0.66], image: [0.70, 0.77] },
  { plan: [0.42, 0.66], image: [0.24, 0.77] },
];
const button = (page, name) => page.getByRole("button", { name, exact: typeof name === "string" });
const field = (page, label) => page.getByText(label, { exact: typeof label === "string" }).locator("..").locator("input").first();
const escape = value => String(value).replace(/[&<>"']/g, character => ({
  "&": "&amp;", "<": "&lt;", ">": "&gt;", '"': "&quot;", "'": "&#39;",
})[character]);

async function cameraSettings() {
  const filename = process.env.TOPOSYNC_ONBOARDING_CAMERA_CONFIG;
  const profiles = filename ? JSON.parse(await fs.readFile(filename, "utf8")) : {};
  const configured = profiles[profile];
  if (profile === "virtual") {
    return {
      ...configured,
      onvif: discoveryMode === "auto" ? { xaddr: virtualOnvif + "/onvif/device_service" } : undefined,
      scan: false,
      name: configured?.name || local("Garagem virtual", "Virtual garage"),
      mappingPoints: configured?.mappingPoints || (process.env.TOPOSYNC_ONBOARDING_VIDEO ? undefined : sampleMapping),
      rtsp: "rtsp://127.0.0.1:" + (process.env.TOPOSYNC_ONBOARDING_RTSP_PORT || 18554) + "/onboarding",
    };
  }
  if (!configured?.name || (!configured.onvif?.xaddr && !configured.rtsp)) {
    throw new Error(local("Informe um perfil de câmera completo em TOPOSYNC_ONBOARDING_CAMERA_CONFIG.",
      "Provide a complete camera profile in TOPOSYNC_ONBOARDING_CAMERA_CONFIG."));
  }
  if (process.env.TOPOSYNC_ONBOARDING_DESKTOP_PYTHON && (configured.scan || configured.onvif || !configured.rtsp))
    throw new Error("Use a câmera direta sem movimento no Desktop.");
  return configured;
}

function serviceAddress(value) {
  try {
    const url = new URL(value);
    if (/^https?:$/.test(url.protocol) && !url.username && !url.password && !url.search && !url.hash) return url.href;
  } catch { /* Ignore malformed discovery responses. */ }
  return null;
}

async function findCamera(page, camera, evidence, requests) {
  const { capture, state } = evidence;
  state.stage = local("Procurar câmeras na rede", "Find cameras on the network");
  const panel = page.locator(".cameraSettingsPanel");
  const scan = button(panel, local("Procurar câmeras na minha rede", "Find cameras on my network"));
  const manual = button(panel, local("Já tenho o endereço do vídeo", "I have the video address"));
  const choices = panel.locator("details .settingsListItem");
  const device = page.getByTestId("camera-device-settings");
  expect(requests.length).toBe(0);
  const pending = page.waitForResponse(response => response.url().endsWith("/api/cameras/onvif/discover"));
  await scan.click();
  await expect(button(panel, local("Procurando…", "Scanning…"))).toBeDisabled();
  await expect(manual).toBeEnabled();
  await expect(panel.getByRole("status").filter({ hasText: local(/permita.*continuar/, /allow local network access to continue/) })).toBeVisible();
  await expect(device).toHaveCount(0);
  await capture("05a1-busca", local("05a · Busca e permissão da rede local", "05a · Discovery and local network permission"));
  const response = await pending;
  expect(requests.length).toBe(1);
  expect(response.request().method()).toBe("POST");
  expect(response.request().postDataJSON()).toEqual({ timeout_ms: 6400, max_rounds: 4, force: true, exclude_known: true });
  expect(response.ok()).toBe(true);
  const result = await response.json();
  const { devices } = result;
  state.discovery = {
    durationMs: result.duration_ms, devices: devices.length, issue: result.discovery_issue,
    onlyKnown: result.only_known, cached: result.cached, requests: requests.length,
  };
  expect(result.cached).toBe(false);
  expect(result.only_known).toBe(false);
  await expect(scan).toBeEnabled();
  await expect(device).toHaveCount(0);
  await expect(choices).toHaveCount(devices.length);
  expect(new Set(devices.map(item => item.device_id)).size).toBe(devices.length);
  if (profile === "virtual") {
    expect(result.discovery_issue).toBeNull();
    const health = await (await page.request.get(virtualOnvif + "/health")).json();
    const { probes, replies, first_reply_ms } = health;
    Object.assign(state.discovery, { probes, replies, firstReplyMs: first_reply_ms });
    expect(probes).toBeGreaterThan(2);
    expect(probes).toBeLessThanOrEqual(8);
    if (discoveryMode === "empty") {
      expect(devices.length).toBe(0);
      expect(replies).toBe(0);
      await expect(panel.getByRole("status").filter({ hasText: local("Se acabou de permitir", "If you just allowed") })).toBeVisible();
      await capture("05a2-sem-resposta", local("05a · Sem resposta e alternativa por endereço de vídeo", "05a · No replies and manual video address option"));
      await manual.click();
      return;
    }
    expect(first_reply_ms).toBeGreaterThanOrEqual(3000);
    expect(replies).toBeGreaterThan(0);
    expect(devices.length).toBe(1);
  }
  await capture("05a2-resultados", local("05a · Câmeras encontradas antes da escolha", "05a · Cameras found before selection"));
  const expected = serviceAddress(camera.onvif.xaddr);
  if (!expected || devices.filter(item => serviceAddress(item.xaddr) === expected).length !== 1) {
    throw new Error(local("A busca não encontrou uma correspondência única para o endereço do perfil.",
      "Discovery did not find a unique match for the address in the camera profile."));
  }
  // Match the visible host, then check the entire service address before entering credentials.
  const origin = new URL(expected).origin;
  const labels = await choices.locator(".settingsListMeta").allTextContents();
  const matches = labels.flatMap((label, index) => label.split(" · ")[0].trim() === origin ? [index] : []);
  expect(matches.length, local("A câmera precisa ser identificável sem ambiguidade na lista",
    "The list must contain a single match for this camera")).toBe(1);
  await choices.nth(matches[0]).click();
  await expect(device).toBeVisible();
  const address = await device.getByLabel(local("Endereço da câmera", "Camera address"), {exact: true}).inputValue();
  expect(serviceAddress(address) === expected, local("A sugestão precisa preencher o endereço confirmado",
    "Selecting the suggestion must fill in the confirmed address")).toBe(true);
  state.discovery.addressConfirmed = true;
  await capture("05a3-selecao", local("05a · Câmera escolhida e endereço preenchido", "05a · Selected camera and prefilled address"));
}

async function clickRelative(locator, [horizontal, vertical]) {
  const bounds = await locator.boundingBox();
  if (!bounds) throw new Error(local("As coordenadas da vista ainda não estão disponíveis.",
    "The view coordinates are not available yet."));
  await locator.click({ position: { x: bounds.width * horizontal, y: bounds.height * vertical } });
}

async function confirmOneScan(evidence) {
  const file = path.join(directory, "confirmar-varredura-uma-vez");
  evidence.state.stage = local("Aguardando confirmação local da câmera e dos movimentos automáticos", "Waiting for local confirmation of the camera and its automatic movement settings");
  await evidence.update();
  console.log(local("Confira o vídeo e as automações antes de confirmar em ",
    "Check the video and automatic movement settings before confirming in ") + file);
  await expect.poll(async () => {
    try {
      return (await fs.readFile(file, "utf8")).trim() === profile;
    } catch (error) {
      if (error.code !== "ENOENT") throw error;
      return false;
    }
  }, { timeout: 180_000, intervals: [1000] }).toBe(true);
  await fs.rename(file, file + ".utilizada");
  evidence.state.confirmedAt = new Date().toISOString();
}

async function observeAcquisition(page, job, scan, evidence) {
  const phases = {
    lower: ["09a-inferior", local("09a · Piso abaixo da imagem inicial", "09a · Floor below the starting view")],
    side_seed: ["09b-lateral", local("09b · Primeira lateral", "09b · First side")],
    opposite: ["09c-oposta", local("09c · Lateral oposta", "09c · Opposite side")],
    side_extension: ["09d-extensao", local("09d · Extensão das laterais", "09d · Extend side coverage")],
    returning: ["09e-retorno", local("09e · Retorno ao ponto de partida", "09e · Return to the starting position")],
    processing: ["09f-montagem", local("09f · Montagem da imagem", "09f · Stitch the images")],
  };
  const seen = new Set();
  const url = "/api/cameras/panorama-jobs/" + encodeURIComponent(job.id);
  // Finish observing the same job even if a screenshot or a status read fails.
  await expect.poll(async () => {
    if (["ready", "partial", "failed", "interrupted"].includes(job.status)) return true;
    const phase = phases[job.status] || phases[job.coverage_progress?.region_phase];
    if (scan && phase && !seen.has(phase)) {
      seen.add(phase);
      await evidence.capture(...phase).catch(() => { (evidence.state.missingFrames ||= []).push(phase[0]); });
    }
    try {
      const response = await page.request.get(url, {timeout: 7000});
      if (response.ok()) {
        const next = (await response.json()).job;
        if (next?.id === job.id) job = next;
      }
    } catch {
      evidence.state.readErrors = (evidence.state.readErrors || 0) + 1;
    }
    return ["ready", "partial", "failed", "interrupted"].includes(job.status);
  }, { timeout: scan ? 900_000 : 180_000, intervals: [500, 1500, 3000] }).toBe(true);
  return job;
}

async function verifySavedImages(page, active) {
  expect(active.id).toMatch(/^[a-f0-9]{32}$/);
  const artifact = path.join(profileRoot, "data/runtime/cameras/source-panorama/artifacts", active.id);
  const hashes = {};
  for (const [filename, url] of [
    ["panorama.png", active.image_url], ["thumbnail.jpg", active.thumbnail_url], ["coverage.png", active.coverage_url],
  ]) {
    expect(url).toBeTruthy();
    const response = await page.request.get(url);
    expect(response.status()).toBe(200);
    expect(response.headers()["content-type"]).toMatch(/^image\//);
    hashes[filename] = createHash("sha256").update(await response.body()).digest("hex");
    const saved = await fs.readFile(path.join(artifact, filename));
    expect(hashes[filename]).toBe(createHash("sha256").update(saved).digest("hex"));
    const dimensions = await page.evaluate(async src => {
      const image = new Image();
      image.src = src;
      await image.decode();
      return [image.naturalWidth, image.naturalHeight];
    }, url);
    expect(dimensions.every(value => value > 0)).toBe(true);
    if (filename !== "thumbnail.jpg") expect(dimensions).toEqual([active.width, active.height]);
  }
  return hashes;
}

function gallery(page) {
  const started = Date.now();
  const frames = [];
  const bundle = process.env.TOPOSYNC_ONBOARDING_BUNDLE;
  if (bundle && !/^[a-f0-9]{64}$/.test(bundle)) throw new Error("Invalid bundle digest");
  const revision = bundle || execFileSync("git", ["rev-parse", "--short", "HEAD"], { encoding: "utf8" }).trim();
  const state = {
    profile, locale, revision, viewport: page.viewportSize(), startedAt: new Date(started).toISOString(),
    detectorSource: process.env.TOPOSYNC_ONBOARDING_MODEL_SOURCE, detectorId: "rfdetr_det_medium",
    profileLength: profileRoot.length, localChanges: bundle ? null : Boolean(execFileSync("git", ["status", "--porcelain"], {encoding:"utf8"}).trim()),
    status: "em andamento", stage: local("Primeiro acesso", "First sign-in"), frames,
  };
  async function update() {
    state.durationMs = Date.now() - started;
    await fs.writeFile(path.join(directory, "resultado.json"), JSON.stringify(state, null, 2) + "\n");
    const width = state.viewport.width;
    const detector = { extension: local("na extensão", "in the extension"), missing: local("ausente no início", "initially unavailable"), supplied: local("fornecido no teste", "provided for testing") }[state.detectorSource];
    const status = local(state.status, { "em andamento": "in progress", concluído: "completed", inconclusivo: "inconclusive", falhou: "failed", bloqueado: "blocked" }[state.status]);
    const title = process.env.TOPOSYNC_ONBOARDING_PANORAMA_ONLY === "1"
      ? local("Preparar a imagem da câmera", "Prepare the camera image") : local("Primeiro aviso com imagem", "First notification with an image");
    const discovery = state.discovery;
    const devices = discovery?.devices === 1 ? local("câmera", "camera") : local("câmeras", "cameras");
    const requests = discovery?.requests === 1 ? local("pedido da tela", "request from the screen") : local("pedidos da tela", "requests from the screen");
    const titles = frames.map(frame => `<option value="${frame.id}">${escape(frame.title)}</option>`).join("");
    await fs.writeFile(path.join(directory, "index.html"), `<!doctype html>
<html lang="${locale}"><meta charset="utf-8"><meta name="viewport" content="width=device-width,initial-scale=1">
<title>${title} · Toposync</title>
<style>
*{box-sizing:border-box}body{max-width:1420px;margin:auto;padding:0 clamp(12px,3vw,44px);background:#0d1421;color:#edf2fa;font:16px/1.5 system-ui}h1{margin:28px 0 8px;line-height:1.2}
small,figcaption{color:#a3b4cc}strong{color:#82e6da}nav{position:sticky;top:0;display:flex;gap:8px;background:#0d1421;padding:12px 0;z-index:1}
button,select{font:inherit;color:inherit;padding:9px;border-radius:9px;border:1px solid #385069;background:#192739;cursor:pointer;min-width:0}
select{flex:1}button:disabled{opacity:.5;cursor:default}figure{margin:16px 0 36px;scroll-margin-top:85px}img{width:100%;max-width:${width}px;height:auto;display:block;margin:auto;border:1px solid #385069}
figcaption{display:flex;justify-content:space-between;gap:12px;margin-bottom:10px}a{color:#9ce6f0}.label{white-space:nowrap}
@media(max-width:580px){button{font-size:.8em}figcaption{flex-wrap:wrap}body{font-size:14px}}
</style>
<h1>${title}</h1>
<strong>${escape(status)} · ${escape(state.stage)}</strong>
<p>${escape(profile)} · ${locale} · ${width} × ${state.viewport.height} · Detector ${escape(detector)} · ${frames.length} ${frames.length === 1 ? local("captura", "screenshot") : local("capturas", "screenshots")}</p>
${discovery ? `<p>${profile === "virtual" ? local("Busca virtual isolada", "Isolated virtual discovery") : local("Busca na rede física", "Local network discovery")} · ${discovery.devices} ${devices} · ${number.format(discovery.durationMs)} ms · ${discovery.requests} ${requests}</p>` : ""}
<small>${escape(state.revision)}${state.localChanges ? local(" com mudanças locais", " with local changes") : ""} · ${escape(state.startedAt)} · ${local("Tempo do teste", "Test duration")} ${number.format(state.durationMs/1000)} s</small>
${state.reason ? `<p>${escape(state.reason)}</p>` : ""}
<nav><button id="prev">${local("Anterior", "Previous")}</button><select id="step" aria-label="${local("Ir para uma captura", "Go to screenshot")}">${titles}</select><button id="next">${local("Próxima", "Next")}</button></nav>
${frames.map(frame => `<figure id="${frame.id}"><figcaption><a href="#${frame.id}">${escape(frame.title)}</a><span class="label">${number.format(frame.seconds)} s</span></figcaption><a href="${frame.file}"><img src="${frame.file}" width="${width}" height="${state.viewport.height}" alt="${escape(frame.title)}" loading="lazy"></a></figure>`).join("\n")}
<script>
const frames = [...document.querySelectorAll("figure")];
const step = document.querySelector("#step"), prev = document.querySelector("#prev"), next = document.querySelector("#next");
function sync() {
  const index = frames.findLastIndex(item => item.getBoundingClientRect().top <= innerHeight * .4);
  step.selectedIndex = Math.max(0, index);
  prev.disabled = index <= 0; next.disabled = step.selectedIndex >= frames.length - 1;
}
function show(index) { const item = frames[index]; if (item) location.hash = item.id; }
step.onchange = () => show(step.selectedIndex);
prev.onclick = () => show(step.selectedIndex - 1); next.onclick = () => show(step.selectedIndex + 1);
addEventListener("scroll", sync, {passive:true}); sync();
addEventListener("keydown", event => {
  if(event.target === step || event.altKey || event.ctrlKey || event.metaKey) return;
  if(event.key === "ArrowLeft") prev.click();
  if(event.key === "ArrowRight") next.click();
});
</script></html>`);
  }
  return {
    state, update, setPage(next) { page = next; },
    async capture(identifier, title) {
      if (profile === "virtual" && !process.env.TOPOSYNC_ONBOARDING_CAMERA_CONFIG && identifier !== "bloqueio") {
        const copy = await page.evaluate(() => [
          ...document.body.innerText.split("\n"),
          ...Array.from(document.querySelectorAll("[aria-label],[title],[placeholder]")).filter(el => el.getClientRects().length)
            .flatMap(el => ["aria-label", "title", "placeholder"].map(attribute => el.getAttribute(attribute))).filter(Boolean),
        ]);
        const wrongLanguage = local(
          /\b(?:Ground floor|Frigate integration|Camera address|Save camera|Open notification|Capture stopped|View notifications for|Active mapping|Download and prepare automatically)\b|^LIVE$/,
          /\b(?:Térreo|Integração com Frigate|Endereço da câmera|Salvar câmera|Abrir aviso|Captura interrompida|Ver avisos de|Mapeamento ativo|Baixar e preparar automaticamente)\b/,
        );
        const missing = /\{\{[\w.-]+\}\}|^(?:core\.ui|core\.actions|ext\.cameras|activity)\.[\w.-]+$/;
        const failures = [...new Set(copy.filter(value => wrongLanguage.test(value) || missing.test(value)))];
        expect(failures, identifier + " (" + locale + ")").toEqual([]);
      }
      const file = identifier + ".png";
      const mask = page.locator("[data-testid=camera-device-settings] .field").filter({
        has: page.getByText(/^(Endereço ONVIF|Usuário ONVIF|Senha ONVIF|Endereço do vídeo RTSP|URL RTSP|(?:Usuário|Senha) do (?:stream|vídeo)|ONVIF (?:address|user|password)|RTSP (?:video address|URL)|(?:Video|Stream) (?:username|password))/i),
      });
      const passwords = page.locator('input[type="password"]');
      const masks = profile === "virtual" ? [] : [mask, page.locator('[data-testid="camera-device-settings"] input'),
        page.locator(".cameraSettingsPanel details .settingsListMeta"),
        page.locator(".cameraSettingsPanel details .settingsListTitle").filter({hasText: /(?:\d+\.){3}\d+|:|@/}),
        page.locator(".cameraSettingsPanel details details .settingsStatusMuted")];
      if (await passwords.evaluateAll(fields => fields.some(input => input.value.length > 0))) masks.push(passwords);
      await page.screenshot({ path: path.join(directory, file), animations: "disabled", mask: masks, maskColor: "#26333e" });
      const elapsedMs = Date.now() - started;
      frames.push({ id: identifier, stage: state.stage, file, title, elapsedMs, seconds: Math.round(elapsedMs / 100) / 10 });
      await update();
    },
  };
}

test(local("instalação limpa até a primeira notificação com imagem", "clean installation to first notification with a photo"), async ({ page }) => {
  let pageErrors = 0;
  const searches = [];
  page.on("request", request => {
    if (request.url().endsWith("/api/cameras/onvif/discover")) searches.push(request.method());
  });
  page.on("pageerror", () => { pageErrors++; });
  const evidence = gallery(page);
  const { capture, state } = evidence;
  await evidence.update();
  try {
    const native = process.env.TOPOSYNC_ONBOARDING_NATIVE === "1";
    const proofPath = path.join(directory, "desktop-open");
    async function launch() {
      await expect.poll(() => fs.access(proofPath).then(() => true, () => false), {timeout: 30000}).toBe(true);
      const proof = await fs.readFile(proofPath, "utf8");
      await fs.unlink(proofPath);
      return "#desktop=" + proof;
    }
    await page.goto(native ? "/" + await launch() : "/");
    const createOwner = button(page, local("Criar minha conta", "Create my account"));
    await expect(createOwner).toBeVisible();
    await expect(page.locator("html")).toHaveAttribute("lang", locale);
    await capture("01-primeiro-acesso", local("01 · Primeiro acesso", "01 · First sign-in"));
    await page.locator("#setupUsername").fill("onboarding");
    if (profile === "virtual") {
      const other = local("en", "pt-BR");
      await page.getByRole("button", { name: local("English", "Português (Brasil)"), exact: true }).click();
      await expect(page.locator("html")).toHaveAttribute("lang", other);
      await expect(button(page, local("Create my account", "Criar minha conta"))).toBeVisible();
      await expect(page.locator("#setupUsername")).toHaveValue("onboarding");
      await page.getByRole("button", { name: local("Português (Brasil)", "English"), exact: true }).click();
      await expect(page.locator("html")).toHaveAttribute("lang", locale);
      await expect(page.locator("#setupUsername")).toHaveValue("onboarding");
    }
    const password = randomBytes(20).toString("hex");
    await page.getByLabel(local("Senha", "Password"), { exact: true }).fill(password);
    await page.getByLabel(local("Confirmar senha", "Confirm password"), { exact: true }).fill(password);
    await createOwner.click();
    const start = button(page, local("Configurar meu primeiro aviso", "Set up my first notification"));
    await expect(start).toBeVisible();
    const initial = (await (await page.request.get("/api/automatic")).json()).configuration;
    expect(initial.enabled).toBe(true);
    expect(initial.managed_owner_id).toBeTruthy();
    expect(initial.defaults["core.live_observation"].enabled).toBe(true);
    await capture("02-primeira-tela", local("02 · Primeira tela", "02 · Welcome screen"));
    if (native) {
      expect(new URL(page.url()).hash).toBe("");
      const home = page.url();
      await page.goto("/settings?panel=__desktop_notifications__");
      const enabled = page.getByRole("checkbox", { name: local("Mostrar avisos neste computador", "Show notifications on this computer") });
      const priority = page.getByRole("combobox", { name: local("Quais avisos receber", "Notifications to receive") });
      await expect(enabled).toBeChecked();
      await expect(priority).toHaveValue("high");
      await capture("02a-avisos", local("02a · Avisos neste computador", "02a · Notifications on this computer"));
      if (profile === "virtual") {
        await enabled.click();
        await expect(priority).toBeDisabled();
        await page.reload();
        await expect(enabled).toBeEnabled();
        await expect(enabled).not.toBeChecked();
        await enabled.click();
        await expect(priority).toBeEnabled();
        await priority.selectOption("medium");
        await expect(priority).toHaveValue("medium");
        await priority.selectOption("high");
        await expect(priority).toHaveValue("high");
      }
      await page.goto(home);
      await expect(start).toBeVisible();
    }
    const camera = await cameraSettings();
    const areaName = camera.areaName || local("Garagem", "Garage");
    const activityName = local("Presença · ", "Presence · ") + areaName;
    state.stage = local("Marcar o lugar", "Mark the area");
    await start.focus();
    await page.keyboard.press("Enter");
    const drawing = page.getByLabel(local("Área de desenho da composição", "Composition drawing area"));
    await expect(drawing).toBeVisible();
    await expect(page.getByText(local("Marque uma área · Térreo", "Mark an area · Ground floor"), {exact: true})).toBeVisible();
    await capture("03-editor-da-composicao", local("03 · Planta pronta para desenhar", "03 · Floor plan ready for drawing"));
    await clickRelative(drawing, [0.41, 0.38]);
    await clickRelative(drawing, [0.67, 0.68]);
    const area = page.getByRole("dialog");
    await area.getByLabel(local("Nome da área", "Area name")).fill(areaName);
    await capture("04-area-na-composicao", local("04 · Conferência do lugar", "04 · Review the area"));
    await button(area, local("Salvar área e conectar câmera", "Save area and connect camera")).click();
    state.stage = local("Cadastro da câmera", "Add a camera");
    const add = button(page, camera.onvif ? local("Adicionar ONVIF", "Add ONVIF") : local("Já tenho o endereço do vídeo", "I have the video address"));
    await expect(add).toBeVisible();
    await capture("05-cadastro", local("05 · Conectar câmera", "05 · Connect a camera"));
    const discover = discoveryMode !== "manual" && (camera.onvif || discoveryMode === "empty");
    if (discover) await findCamera(page, camera, evidence, searches);
    else await add.click();
    state.stage = local("Cadastro da câmera", "Add a camera");
    const device = page.getByTestId("camera-device-settings");
    await field(device, local("Apelido", "Nickname")).fill(camera.name);
    if (camera.onvif) {
      if (!discover) await field(device, local("Endereço ONVIF", "ONVIF address")).fill(camera.onvif.xaddr);
      await device.getByLabel(discover ? local("Usuário da câmera", "Camera username") : local("Usuário ONVIF", "ONVIF user"), {exact: true}).fill(camera.onvif.username || "");
      await device.getByLabel(discover ? local("Senha da câmera", "Camera password") : local("Senha ONVIF", "ONVIF password"), {exact: true}).fill(camera.onvif.password || "");
      const inspection = page.waitForResponse(response => response.url().endsWith("/api/cameras/onvif/inspect"));
      await button(device, local("Buscar vídeos da câmera", "Find camera videos")).click();
      const inspected = await inspection;
      expect(inspected.ok()).toBe(true);
      const sources = (await inspected.json()).profiles;
      expect(sources.length, local("A câmera deve devolver ao menos uma fonte de vídeo",
        "The camera must return at least one video source")).toBeGreaterThan(0);
      if (state.discovery) state.discovery.profiles = sources.length;
    } else {
      await field(device, local(/^(URL|Endereço).*RTSP$/i, /^RTSP (video address|URL)$/i)).fill(camera.rtsp);
    }
    const saveCamera = button(device, local("Salvar câmera", "Save camera"));
    await expect(saveCamera).toBeEnabled({ timeout: 45_000 });
    await capture("05b-fonte", local("05b · Fonte principal", "05b · Main video source"));
    await saveCamera.click();
    state.stage = local("Ativar vídeo e confirmar a imagem", "Enable video and confirm the image");
    const check = page.getByTestId("camera-video-check");
    const activateVideo = button(check, local("Ativar vídeo e testar", "Enable video and test"));
    const confirmVideo = button(check, local("Esta é a câmera certa", "This is the right camera"));
    await expect(activateVideo.or(confirmVideo).first()).toBeVisible({ timeout: 35_000 });
    await check.scrollIntoViewIfNeeded();
    await capture("06-camera-salva", local("06 · Câmera salva e estado do vídeo", "06 · Saved camera and video status"));
    expect(searches).toEqual(discover ? ["POST"] : []);
    const direct = process.env.TOPOSYNC_ONBOARDING_STREAMING === "disabled";
    if (direct) {
      await expect(activateVideo).toHaveCount(0);
      await expect(check.locator("img")).toBeVisible();
    } else if (await activateVideo.isVisible()) await activateVideo.click();
    await expect(confirmVideo).toBeEnabled({ timeout: 100_000 });
    await confirmVideo.scrollIntoViewIfNeeded();
    await capture("07-video-ao-vivo", direct ? local("07 · Foto de conferência", "07 · Camera snapshot") : local("07 · Vídeo da fonte selecionada", "07 · Video from the selected source"));
    await confirmVideo.click();
    state.stage = local("Posicionar a câmera", "Place the camera");
    await expect(drawing).toBeVisible();
    await capture("07a-posicionar", local("07a · Posicionar a câmera na planta", "07a · Place the camera on the floor plan"));
    await clickRelative(drawing, [0.37, 0.43]);
    const prepare = button(page, local("Preparar imagem da câmera", "Prepare camera image"));
    await expect(prepare).toBeVisible();
    await capture("08-camera-posicionada", local("08 · Câmera e área na mesma planta", "08 · Camera and area on the same floor plan"));
    const scan = camera.onvif && camera.scan === true;
    const assisted = scan && profile !== "virtual" && process.env.TOPOSYNC_ONBOARDING_WAIT_FOR_OPERATOR === "1";
    if (assisted) await confirmOneScan(evidence);
    const prepared = scan && page.waitForResponse(response =>
      new URL(response.url()).pathname.endsWith("/panorama/prepare") && response.request().method() === "POST");
    await prepare.click();
    state.stage = local("Preparar a imagem de referência", "Prepare the reference image");
    const panorama = page.getByTestId("camera-source-panorama");
    const panoramaOnly = process.env.TOPOSYNC_ONBOARDING_PANORAMA_ONLY === "1";
    const movablePhoto = camera.expectMovablePhoto === true;
    if (movablePhoto) expect(scan || panoramaOnly || profile === "virtual").toBe(false);
    const action = panorama.getByTestId(scan ? "panorama-generate" : "panorama-photo");
    const preparation = scan && await (await prepared).json();
    if (scan) {
      state.preparation = { decision: preparation.decision, reason: preparation.reason, fields: preparation.unknown_fields,
        temporaryReturn: preparation.temporary_return_needed };
      if (!["scan", "confirm"].includes(preparation.decision)) {
        await capture("08b-referencia", local("08b · Varredura indisponível", "08b · Scan unavailable"));
        throw new Error(local("O preparo não liberou a varredura.", "The camera is not ready to scan."));
      }
      if (assisted) {
        expect(preparation.temporary_return_needed).toBe(false);
        expect((preparation.unknown_fields || []).every(field =>
          ["auto_tracking", "automatic_return", "patrol"].includes(field))).toBe(true);
      }
    }
    await expect(action).toBeEnabled({timeout:45_000});
    const reference = new URL(page.url()).searchParams;
    state.cameraId = reference.get("camera_id");
    state.sourceId = reference.get("source_id");
    state.compositionId = reference.get("return_composition_id");
    state.elementId = reference.get("return_element_id");
    expect([state.cameraId, state.sourceId, state.compositionId, state.elementId].every(Boolean)).toBe(true);
    await action.scrollIntoViewIfNeeded();
    await capture("08b-referencia", local("08b · Preparação da imagem de referência", "08b · Prepare the reference image"));
    if (scan) {
      const confirmation = preparation.decision === "confirm";
      await expect(action).toHaveAttribute("data-requires-confirmation", String(confirmation));
      if (confirmation && !assisted) throw new Error(local("A varredura exige confirmação local para esta tentativa.",
        "This scan requires local confirmation before it can start."));
      state.stage = local("Acompanhar a panorâmica e o retorno da câmera", "Follow panorama capture and camera return");
    }
    const jobStarted = page.waitForResponse(response =>
      new URL(response.url()).pathname.endsWith("/panorama/jobs") && response.request().method() === "POST");
    await action.click({timeout: 10_000});
    state.panorama = scan ? "varredura" : "referência de imagem única";
    const startResponse = await jobStarted;
    expect(startResponse.ok(), local("A interface precisa iniciar a aquisição da referência",
      "The interface must start capturing the reference image")).toBe(true);
    await capture("09-aquisicao", local("09 · Aquisição da referência", "09 · Capture the reference")).catch(() => { state.missingFrames = ["09-aquisicao"]; });
    const job = await observeAcquisition(page, (await startResponse.json()).job, scan, evidence);
    const decision = job.coverage_progress?.decision;
    state.panoramaResult = { id: job.id, artifact: job.artifact_id, status: job.status, frames: job.captures_accepted,
      physicalState: job.physical_state, kind: job.result_kind, attempted: job.movement_attempted,
      fallback: job.fallback_reason, outcomes: job.outcomes, issues: job.issue_codes,
      criteria: decision?.criteria, extents: decision?.observed?.extents, routeComplete: decision?.route_complete,
      approval: decision?.coverage_approval };
    await evidence.update();
    const submitted = startResponse.request().postDataJSON();
    expect(submitted.recognize_presets).toBe(false);
    if (scan) {
      expect(submitted.preparation.version).toBe(1);
      expect(submitted.preparation.confirmed_fields || []).toEqual(preparation.unknown_fields || []);
    }
    if (job.error) {
      throw new Error(job.error.code + " · " + job.error.message);
    }
    await expect(panorama.locator(".sourcePanoramaImage").first()).toBeVisible();
    await panorama.locator(".sourcePanoramaImage").first().scrollIntoViewIfNeeded();
    await capture("10-referencia", job.status === "partial" ? local("10 · Referência parcial", "10 · Partial reference") : local("10 · Referência salva", "10 · Saved reference"));

    const sourceUrl = startResponse.url().replace(/\/jobs$/, "");
    const referenceResponse = await page.request.get(sourceUrl);
    expect(referenceResponse.ok()).toBe(true);
    const { active } = await referenceResponse.json();
    expect(active?.id).toBe(job.artifact_id);
    expect(active?.projection).toBe(job.result_kind === "photo" ? "image_plane" : "equirectangular");
    state.panoramaResult.hashes = await verifySavedImages(page, active);
    state.panoramaResult.imagesVerified = true;
    if (scan && job.result_kind !== "photo") {
      state.panoramaResult.evidence = await verifyPanorama(profileRoot, job);
    }
    expect(state.missingFrames || []).toEqual([]);
    expect(pageErrors).toBe(0);
    if (scan && (job.status !== "ready" || job.result_kind !== "panorama" || job.physical_state !== "restored"
        || job.outcomes?.return !== "verified" || job.outcomes?.reconstruction !== "ready"
        || !["completed", "sufficient"].includes(job.outcomes?.acquisition)
        || !state.panoramaResult.evidence?.geometryApproved || state.panoramaResult.evidence.uncertainMovement
        || !decision?.route_complete || !decision.sufficient
        || decision?.coverage_approval === "pending_visual_acceptance")) {
      state.status = "inconclusivo";
      state.reason = [
        job.result_kind === "photo" ? local("Foi salva apenas uma foto.", "Only a photo was saved.") : local("A panorâmica ainda não foi aprovada.", "The panorama has not been approved yet."),
        decision?.route_complete === false ? local("Faltou cobrir parte da área.", "Part of the area is missing.") : "",
        job.outcomes?.return === "pending" && job.physical_state === "stopped"
          ? local("A câmera parou sem tentar voltar. Confira a posição no vídeo.", "The camera stopped without attempting to return. Check its position in the video.")
          : job.physical_state !== "restored" ? local("O retorno ao ponto inicial não foi confirmado.", "The return to the starting position was not confirmed.") : "",
      ].filter(Boolean).join(" ");
      throw new Error(state.reason);
    }
    if (job.movement_attempted || job.physical_state !== "not_applicable") expect(job.physical_state).toBe("restored");
    if (movablePhoto) expect(job.result_kind).toBe("photo");
    if (panoramaOnly) {
      expect(pageErrors).toBe(0);
      state.status = "concluído";
      return;
    }

    state.stage = local("Mapear na composição", "Map the camera to the floor plan");
    await button(page, local("Continuar mapeamento", "Continue mapping")).scrollIntoViewIfNeeded();
    await capture("10b-continuar", local("10b · Ir da referência ao mapeamento", "10b · Continue from reference to mapping"));
    await button(page, local("Continuar mapeamento", "Continue mapping")).click();
    const wizard = page.getByTestId("camera-panorama-mapping");
    const useSaved = button(wizard, local("Usar panorâmica salva", "Use saved panorama"));
    await expect(wizard.locator(".cameraPanoramaViews").or(useSaved)).toBeVisible();
    if (await useSaved.isVisible()) await useSaved.click();
    await expect(wizard.locator(".cameraPanoramaViews")).toBeVisible();
    if (page.viewportSize().width >= 1366) {
      await expect(wizard.locator(".cameraPanoramaViews")).toBeInViewport({ ratio: 0.99 });
    }
    await capture("11-mapeamento-aberto", local("11 · As duas vistas do mapeamento", "11 · Both mapping views"));
    const points = camera.mappingPoints;
    if (!points || points.length < 4) throw new Error(local(
      "O perfil precisa de quatro pares reconhecíveis no chão para continuar o mapeamento.",
      "To continue mapping, the profile needs four pairs of matching floor points."));
    const plan = wizard.locator("canvas").first();
    const image = wizard.getByRole("img", { name: local("Panorâmica capturada da câmera", "Captured camera panorama"), exact: true });
    const narrow = await button(wizard, local("Planta", "Floor plan")).isVisible();
    for (const [index, point] of points.slice(0, 4).entries()) {
      const addPoint = button(wizard, local("Adicionar ponto", "Add point"));
      if (index > 0 || await addPoint.isVisible() && await addPoint.isEnabled()) await addPoint.click();
      if (narrow) await button(wizard, local("Imagem da câmera", "Camera image")).click();
      await clickRelative(image, point.image);
      if (index === 0) await capture("11a-primeira-marca", local("11a · Primeiro ponto marcado na imagem", "11a · First point marked on the image"));
      if (narrow) await button(wizard, local("Planta", "Floor plan")).click();
      await clickRelative(plan, point.plan);
      if (index === 0) await capture("11b-primeiro-par", local("11b · O mesmo ponto na planta", "11b · Matching point on the floor plan"));
      const saved = page.waitForResponse(response =>
        new URL(response.url()).pathname.endsWith("/points") && response.request().method() === "PUT");
      const confirmPair = button(wizard, local("Confirmar par", "Confirm pair"));
      await confirmPair.click();
      expect((await saved).ok(), local("O par de pontos precisa ser salvo", "The pair of points must be saved")).toBe(true);
      // The response can precede the editor leaving the previous point.
      await expect(confirmPair).toBeHidden();
      await expect(addPoint).toBeEnabled();
    }
    await expect(button(wizard, local("Usar este mapeamento", "Use this mapping"))).toBeEnabled();
    if (narrow && !(await plan.isVisible())) await button(wizard, local("Planta", "Floor plan")).click();
    await clickRelative(plan, [0.53, 0.52]);
    await capture("12-previa-do-mapeamento", local("12 · Quatro correspondências e prévia", "12 · Four matching pairs and preview"));
    await button(wizard, local("Usar este mapeamento", "Use this mapping")).click();
    await expect(wizard.getByText(local("Mapeamento ativo", "Active mapping"), { exact: true }).first()).toBeVisible();
    await capture("13-mapeamento-ativo", local("13 · Mapeamento ativo", "13 · Active mapping"));

    const configure = button(wizard, local("Configurar aviso nesta área", "Set up a notification for this area"));
    if (movablePhoto) {
      await expect(wizard.getByRole("status").filter({hasText: local(/câmera móvel, prepare uma panorâmica/, /moving camera, prepare a panorama/)})).toBeVisible();
      await expect(configure).toHaveCount(0);
      expect(pageErrors).toBe(0);
      state.status = "bloqueado";
      state.reason = local("O mapa da foto foi salvo. A câmera pode mudar de posição e precisa de uma panorâmica para localizar pessoas ao vivo.", "The photo mapping was saved. This camera can move and needs a panorama to locate people in live video.");
      await capture("13a-foto-movel", local("13a · Limite da foto de uma câmera móvel", "13a · Limitations of a photo from a moving camera"));
      return;
    }
    state.stage = local("Configurar o primeiro aviso", "Configure the first notification");
    await configure.click();
    const review = button(page, local("Revisar atividade", "Review activity"));
    const photos = page.getByRole("radio", { name: local(/Guardar imagens deste aviso/, /Save images with this notification/) });
    await expect(photos).toBeVisible();
    await capture("14-automatico", local("14 · Área, câmera e escolhas do aviso", "14 · Area, camera and notification settings"));
    await photos.check();
    await expect(review).toBeEnabled();
    await review.scrollIntoViewIfNeeded();
    await capture("15-editar-atividade", local("15 · Consentimento para guardar imagens", "15 · Consent to save images"));
    const previewResponse = page.waitForResponse(response => response.url().endsWith("/api/automatic/preview") && response.ok());
    const reviewStart = Date.now();
    await review.click();
    const preview = await (await previewResponse).json();
    state.previewMs = Date.now() - reviewStart;
    const [activity] = Object.values(preview.activities);
    const missing = activity?.issues?.some(issue => issue.code === "vision_model_artifact_missing");
    const startObserving = local("Salvar e começar a observar", "Save and start observing");
    const save = button(page, startObserving);
    if (process.env.TOPOSYNC_ONBOARDING_MODEL === "clean") expect(missing).toBe(true);
    if (process.env.TOPOSYNC_ONBOARDING_MODEL_SOURCE !== "missing") expect(Boolean(missing)).toBe(false);
    if (missing) {
      const prepareDetector = button(page, local("Preparar detecção neste computador", "Prepare detection on this computer"));
      const preparation = page.locator("[data-detector-state]").first();
      const started = Date.now();
      await expect(preparation).toHaveAttribute("data-detector-state", /^(missing|unavailable|failed|unsupported)$/, {timeout: 35_000});
      state.modelCheckMs = Date.now() - started;
      expect(await preparation.getAttribute("data-detector-state")).toBe("missing");
      await expect(prepareDetector).toBeVisible();
      state.reviewMs = Date.now() - reviewStart;
      if (process.env.TOPOSYNC_ONBOARDING_CHECK_REVIEW === "1") {
        state.recheckMs = [];
        const refresh = button(preparation, local("Verificar novamente", "Check again"));
        for (let i = 0; i < 2; i++) {
          const request = page.waitForResponse(response =>
            new URL(response.url()).searchParams.get("preparation_model") === state.detectorId);
          const requestedAt = Date.now();
          await refresh.click();
          expect((await request).ok()).toBe(true);
          await expect(prepareDetector).toBeVisible();
          state.recheckMs.push(Date.now() - requestedAt);
        }
      }
      await expect(save).not.toBeEnabled();
      await capture("16a-sem-detector", local("16a · Primeiro acesso sem detector disponível", "16a · First use without a detector"));
      await prepareDetector.click();
      await expect(page.getByRole("checkbox", { name: local(/Autorizo o Toposync a baixar/, /I authorize Toposync to download/) })).not.toBeChecked();
      await capture("16b-consentimento", local("16b · Permissão para preparar o detector", "16b · Permission to prepare the detector"));
      if (process.env.TOPOSYNC_ONBOARDING_INSTALL_MODEL !== "1") {
        await button(page, local("Cancelar", "Cancel")).click();
        await expect(prepareDetector).toBeVisible();
        await button(page, local("Salvar para depois", "Save for later")).click();
        await expect(button(page, local("Retomar atividade", "Resume activity"))).toBeVisible();
        await capture("16c-adiado", local("16c · Atividade salva sem ativação e sem download", "16c · Activity saved without activating or downloading"));
        state.status = "bloqueado";
        state.reason = local("Preparo do detector requer consentimento. Nenhum download foi iniciado.", "Preparing the detector requires consent. No download started.");
        expect(pageErrors).toBe(0);
        if (process.env.TOPOSYNC_ONBOARDING_MODEL !== "clean") throw new Error(state.reason);
        return;
      }
      await page.getByRole("checkbox", { name: local(/Autorizo o Toposync a baixar/, /I authorize Toposync to download/) }).check();
      await button(page, local("Baixar e preparar automaticamente", "Download and prepare automatically")).click();
      await capture("16c-preparando", local("16c · Preparando a detecção", "16c · Preparing detection"));
    }
    if (missing) {
      const panel = page.locator("[data-detector-state]").first();
      const start = Date.now();
      state.preparation = [];
      let previous = "";
      while (!await save.isEnabled()) {
        const [status, phase] = await panel.evaluateAll(nodes => [nodes[0]?.dataset.detectorState, nodes[0]?.dataset.detectorPhase]);
        const key = [status, phase].join("/");
        if (key !== previous) {
          state.preparation.push({status, phase, ms: Date.now() - start});
          await evidence.update();
          previous = key;
        }
        if (["failed", "unavailable", "unsupported"].includes(status)) throw new Error("Detector: " + key);
        if (Date.now() - start > 90_000 && !state.slowPreparation) {
          state.slowPreparation = true;
          await capture("16d-progresso", local("Preparação em andamento", "Preparation in progress"));
        }
        if (Date.now() - start > 40 * 60_000) throw new Error("Detector preparation timed out");
        await page.waitForTimeout(750);
      }
      state.preparationMs = Date.now() - start;
    }
    await expect(save).toBeEnabled({timeout: 30_000});
    await save.scrollIntoViewIfNeeded();
    await capture("16-revisar-atividade", local("16 · Revisão concluída", "16 · Review complete"));
    const applied = page.waitForResponse(response => response.url().endsWith("/api/automatic") && response.request().method() === "PUT");
    await save.click();
    const result = await (await applied).json();
    const [intent] = result.configuration.intents;
    expect(result.configuration.intents).toHaveLength(1);
    expect(intent.name).toBe(activityName);
    expect(intent.scope.kind).toBe("physical_area");
    expect(intent.scope.camera_ids).toEqual([state.cameraId]);
    expect(intent.scope.composition_id).toBe(state.compositionId);
    expect(intent.consequence.parameters).toMatchObject({notice: "in_app", captures_enabled: true});
    expect(result.activities[intent.id].sources).toEqual([expect.objectContaining({camera_id: state.cameraId, source_id: state.sourceId})]);
    state.activityId = intent.id;
    state.areaId = intent.scope.area_id;
    await expect(button(page, local("Pausar atividade", "Pause activity"))).toBeVisible();
    await capture("17-automatico-ativado", local("17 · Atividade iniciada", "17 · Activity started"));
    state.stage = local("Abrir o aviso interno com imagem", "Open the in-app notification with an image");
    let notice = page.locator(".automaticNotice");
    let first = button(notice, local("Abrir aviso", "Open notification"));
    // "Observando" requires a recent result. A quiet scene with healthy video
    // already lets the operator perform the first walk through the area.
    const walk = notice.getByText(local(/Entre na área .+ e fique alguns segundos à vista da câmera/, /Walk through .+ and stay in view for a few seconds/));
    if (profile !== "virtual") {
      await expect(walk.or(first).first()).toBeVisible({ timeout: 90_000 });
      if (!await first.isVisible()) {
        await capture("17b-observando", local("17b · Vídeo disponível e aguardando a passagem", "17b · Video available, waiting for a walk-through"));
        console.log(local("O Automático aguarda uma passagem na área de teste.",
          "Automatic is waiting for someone to walk through the test area."));
      }
    }
    const delay = Number(process.env.TOPOSYNC_ONBOARDING_PASSAGE_SECONDS || 0);
    if (native) {
      expect(intent.consequence.parameters.notice_priority).toBe("high");
      const prefs = await page.request.get("/api/desktop/notifications", {headers: {"X-Toposync-Desktop": "1"}});
      expect(await prefs.json()).toMatchObject({enabled: true, minimum_priority: "high"});
      expect(delay).toBeGreaterThan(120);
    }
    const context = page.context();
    const returnUrl = page.url();
    const observed = Date.now();
    const limit = profile === "virtual" ? delay * 1000 + 120_000 : 600_000;
    const since = result.activation_started_at;
    expect(since).toBeGreaterThan(0);
    const params = new URLSearchParams({ objective_id: intent.id, in_app_only: "true",
      created_after: String(since), order: "oldest", limit: "1" });
    let registered;
    while (true) {
      const elapsed = Date.now() - observed;
      if (native && page.isClosed()) {
        const banner = await fs.readFile(path.join(directory, "desktop-banner"), "utf8").catch(() => "");
        if (banner) {
          expect(banner.trim().split("\n")).toHaveLength(1);
          state.desktopRequestMs = elapsed;
          page = await context.newPage();
          page.on("pageerror", () => { pageErrors++; });
          evidence.setPage(page);
          await page.goto(returnUrl);
          notice = page.locator(".automaticNotice");
          await button(notice, local(/Ver avisos de/, /View notifications for/)).click();
          first = notice.locator(".automaticNoticeHistory [data-occurrence-id]").first();
        }
      }
      const visible = !page.isClosed() && await first.isVisible();
      if (!registered) {
        const answer = await context.request.get("/api/activity?" + params, { timeout: 10000 });
        expect(answer.ok()).toBe(true);
        const item = (await answer.json()).occurrences[0];
        if (item) {
          expect(item.objective_id).toBe(intent.id);
          expect(item.created_at).toBeGreaterThanOrEqual(since);
          state.firstRecordMs ??= elapsed;
          if (item.in_app_notification_id) {
            registered = item;
            state.registeredMs = elapsed;
          }
        }
      }
      if (registered && visible) break;
      if (registered && elapsed - state.registeredMs > 20000) throw new Error("Notification saved but not displayed");
      if (elapsed > 120000 && !state.lateWait) {
        state.lateWait = true;
        if (profile === "virtual" && delay >= 150 && !state.firstRecordMs) {
          await expect(notice.getByText(local(/A câmera continua observando/, /The camera is still watching/))).toBeVisible();
          await expect(page.getByText(local(/Aguardando imagem da câmera/, /Waiting for a camera image/))).toHaveCount(0);
        }
        await capture("17c-espera", local("Aguardando a passagem", "Waiting for someone to enter"));
      }
      if (delay && elapsed >= delay * 1000 && !state.releasedMs) {
        expect(state.firstRecordMs).toBeUndefined();
        if (native) {
          await page.close();
          expect(context.pages()).toHaveLength(0);
          await fs.writeFile(path.join(directory, "tabs-closed"), "", {flag: "wx"});
        }
        state.releasedMs = elapsed;
        if (profile === "virtual") await fs.writeFile(path.join(directory, "passage"), "", {flag: "wx"});
        console.log(local("Pode passar agora.", "Walk through now."));
      }
      if (elapsed > limit) {
        if (profile !== "virtual" && !pageErrors && state.firstRecordMs == null) state.status = "inconclusivo";
        state.reason = state.firstRecordMs != null ? "Occurrence without notification" : "No occurrence during observation";
        throw new Error(state.reason);
      }
      await new Promise(resolve => setTimeout(resolve, 1000));
    }
    if (native) expect(state.desktopRequestMs).toBeGreaterThan(state.releasedMs);
    if (delay) expect(state.releasedMs).toBeGreaterThanOrEqual(delay * 1000);
    state.displayedMs = Date.now() - observed;
    await expect(first).toHaveAttribute("data-occurrence-id", registered.id);
    await expect(first).toHaveAttribute("data-notification-id", registered.in_app_notification_id);
    state.occurrenceId = await first.getAttribute("data-occurrence-id");
    state.notificationId = await first.getAttribute("data-notification-id");
    expect(state.occurrenceId).toBeTruthy();
    expect(state.notificationId).toBeTruthy();
    await first.scrollIntoViewIfNeeded();
    await capture("18-notificacoes", local("18 · Aviso interno recebido sem mudar o filtro", "18 · In-app notification received with the current filter"));
    const detail = page.locator(".activityView[data-occurrence-id]");
    const openOccurrence = async (open) => {
      await open.click();
      await expect(detail).toHaveAttribute("data-occurrence-id", state.occurrenceId);
      await expect(detail).toHaveAttribute("data-notification-id", state.notificationId);
      const image = detail.locator(".activitySequenceFrame img[data-image-id]:visible").first();
      await expect.poll(() => image.evaluate(item => item.complete && item.naturalWidth > 0), {timeout: 60_000}).toBe(true);
      await image.scrollIntoViewIfNeeded();
      return image.getAttribute("data-image-id");
    };
    const readFilter = () => page.evaluate(() => localStorage.getItem("toposync.notifications_filter.v2"));
    const filterBefore = await readFilter();
    state.imageId = await openOccurrence(native ? button(first, local("Abrir aviso", "Open notification")) : first);
    expect(await readFilter()).toEqual(filterBefore);
    await expect(notice.getByText(local("Este aviso está fora do filtro atual.", "This notification is outside your current filter."))).toHaveCount(0);
    expect(state.imageId).toBeTruthy();
    const imagePath = "/api/activity/" + state.occurrenceId + "/images/" + state.imageId;
    const imageResponse = await page.request.get(imagePath);
    expect(imageResponse.ok()).toBe(true);
    await capture("19-detalhe-com-imagem", local("19 · Imagem armazenada da ocorrência", "19 · Saved event image"));
    state.stage = local("Reencontrar o aviso", "Find the notification again");
    await page.reload();
    await expect(page.locator("html")).toHaveAttribute("lang", locale);
    await button(page.locator(".automaticNotice"), local(/Ver avisos de/, /View notifications for/)).click();
    const row = page.locator(`.automaticNoticeHistory [data-occurrence-id="${state.occurrenceId}"]`);
    await expect(row).toBeVisible();
    await capture("19a-historico", local("19a · Histórico da mesma atividade", "19a · Activity history"));
    await openOccurrence(button(row, local("Abrir aviso", "Open notification")));
    await capture("20-ocorrencia-reaberta", local("20 · Mesmo aviso com imagem após recarregar", "20 · Same notification with an image after reload"));
    const sameImage = await page.request.get(imagePath);
    expect(sameImage.ok()).toBe(true);
    expect((await imageResponse.body()).equals(await sameImage.body())).toBe(true);
    if (profile === "virtual") {
      state.stage = local("Pausar e retomar a mesma atividade", "Pause and resume the same activity");
      await button(notice, local("Voltar", "Back")).click();
      await button(notice, local("Voltar", "Back")).click();
      const pause = button(page, local("Pausar atividade", "Pause activity"));
      const resume = button(page, local("Retomar atividade", "Resume activity"));
      await pause.click();
      await expect(resume).toBeEnabled();
      await capture("21-pausa", local("21 · Atividade pausada, histórico preservado", "21 · Activity paused, history preserved"));
      await button(page, local("Sair", "Sign out")).first().click();
      await page.locator("#loginUsername").fill("onboarding");
      await page.locator("#loginPassword").fill(password);
      await button(page, local("Entrar", "Sign in")).click();
      await expect(resume).toBeEnabled();
      await button(notice, local(/Ver avisos de/, /View notifications for/)).click();
      await openOccurrence(button(row, local("Abrir aviso", "Open notification")));
      await capture("21b-outra-sessao", local("21b · Foto acessível após entrar novamente", "21b · Photo available after signing in again"));
      await button(notice, local("Voltar", "Back")).click();
      await button(notice, local("Voltar", "Back")).click();
      await resume.click();
      const confirmResume = button(page, startObserving);
      await expect(confirmResume).toBeEnabled();
      await confirmResume.click();
      await expect(pause).toBeEnabled();
      const again = await (await page.request.get("/api/automatic")).json();
      expect(again.configuration.intents.map(item => item.id)).toEqual([state.activityId]);
      expect(again.configuration.intents[0].requested).toBe(true);
      await capture("22-retomada", local("22 · Mesma atividade retomada", "22 · Same activity resumed"));
    }
    if (process.env.TOPOSYNC_ONBOARDING_RESTART === "1") {
      state.stage = local("Reiniciar e conferir a foto", "Restart and verify the photo");
      await button(page, local("Sair", "Sign out")).first().click();
      await expect(page.locator("#loginUsername")).toBeVisible();
      const location = page.url();
      await page.goto("about:blank");
      await fs.writeFile(path.join(directory, "restart"), "", { flag: "wx" });
      await expect.poll(() => fs.access(path.join(directory, "restarted")).then(() => true, () => false),
        { timeout: 90_000 }).toBe(true);
      await page.goto(native ? location + await launch() : location);
      await page.locator("#loginUsername").fill("onboarding");
      await page.locator("#loginPassword").fill(password);
      await button(page, local("Entrar", "Sign in")).click();
      await expect(notice).toBeVisible();
      await capture("23-reinicio", local("23 · Após reiniciar o servidor", "23 · After server restart"));
      await button(notice, local(/Ver avisos de/, /View notifications for/)).click();
      expect(await openOccurrence(button(row, local("Abrir aviso", "Open notification")))).toEqual(state.imageId);
      const reopened = await page.request.get(imagePath);
      expect(reopened.ok()).toBe(true);
      expect((await reopened.body()).equals(await imageResponse.body())).toBe(true);
      expect((await (await page.request.get("/api/automatic")).json()).configuration.intents.map(item => item.id)).toEqual([state.activityId]);
      await capture("24-foto-reaberta", local("24 · Mesma foto após reiniciar", "24 · Same photo after restart"));
      await button(notice, local("Voltar", "Back")).click();
      await button(notice, local("Voltar", "Back")).click();
      await button(page, local("Pausar atividade", "Pause activity")).click();
      await expect(button(page, local("Retomar atividade", "Resume activity"))).toBeEnabled();
    }
    expect(pageErrors).toBe(0);
    state.status = "concluído";
  } catch (error) {
    if (state.status !== "inconclusivo") {
      state.status = "falhou";
      state.reason = profile !== "virtual" ? local("A etapa não pôde ser concluída.", "This step could not be completed.") : error.message.split("\n")[0].replace(/\x1b\[[0-9;]*m/g, "");
    }
    if (!page.isClosed()) {
      await capture("bloqueio", local("Tela onde a execução parou", "Screen where the test stopped")).catch(() => {});
    }
    throw error;
  } finally {
    await evidence.update();
    console.log(local("Galeria: ", "Gallery: ") + path.join(directory, "index.html"));
  }
});
