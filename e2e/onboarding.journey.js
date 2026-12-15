const { test, expect } = require("@playwright/test");
const { createHash, randomBytes } = require("node:crypto");
const { execFileSync } = require("node:child_process");
const fs = require("node:fs/promises");
const path = require("node:path");
const { verifyPanorama } = require("./onboarding.panorama");

const { equivalent } = require("./onboarding.steps");
const directory = process.env.TOPOSYNC_ONBOARDING_RUN_DIRECTORY;
const profileRoot = process.env.TOPOSYNC_ONBOARDING_WINDOWS_PROFILE
  ? process.env.TOPOSYNC_ONBOARDING_PROFILE_ROOT : directory;
const profile = process.env.TOPOSYNC_ONBOARDING_CAMERA || "virtual";
const locale = process.env.TOPOSYNC_ONBOARDING_LOCALE || "pt-BR";
// Expectations are independent from the product catalog. Missing translations must fail.
const local = (portuguese, english) => locale === "en" ? english : portuguese;
const number = new Intl.NumberFormat(locale, { maximumFractionDigits: 1 });
const legacy = process.env.TOPOSYNC_ONBOARDING_LEGACY === "1";
const simple = process.env.TOPOSYNC_ONBOARDING_RECIPE === "people_simple";
const multiple = process.env.TOPOSYNC_ONBOARDING_MULTIPLE === "1";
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
  const scan = !legacy ? page.getByTestId("camera-discover") : button(panel, local("Procurar câmeras na minha rede", "Find cameras on my network"));
  const manual = !legacy ? page.getByTestId("camera-manual") : button(panel, local("Já tenho o endereço do vídeo", "I have the video address"));
  const choices = panel.locator(legacy ? "details .settingsListItem" : ".settingsListItem");
  const device = page.getByTestId("camera-device-settings");
  expect(requests.length).toBe(0);
  const before = await scan.boundingBox();
  const pending = page.waitForResponse(response => response.url().endsWith("/api/cameras/onvif/discover"));
  await scan.click();
  await expect(legacy ? button(panel, local("Procurando…", "Scanning…")) : scan).toBeDisabled();
  await expect(manual).toBeEnabled();
  const busy = await scan.boundingBox();
  state.scanShift = Math.hypot(busy.x - before.x, busy.y - before.y);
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

// Hold a real request until the pending state has been measured and captured.
async function whilePending(page, pattern, action, inspect) {
  let release;
  const gate = new Promise(resolve => { release = resolve; });
  const hold = async route => {
    await gate;
    await route.continue();
  };
  await page.route(pattern, hold, {times: 1});
  try {
    const [request] = await Promise.all([page.waitForRequest(pattern), action()]);
    expect(request.method()).toBe("PATCH");
    expect(request.postDataJSON().first_space).toBe(true);
    await inspect();
  } finally {
    release();
  }
}

const editor = page => page.locator(".compositionEditorRoot");
const drawing = page => editor(page).locator("canvas").first();

async function editorControls(page, open) {
  const panel = editor(page).locator("#composition-editor-controls");
  await expect(editor(page)).toBeVisible();
  if ((await panel.isVisible()) !== open) await editor(page).locator("[aria-controls=composition-editor-controls]").click();
  if (open) await expect(panel).toBeVisible();
  else await expect(panel).toBeHidden();
  return panel;
}

async function createFirstSpace(page, evidence, areaName) {
  const { capture, state } = evidence;
  const create = page.locator(".compositionsSettingsCreate");
  const name = create.locator("input");
  const save = create.locator('button[type="submit"]');
  const space = local("Minha casa", "My home");
  state.stage = local("Criar a conta", "Create account");
  await expect(name).toBeVisible();
  await expect(button(page, local("Configurar meu primeiro aviso", "Set up my first notification"))).toHaveCount(0);
  await capture("E01", local("Conta criada e cadastro de espaços aberto", "Account created, spaces open"));
  await expect(name).toHaveValue("");
  await expect(save).toBeDisabled();
  await name.focus();
  state.stage = local("Nomear o primeiro espaço", "Name the first space");
  await capture("E02", local("Primeiro espaço ainda sem nome", "First space awaiting a name"));
  await name.fill(space);
  await expect(save).toBeEnabled();
  await capture("E03", local("Nome preenchido e criação disponível", "Name entered and creation available"));
  const before = await save.boundingBox();
  state.stage = local("Criar o espaço", "Create the space");
  await whilePending(page, "**/api/compositions/*", () => name.press("Enter"), async () => {
    await expect(save).toBeDisabled();
    const busy = await save.boundingBox();
    state.createShift = Math.hypot(busy.x - before.x, busy.y - before.y);
    expect(state.createShift).toBeLessThan(1);
    await capture("E04", local("Salvamento em andamento", "Save in progress"));
  });
  await expect(drawing(page)).toBeVisible();
  await capture("E05", local("Editor do espaço em branco", "Empty space editor"));
  const index = await (await page.request.get("/api/compositions")).json();
  expect(index.compositions).toEqual([expect.objectContaining({ name: space, id: index.active_composition_id })]);
  state.compositionId = index.active_composition_id;
  if (multiple) {
    state.stage = local("Adicionar outro espaço", "Add another space");
    const switchSpace = editor(page).locator(".compositionNameButton");
    await switchSpace.click();
    const createAnother = page.locator(".compositionCreateRow input");
    await createAnother.fill(local("Escritório", "Office"));
    await createAnother.press("Enter");
    await expect(createAnother).toBeHidden();
    await switchSpace.click();
    await expect(page.locator(".compositionSelectButton")).toHaveCount(2);
    await page.locator(".compositionSelectButton").filter({ hasText: space }).click();
    await expect(switchSpace).toContainText(space);
  }
  const controls = await editorControls(page, true);
  const tools = controls.locator(".railScrollTools");
  const room = button(tools, local("Ambiente retangular", "Rectangular room"));
  const camera = button(tools, local("Câmera", "Camera"));
  state.stage = local("Ver as ferramentas", "View the tools");
  await expect(room).toBeInViewport();
  await expect(camera).toBeInViewport();
  await capture("E06", local("Ambiente e câmera entre as primeiras ferramentas", "Room and camera among the first tools"));
  if (await tools.evaluate(node => node.scrollHeight > node.clientHeight)) {
    await expect(controls.locator(".toolScrollTrack")).toBeVisible();
    await tools.evaluate(node => node.scrollTop = node.scrollHeight);
    await capture("E07", local("Fim da lista de ferramentas", "End of tool list"));
    await tools.evaluate(node => node.scrollTop = 0);
  }
  state.stage = local("Desenhar um ambiente", "Draw a room");
  await room.click();
  await editorControls(page, false);
  await clickRelative(drawing(page), [0.41, 0.38]);
  await clickRelative(drawing(page), [0.67, 0.68]);
  const area = page.getByRole("dialog");
  await field(area, local(/Nome da área/, /Area name/)).fill(areaName);
  await button(area, local("Fechar", "Close")).first().click();
  await expect(area).toBeHidden();
  await capture("E08", local("Ambiente com paredes e área", "Room with walls and floor area"));
  state.stage = local("Voltar à tela inicial", "Go back to the home screen");
  await button(editor(page), local("Voltar", "Back")).click();
  const edit = button(page, local("Editar", "Edit")).first();
  await expect(edit).toBeVisible();
  await capture("E09", local("Tela inicial com o espaço", "Home screen with the space"));
  await edit.click();
  await expect(drawing(page)).toBeVisible();
  await expect.poll(async () => {
    const current = await (await page.request.get("/api/composition")).json();
    return {
      space: current.id,
      walls: current.elements.filter(item => item.type === "com.toposync.structural.wall").length,
      areas: current.elements.filter(item => item.type === "com.toposync.structural.area").map(item => item.name),
    };
  }).toEqual({space: state.compositionId, walls: 4, areas: [areaName]});
  state.stage = local("Reabrir o espaço", "Reopen the space");
  await capture("E10", local("Espaço reaberto no editor", "Space reopened in the editor"));
  const panel = await editorControls(page, true);
  state.stage = local("Adicionar a primeira câmera", "Add the first camera");
  await button(panel.locator(".railScrollTools"), local("Câmera", "Camera")).click();
  const add = button(page.getByRole("dialog"), local("Adicionar câmera", "Add camera"));
  await expect(add).toBeVisible();
  await capture("C01", local("Ainda não há câmeras disponíveis", "No cameras available yet"));
  await add.click();
  await expect(page.getByTestId("camera-manual")).toBeEnabled();
  await capture("C02", local("Busca e cadastro manual", "Discovery and manual setup"));
}

async function addCamera(page, evidence, camera, searches) {
  const { capture, state } = evidence;
  const discover = discoveryMode !== "manual" && (camera.onvif || discoveryMode === "empty");
  if (discover) await findCamera(page, camera, evidence, searches);
  else await page.getByTestId("camera-manual").click();
  state.stage = local("Conectar a câmera", "Connect the camera");
  const device = page.getByTestId("camera-device-settings");
  const save = page.getByTestId("camera-save-test");
  await device.locator("#camera-name").fill(camera.name);
  if (camera.onvif) {
    if (!discover) await device.getByLabel(local(/Endereço/, /address/i)).first().fill(camera.onvif.xaddr);
    await device.getByLabel(local(/Usuário/, /user/i)).first().fill(camera.onvif.username || "");
    await device.getByLabel(local(/Senha/, /password/i)).first().fill(camera.onvif.password || "");
    await capture("C06", local("Apelido e acesso à câmera", "Nickname and camera access"));
    const inspection = page.waitForResponse(response => response.url().endsWith("/api/cameras/onvif/inspect"));
    await button(device, local("Buscar vídeos da câmera", "Find camera videos")).click();
    const inspected = await inspection;
    expect(inspected.ok()).toBe(true);
    const sources = (await inspected.json()).profiles;
    expect(sources.length).toBeGreaterThan(0);
    if (state.discovery) state.discovery.profiles = sources.length;
    await expect(save).toBeEnabled();
    await capture("C07", local("Perfis de vídeo identificados", "Video profiles identified"));
  } else {
    await capture("C11", local("Cadastro manual da câmera", "Manual camera setup"));
    await device.getByLabel(local(/Endereço/, /address/i)).first().fill(camera.rtsp);
    await expect(save).toBeEnabled();
    await capture("C14", local("Endereço de vídeo reconhecido", "Video address recognized"));
  }
  await save.scrollIntoViewIfNeeded();
  if (process.env.TOPOSYNC_ONBOARDING_STREAMING !== "disabled") {
    await expect(device.getByRole("checkbox", { name: local(/Transmitir esta fonte/, /Stream this source/) }).first()).toBeChecked();
  }
  await capture("C08", local("Preferência de transmissão antes de salvar", "Streaming preference before saving"));
  await save.click();
  state.stage = local("Testar o vídeo", "Test the video");
  const check = page.getByTestId("camera-video-check");
  await expect(check).toBeVisible({timeout: 35_000});
  await check.scrollIntoViewIfNeeded();
  await capture("C09", local("Conferência da fonte selecionada", "Checking the selected source"));
  expect(searches).toEqual(discover ? ["POST"] : []);
  const direct = process.env.TOPOSYNC_ONBOARDING_STREAMING === "disabled";
  if (direct) {
    await expect(check.locator("video")).toHaveCount(0);
    await check.locator("img").evaluate(image => image.decode());
    await expect(check.getByRole("status")).toContainText(local(/foto/i, /snapshot|photo/i));
  } else {
    const video = check.locator("video").first();
    await expect.poll(async () => video.evaluateAll(nodes => {
      const element = nodes[0];
      return element?.readyState >= 2 && element.videoWidth > 0 && element.currentTime > 0;
    }), {timeout: 80_000}).toBe(true);
    const first = await video.evaluate(element => element.currentTime);
    await expect.poll(() => video.evaluate(element => element.currentTime)).toBeGreaterThan(first);
    state.video = await video.evaluate(element => ({
      width: element.videoWidth, height: element.videoHeight, time: element.currentTime,
      decodedFrames: element.getVideoPlaybackQuality().totalVideoFrames
    }));
    expect(state.video.decodedFrames).toBeGreaterThan(1);
  }
  await capture(direct ? "C15" : "C10", direct ? local("Foto direta da câmera", "Direct camera snapshot") : local("Vídeo confirmado por quadros decodificados", "Video verified using decoded frames"));
}

async function reviewCamera(page, evidence, camera) {
  const { capture, state } = evidence;
  const video = page.getByTestId("camera-video-check");
  const confirm = button(video, local("Esta é a câmera certa", "This is the right camera"));
  await expect(confirm).toBeEnabled();
  await confirm.click();
  state.stage = local("Conferir a câmera salva", "Review the saved camera");
  const overview = page.getByTestId("camera-back");
  const general = page.getByTestId("camera-section-general");
  await expect(page.locator(".cameraMenuItem")).toHaveCount(5);
  await expect(general).toHaveAttribute("data-tone", "ok");
  await expect(page.getByTestId("camera-section-panorama")).toHaveAttribute("data-tone", "next");
  await capture("C16", local("Resumo da câmera com cinco itens", "Camera summary with five sections"));
  const { cameras } = await (await page.request.get("/api/cameras/index")).json();
  expect(cameras).toHaveLength(1);
  const [saved] = cameras;
  expect(saved.name).toBe(camera.name);
  state.cameraId = saved.id;
  const main = saved.sources.filter(source => source.is_default && source.enabled);
  expect(main).toHaveLength(1);
  state.sourceId = main[0].id;
  if (multiple) {
    expect(saved.sources).toHaveLength(2);
    state.otherSourceId = saved.sources.find(source => source.id !== state.sourceId && source.enabled)?.id;
    expect(state.otherSourceId).toBeTruthy();
  }
  await general.click();
  await expect(page.locator("#camera-name")).toHaveValue(camera.name);
  await capture("C17", local("Configurações principais salvas", "Saved main settings"));
  if (camera.onvif) {
    const details = page.locator(".cameraSettingsPanel details").filter({ hasText: "ONVIF" }).first();
    if (await details.isVisible()) {
      if (!await details.evaluate(item => item.open)) await details.locator("summary").first().click();
      await details.scrollIntoViewIfNeeded();
      await capture("C18", local("Detalhes de controle ONVIF", "ONVIF control details"));
    }
  }
  await overview.click();
  await page.getByTestId("camera-section-sources").click();
  await expect(page.locator("#camera-source-name")).toBeVisible();
  await capture("C19", local("Fontes da câmera e principal", "Camera sources and main source"));
  const diagnostic = page.locator("#camera-source-input");
  if (await diagnostic.isVisible()) {
    await diagnostic.scrollIntoViewIfNeeded();
    await capture("C20", local("Entrada e diagnóstico da fonte", "Source input and diagnostics"));
  }
  await overview.click();
  await expect(general).toBeVisible();
  await capture("P02", local("Panorâmica em destaque", "Panorama highlighted"));
}

async function positionCamera(page, evidence) {
  const { capture, state } = evidence;
  state.stage = local("Posicionar a câmera", "Place the camera");
  await page.getByTestId("camera-section-mapping").click();
  const position = page.getByTestId("camera-position");
  await expect(position).toBeEnabled();
  await capture("M01", local("Câmera ainda sem posição", "Camera not placed yet"));
  if (multiple) {
    const selector = page.locator(".cameraAligned select");
    await expect(selector.locator("option")).toHaveCount(2);
    await expect(selector).toHaveValue(state.compositionId);
    await selector.focus();
    await capture("M02", local("Espaço de origem selecionado entre dois", "Original space selected from two options"));
  }
  await position.click();
  await expect(editor(page).locator(".editorPlacementHint")).toBeVisible();
  await editorControls(page, false);
  await capture("C25", local("Retorno ao editor para posicionar a câmera", "Back to the editor to place the camera"));
  const placed = page.waitForResponse(response => response.url().endsWith("/api/composition")
    && response.request().method() === "PUT");
  await clickRelative(drawing(page), [0.37, 0.43]);
  const dialog = page.getByRole("dialog");
  const calibrate = button(dialog, local("Calibrar câmera", "Calibrate camera"));
  await expect(calibrate).toBeEnabled();
  await capture("P01", local("Câmera posicionada no espaço", "Camera placed in the space"));
  await expect(button(dialog, local(/Calibrar chão|Observar pose/, /Calibrate floor|Observe pose/))).toHaveCount(0);
  await calibrate.scrollIntoViewIfNeeded();
  await capture("M04", local("Propriedades da câmera", "Camera properties"));
  await calibrate.click();
  const placement = await placed;
  expect(placement.ok()).toBe(true);
  const space = await placement.json();
  expect(space.id).toBe(state.compositionId);
  expect(space.elements.filter(element => element.props?.camera_id === state.cameraId)).toHaveLength(1);
  const wizard = page.getByTestId("camera-panorama-mapping");
  const prepare = button(wizard, local("Preparar panorâmica na câmera", "Prepare panorama in camera settings"));
  await expect(prepare).toBeEnabled();
  await capture("M03", local("Instância sem imagem de referência", "Camera instance without reference image"));
  return prepare;
}

async function checkDetector(page, evidence, create) {
  const { capture, state } = evidence;
  const model = page.locator('select[id$="-model-label"]');
  if (state.detectorSource === "missing") {
    await expect(page.getByText(local("Modelo de detecção necessário", "Detection model required"), {exact: true})).toBeVisible();
    await expect(create).toBeDisabled();
    await model.scrollIntoViewIfNeeded();
    await capture("F05", local("Modelo de detecção necessário", "Detection model required"));
    const install = button(page, local("Baixar e preparar", "Download and prepare"));
    if (await install.isVisible()) {
      await install.click();
      const accept = button(page, local("Baixar e preparar automaticamente", "Download and prepare automatically"));
      await expect(accept).toBeDisabled();
      await capture("F05-consent", local("Autorização antes de baixar", "Consent before downloading"));
      if (process.env.TOPOSYNC_ONBOARDING_INSTALL_MODEL === "1") {
        await page.getByRole("checkbox", {name: local(/Autorizo o Toposync a baixar/, /I authorize Toposync to download/)}).check();
        await accept.click();
        await expect(create).toBeEnabled({timeout: 40 * 60_000});
        return;
      }
      await button(page, local("Cancelar", "Cancel")).last().click();
    }
    await expect(create).toBeDisabled();
    state.status = "bloqueado";
    state.reason = local("Falta preparar o detector para criar o fluxo.", "The detector must be prepared before creating the flow.");
    if (process.env.TOPOSYNC_ONBOARDING_MODEL !== "clean" || process.env.TOPOSYNC_ONBOARDING_INSTALL_MODEL === "1")
      throw new Error(state.reason);
    return;
  }
  await expect(create).toBeEnabled();
  const processing = page.locator("details").filter({has: model});
  if (!await model.isVisible()) await processing.locator("summary").first().click();
  await model.scrollIntoViewIfNeeded();
  await capture("F05", local("Detector disponível no servidor", "Detector available on the server"));
  await processing.locator("summary").first().click();
}

async function reviewFlow(page, evidence, password) {
  const { capture, state } = evidence;
  state.stage = local("Escolher uma receita", "Choose a recipe");
  const flows = page.getByTestId("camera-section-pipelines");
  await expect(flows).toContainText(local("Criar primeiro fluxo", "Create first flow"));
  await capture("F01", local("Primeiro fluxo pendente", "First flow pending"));
  await flows.click();
  const recipes = page.locator(".cameraPipelinePresetGrid button");
  await expect(recipes).toHaveCount(12);
  await expect(recipes.first()).toHaveAttribute("data-testid", "camera-recipe-presence_area");
  await expect(recipes.first()).toContainText(local("Recomendado", "Recommended"));
  await expect(recipes.last()).toHaveAttribute("data-testid", "camera-recipe-area_group_entry");
  await expect(page.getByTestId(/^camera-recipe-cat_/)).toHaveCount(0);
  await expect(button(page, local("Criar com assistente", "Create with assistant"))).toHaveCount(0);
  await capture("F02", local("Receita recomendada e teste simples", "Recommended recipe and simple test"));
  await recipes.last().scrollIntoViewIfNeeded();
  await capture("F03", local("Receitas especializadas", "Specialized recipes"));
  const recipe = simple ? "people_simple" : "presence_area";
  state.recipe = recipe;
  await page.getByTestId("camera-recipe-" + recipe).click();
  const create = page.getByTestId("create-camera-flow");
  await expect(create).toBeVisible();
  await capture(simple ? "F13" : "F04", simple
    ? local("Detecção simples sem mapa", "Simple detection without mapping")
    : local("Configuração de pessoas e pets por proximidade", "People and pets by proximity settings"));
  state.stage = local("Conferir o detector", "Check the detector");
  await checkDetector(page, evidence, create);
  if (state.status === "bloqueado") return;
  if (multiple) {
    const source = page.getByRole("dialog").locator('select[id$="-source"]');
    await expect(source).toHaveValue(state.sourceId);
    await source.selectOption(state.otherSourceId);
    await expect(create).toBeDisabled();
    await expect(button(page.getByRole("dialog"), local("Abrir mapeamento", "Open mapping"))).toBeVisible();
    await capture("M11", local("Outra fonte sem mapeamento compatível", "Other source lacks compatible mapping"));
    await source.selectOption(state.sourceId);
    await expect(create).toBeEnabled();
  }
  state.stage = local("Criar e revisar o fluxo", "Create and review the flow");
  await expect(create).toBeEnabled();
  const created = page.waitForResponse(response => response.url().endsWith("/pipelines/presets") && response.request().method() === "POST");
  await create.click();
  const response = await created;
  expect(response.ok()).toBe(true);
  const { pipeline_name } = await response.json();
  expect(pipeline_name).toBeTruthy();
  state.pipeline = pipeline_name;
  const status = async () => {
    const response = await page.request.get("/api/cameras/cameras/" + encodeURIComponent(state.cameraId) + "/pipelines");
    expect(response.ok()).toBe(true);
    const { camera_id, pipelines: all } = await response.json();
    // Live video has a separate, implicit publication which is never a user flow.
    const pipelines = all.filter(pipeline => !pipeline.implicit);
    expect(camera_id).toBe(state.cameraId);
    expect(pipelines).toHaveLength(1);
    expect(pipelines[0].name).toBe(pipeline_name);
    expect(pipelines[0].source_ids).toContain(state.sourceId);
    return pipelines[0];
  };
  const activate = page.getByTestId("activate-reviewed-flow");
  const pause = page.getByTestId("pause-reviewed-flow");
  await expect(activate).toBeEnabled();
  await capture("F06", local("Revisão no editor de fluxos", "Review in the flow editor"));
  expect((await status()).enabled).toBe(false);
  await activate.scrollIntoViewIfNeeded();
  await capture("F07", local("Fluxo salvo e desativado", "Flow saved and disabled"));
  state.stage = local("Ativar e conferir a execução", "Enable and verify execution");
  await activate.click();
  await expect(pause).toBeEnabled();
  await capture("F08", local("Ativação confirmada", "Activation confirmed"));
  const execution = page.getByTestId("reviewed-flow-execution");
  await expect(execution).toHaveAttribute("data-state", "observed", {timeout: 90_000});
  const active = await status();
  expect(active.enabled).toBe(true);
  expect(active.execution.state).toBe("observed");
  expect(active.execution.last_completed_at).toBeGreaterThan(0);
  state.execution = active.execution;
  await capture("F09", local("Execução confirmada pelo servidor", "Execution confirmed by the server"));
  if (profile === "virtual" && !process.env.TOPOSYNC_ONBOARDING_VIDEO && !process.env.TOPOSYNC_ONBOARDING_DESKTOP_PYTHON) {
    await fs.writeFile(path.join(directory, "passage"), "", { flag: "wx" });
    state.virtualPassage = true;
  }
  state.stage = local("Conferir o aviso com imagem", "Verify the notification with its image");
  let notice;
  await expect.poll(async () => {
    const response = await page.request.get("/api/notifications?limit=40");
    expect(response.ok()).toBe(true);
    const { notifications } = await response.json();
    notice = notifications.find(item => item.payload?.pipeline_name === pipeline_name && item.payload?.stored_images);
    return Boolean(notice);
  }, {timeout: profile === "virtual" ? 90_000 : 600_000, intervals: [1000]}).toBe(true);
  state.notificationId = notice.id;
  const files = Object.values(notice.payload.stored_images).flat().map(image => image.rel_path).filter(Boolean);
  expect(files.length).toBeGreaterThan(0);
  const openPhoto = async () => {
    const picture = page.locator(".notificationGalleryImage");
    await expect(picture).toBeVisible();
    await expect(page.locator("html")).toHaveAttribute("lang", locale);
    await picture.evaluate(image => image.decode());
    await picture.scrollIntoViewIfNeeded();
    const url = await picture.evaluate(image => image.currentSrc);
    expect(files.some(path => decodeURIComponent(url).includes(path))).toBe(true);
    const response = await page.request.get(url);
    expect(response.ok()).toBe(true);
    expect(response.headers()["content-type"]).toMatch(/^image\//);
    return createHash("sha256").update(await response.body()).digest("hex");
  };
  await page.getByTestId("view-flow-detections").click();
  state.photoHash = await openPhoto();
  const noticeUrl = page.url();
  await capture("F10", local("Aviso interno com imagem", "In-app notification with its image"));
  await page.reload();
  expect(await openPhoto()).toBe(state.photoHash);
  await capture("F11", local("Mesma imagem após reabrir", "Same image after reopening"));
  await button(page, local("Voltar ao fluxo", "Back to flow")).last().click();
  state.stage = local("Pausar o fluxo", "Pause the flow");
  await pause.click();
  await expect(activate).toBeEnabled();
  expect((await status()).enabled).toBe(false);
  await capture("F12", local("Fluxo pausado", "Flow paused"));
  if (process.env.TOPOSYNC_ONBOARDING_RESTART === "1") {
    state.stage = local("Conferir a foto após reiniciar", "Verify the photo after restart");
    await page.goto("about:blank");
    await page.context().clearCookies();
    await fs.writeFile(path.join(directory, "restart"), "", {flag: "wx"});
    await expect.poll(() => fs.access(path.join(directory, "restarted")).then(() => true, () => false),
      {timeout: 90_000}).toBe(true);
    await page.goto(noticeUrl);
    await page.locator("#loginUsername").fill("onboarding");
    await page.locator("#loginPassword").fill(password);
    await button(page, local("Entrar", "Sign in")).click();
    expect(await openPhoto()).toBe(state.photoHash);
    expect((await status()).enabled).toBe(false);
    await capture("24-foto-reaberta", local("Mesma imagem após reiniciar", "Same photo after restart"));
  }
  state.status = "concluído";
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
    journey: legacy ? "legacy" : "spaces", profile, locale, revision, viewport: page.viewportSize(), startedAt: new Date(started).toISOString(),
    milestonesMs: {}, interactions: {actions: 0, back: 0, help: 0, pageErrors: 0},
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
${frames.map(frame => `<figure id="${frame.id}"><figcaption><a href="#${frame.id}">${escape(frame.title)}</a><span class="label">${number.format(frame.seconds)} s</span></figcaption><small>${escape(frame.action)} · ${frame.actions} ${local("ações", "actions")}</small><a href="${frame.file}"><img src="${frame.file}" width="${width}" height="${state.viewport.height}" alt="${escape(frame.title)}" loading="lazy"></a></figure>`).join("\n")}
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
      if (!legacy && equivalent[identifier]) {
        const code = equivalent[identifier];
        identifier = code;
        title = code + " · " + title.replace(/^[\da-z]+ · /, "");
      }
      if (!legacy && !title.startsWith(identifier) && /^[ECMPRF]\d{2}$/.test(identifier)) title = identifier + " · " + title;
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
      const milestone = {
        E05: "editor", C10: "video", C15: "snapshot", M09: "mapping", F09: "execution", F10: "notification", F11: "reopened",
      }[identifier];
      if (milestone) state.milestonesMs[milestone] = elapsedMs;
      frames.push({
        id: identifier, stage: state.stage, file, title, action: state.stage, actions: state.interactions.actions,
        result: title.replace(/^\w+ · /, ""), elapsedMs, seconds: Math.round(elapsedMs / 100) / 10,
      });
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
  // Count real button activations and pointer presses, without collecting input values or keystrokes.
  await page.exposeFunction("countOnboardingAction", (back, help) => {
    ++state.interactions.actions;
    if (back) ++state.interactions.back;
    if (help) ++state.interactions.help;
  });
  await page.addInitScript(() => {
    const record = event => {
      if (!event.isTrusted || window !== window.top) return;
      const control = event.target.closest?.("button,a,[role=button]");
      const label = control?.getAttribute("aria-label") || control?.textContent?.trim() || "";
      const back = /^(Voltar|Back)( |$)/.test(label) || control?.dataset?.testid === "camera-back";
      void window.countOnboardingAction(back, control?.tagName === "A");
    };
    window.addEventListener("pointerdown", record, true);
    window.addEventListener("keydown", event => { if (event.key === "Enter") record(event); }, true);
  });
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
    const camera = await cameraSettings();
    const areaName = camera.areaName || local("Garagem", "Garage");
    const activityName = local("Presença · ", "Presence · ") + areaName;
    let prepare;
    if (!legacy) {
      await createFirstSpace(page, evidence, areaName);
      await addCamera(page, evidence, camera, searches);
      await reviewCamera(page, evidence, camera);
      if (simple) {
        await reviewFlow(page, evidence, password);
        expect(pageErrors).toBe(0);
        return;
      }
      prepare = await positionCamera(page, evidence);
    } else {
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
      prepare = button(page, local("Preparar imagem da câmera", "Prepare camera image"));
      await expect(prepare).toBeVisible();
      await capture("08-camera-posicionada", local("08 · Câmera e área na mesma planta", "08 · Camera and area on the same floor plan"));
    }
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
    if (!legacy) {
      expect(reference.get("camera_id")).toBe(state.cameraId);
      expect(reference.get("source_id")).toBe(state.sourceId);
      expect(reference.get("return_composition_id")).toBe(state.compositionId);
      await expect(page.getByTestId("camera-panorama-source")).toHaveValue(state.sourceId);
    }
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

    state.stage = local("Mapear no espaço", "Map the camera to the floor plan");
    await button(page, local("Continuar mapeamento", "Continue mapping")).scrollIntoViewIfNeeded();
    await capture("10b-continuar", local("10b · Ir da referência ao mapeamento", "10b · Continue from reference to mapping"));
    await button(page, local("Continuar mapeamento", "Continue mapping")).click();
    const wizard = page.getByTestId("camera-panorama-mapping");
    const useSaved = button(wizard, local(/^(Usar panorâmica salva|Continuar mapeamento)$/, /^(Use saved panorama|Continue mapping)$/));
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
      if (narrow) await button(wizard, legacy ? local("Imagem da câmera", "Camera image") : local("Panorâmica", "Panorama")).click();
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
    if (!legacy) {
      await button(wizard, local("Voltar às opções da câmera", "Back to camera options")).click();
      await button(page.getByRole("dialog"), local("Fechar", "Close")).first().click();
      await button(editor(page), local("Voltar", "Back")).click();
      await page.getByTestId("camera-back").click();
      await capture("P10", local("De volta à ficha da câmera", "Back to the camera summary"));
      await expect(page.getByTestId("camera-section-mapping")).toHaveAttribute("data-tone", "ok");
      await capture("M10", local("Mapeamento confirmado na ficha", "Mapping confirmed on the camera"));
      await reviewFlow(page, evidence, password);
      expect(pageErrors).toBe(0);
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
    state.interactions.pageErrors = pageErrors;
    await evidence.update();
    console.log(local("Galeria: ", "Gallery: ") + path.join(directory, "index.html"));
  }
});
