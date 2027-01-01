const { test: base, expect } = require("@playwright/test");
const { spawn } = require("node:child_process");
const { randomUUID } = require("node:crypto");
const fs = require("node:fs/promises");
const os = require("node:os");
const path = require("node:path");

const agents = "/api/access/agents";
const agentTab = page => page.getByRole("button", { name: /^(Agentes e API|Agents and API)$/ });
const submit = page => page.locator('.agentLayout button[type="submit"]');
const rows = page => page.locator(".agentRow");
const dialog = page => page.getByRole("dialog");
const artifacts = process.env.TOPOSYNC_AGENT_SCREENSHOTS;

async function capture(page, name) {
  if (artifacts) await page.screenshot({ path: path.join(artifacts, name + ".png") });
}

const test = base.extend({
  server: async ({}, use) => {
    const data = await fs.mkdtemp(path.join(os.tmpdir(), "toposync-agents-"));
    const installed = process.env.TOPOSYNC_AGENT_TEST_PYTHON;
    const python = installed || path.resolve(".venv", process.platform === "win32" ? "Scripts/python.exe" : "bin/python");
    const env = {
      HOME: data, USERPROFILE: data, TOPOSYNC_AUTH_MODE: "enforced",
      TOPOSYNC_EXTENSION_AUTO_INSTALL_ON_STARTUP: "0", PYTHONUNBUFFERED: "1",
    };
    for (const key of ["PATH", "SYSTEMROOT", "TEMP", "TMP", "TMPDIR"]) {
      if (process.env[key]) env[key] = process.env[key];
    }
    const child = spawn(python, [
      ...(installed ? ["-I"] : []),
      "-m", "toposync", "serve", "--host", "127.0.0.1", "--port", "0",
      ...(installed ? [] : ["--frontend-dir", path.resolve("frontend/dist")]),
      "--data-dir", data, "--log-level", "info",
    ], { cwd: data, env, stdio: ["ignore", "ignore", "pipe"] });
    const closed = new Promise(resolve => child.once("close", resolve));
    try {
      const address = await new Promise((resolve, reject) => {
        const timer = setTimeout(() => reject(new Error("Server startup timed out")), 30000);
        child.once("error", reject);
        child.once("close", () => {
          clearTimeout(timer);
          reject(new Error("The disposable server stopped before startup"));
        });
        child.stderr.on("data", chunk => {
          const match = chunk.toString().match(/running on (http:\/\/127\.0\.0\.1:\d+)/i);
          if (match) {
            clearTimeout(timer);
            resolve(match[1]);
          }
        });
      });
      await use(address);
    } finally {
      child.kill("SIGTERM");
      const timeout = setTimeout(() => child.kill("SIGKILL"), 5000);
      await closed;
      clearTimeout(timeout);
      await fs.rm(data, { recursive: true, force: true });
    }
  },
});

async function openPanel(page, server, locale = "pt-BR", theme = "topo-night") {
  const setup = await page.request.post(server + "/api/auth/setup", {
    data: { username: "owner", display_name: "Owner", password: randomUUID(), device_label: "Browser" },
  });
  expect(setup.status()).toBe(200);
  const space = await page.request.post(server + "/api/compositions", { data: { name: "Laboratory" } });
  expect(space.status()).toBe(200);
  await page.addInitScript(({ locale, theme }) => {
    localStorage.setItem("toposync.locale", locale);
    localStorage.setItem("toposync.theme", theme);
  }, { locale, theme });
  await page.goto(server + "/settings/access");
  await agentTab(page).click();
  await expect(page.locator("#agent-label")).toBeEditable();
}

async function issue(page, label) {
  await page.locator("#agent-label").fill(label);
  const download = page.waitForEvent("download", { timeout: 8000 });
  await submit(page).click();
  const file = await download;
  try {
    const kit = JSON.parse(await fs.readFile(await file.path(), "utf8"));
    expect(file.suggestedFilename()).toBe("toposync-agent-" + kit.id + ".json");
    await expect(page.locator("#agentReceipt")).toContainText(kit.id.slice(0, 8));
    return kit;
  } finally {
    await file.delete();
  }
}

async function confirmRemoval(page, button) {
  await button.click();
  const cancel = dialog(page).getByRole("button", { name: /^(Cancel|Cancelar)$/ });
  await expect(cancel).toBeFocused();
  await page.keyboard.press("Tab");
  await expect(dialog(page).getByRole("button", { name: /^(Revogar|Revoke)/ })).toBeFocused();
  await page.keyboard.press("Enter");
  await expect(dialog(page)).toHaveCount(0);
}

test("download, discovery, least privilege and independent revocation for duplicate names", async ({ page, server }) => {
  await openPanel(page, server);
  const checkboxes = page.locator(".agentLayout").getByRole("checkbox");
  await expect(checkboxes).toHaveCount(2);
  await expect(checkboxes.first()).not.toBeChecked();
  await expect(checkboxes.last()).not.toBeChecked();
  await page.locator("#agent-label").fill("Codex");
  await page.getByRole("button", { name: "Usuários", exact: true }).click();
  await agentTab(page).click();
  await expect(page.locator("#agent-label")).toHaveValue("Codex");
  const mode = page.locator("#agent-mode");
  await expect(mode).toHaveValue("operate");
  await mode.selectOption("read");
  const basic = await issue(page, "Codex");
  await checkboxes.first().check();
  const photos = await issue(page, "Codex");
  await expect(rows(page)).toHaveCount(2);
  expect(photos.scopes).toEqual(["read", "operate", "images"]);
  expect(basic.scopes).toEqual(["read"]);
  expect(basic.base_url).toBe(server);
  expect(basic.catalog_url).toBe(server + "/api/catalog");
  const read = (kit, url) => fetch(url, { redirect: "error", headers: { Authorization: "Bearer " + kit.token } });
  expect((await fetch(basic.catalog_url)).status).toBe(401);
  const catalog = await (await read(basic, basic.catalog_url + "?q=compositions")).json();
  expect(catalog.items.every(item => item.access === "read")).toBe(true);
  const operation = catalog.items.find(item => item.path === "/api/compositions");
  const detail = await (await read(basic, server + operation.detail_path)).json();
  expect(detail.schema.paths[operation.path].get).toBeDefined();
  expect((await read(basic, server + operation.path)).status).toBe(200);
  expect((await read(basic, server + "/api/settings")).status).toBe(403);
  const stored = await page.evaluate(() => JSON.stringify([localStorage, sessionStorage, document.body.innerText]));
  expect([basic, photos].some(kit => stored.includes(kit.token))).toBe(false);

  const target = rows(page).filter({ hasText: basic.id.slice(0, 8) }).getByRole("button");
  await expect(target).toHaveAccessibleName(new RegExp(basic.id.slice(0, 8)));
  await target.click();
  await expect(dialog(page)).toContainText(basic.id);
  await page.keyboard.press("Escape");
  await expect(target).toBeFocused();
  await confirmRemoval(page, target);
  await expect(rows(page)).toHaveCount(1);
  expect((await read(basic, basic.catalog_url)).status).toBe(401);
  expect((await read(photos, photos.catalog_url)).status).toBe(200);
  await confirmRemoval(page, rows(page).getByRole("button"));
  await expect(rows(page)).toHaveCount(0);
});

test("lost creation response is reconciled on reload, including a failed list read", async ({ page, server }) => {
  await page.setViewportSize({ width: 390, height: 844 });
  await openPanel(page, server);
  await expect(page.locator(".agentEmpty")).toBeVisible();
  const requests = [];
  let offline = false;
  await page.route("**" + agents, async route => {
    if (route.request().method() !== "POST") {
      return offline ? route.abort("internetdisconnected") : route.continue();
    }
    requests.push(route.request().postDataJSON().request_id);
    const result = await route.fetch();
    expect(result.status()).toBe(200);
    await result.dispose();
    offline = true;
    await route.abort("connectionreset");
  });
  await page.locator("#agent-label").fill("Emissão interrompida");
  await submit(page).click();
  await expect(page.locator("#agentListError")).toBeVisible();
  await expect(submit(page)).toBeDisabled();
  const id = requests[0].replaceAll("-", "");
  const pending = await page.evaluate(() => Object.entries(sessionStorage)
    .filter(([key]) => key.startsWith("toposync.agent.")).map(([, value]) => value));
  expect(pending).toEqual([id]);
  offline = false;
  await page.reload();
  await expect(page.locator("#agentReceipt")).toBeFocused();
  await expect(rows(page)).toHaveCount(1);
  await expect(rows(page)).toContainText(id.slice(0, 8));
  await expect(submit(page)).toBeDisabled();
  const recover = page.locator(".agentOutcome .agentRevoke");
  await expect(recover).toBeInViewport();
  await capture(page, "recuperacao-celular");
  await confirmRemoval(page, recover);
  await expect(page.locator("#agentNotice")).toBeFocused();
  await expect(rows(page)).toHaveCount(0);
  await expect(submit(page)).toBeEnabled();
  expect(requests).toHaveLength(1);
});

test("a conflict after another tab revoked the kit never returns a second download", async ({ page, server }) => {
  await openPanel(page, server, "en");
  const references = [];
  let downloads = 0;
  page.on("download", () => { downloads++; });
  await page.route("**" + agents, async route => {
    if (route.request().method() !== "POST") return route.continue();
    const id = route.request().postDataJSON().request_id.replaceAll("-", "");
    references.push(id);
    if (references.length > 1) return route.continue();
    const result = await route.fetch();
    expect(result.status()).toBe(200);
    await result.dispose();
    expect((await page.request.delete(server + agents + "/" + id)).status()).toBe(200);
    return route.abort("connectionreset");
  });
  await page.locator("#agent-label").fill("In progress");
  await submit(page).click();
  await page.getByRole("button", { name: "Retry the same request" }).click();
  await expect(page.locator("#agentReceipt")).toContainText("already been used");
  await expect(submit(page)).toBeEnabled();
  await expect(page.locator("#agent-label")).toHaveValue("In progress");
  await expect(rows(page)).toHaveCount(0);
  expect(references).toEqual([references[0], references[0]]);
  expect(downloads).toBe(0);
});

test("a rejected field stays editable and an expired session stops management", async ({ page, server }) => {
  await openPanel(page, server, "en");
  let rejected = false;
  await page.route("**" + agents, async route => {
    if (route.request().method() !== "POST") return route.continue();
    if (rejected) return route.fulfill({ status: 401, json: { detail: "Unauthorized" } });
    rejected = true;
    return route.fulfill({
      status: 422, json: { detail: [{ loc: ["body", "base_url"], input: "private-value-for-test" }] },
    });
  });
  await page.locator("#agent-label").fill("Claude");
  await submit(page).click();
  await expect(page.locator("#agent-base_url")).toBeFocused();
  await expect(page.locator("#agentFormError")).toBeVisible();
  await expect(page.locator("body")).not.toContainText("private-value-for-test");
  await expect(page.locator("#agent-label")).toHaveValue("Claude");
  await submit(page).click();
  await expect(page.locator("#agentBlocked")).toBeFocused();
  await expect(submit(page)).toHaveCount(0);
});

test("retry before issuance reuses the reference and revocation handles both failure boundaries", async ({ page, server }) => {
  await page.setViewportSize({ width: 390, height: 844 });
  await openPanel(page, server, "en", "topo-day");
  const requests = [];
  await page.route("**" + agents, async route => {
    if (route.request().method() !== "POST") return route.continue();
    requests.push(route.request().postDataJSON().request_id);
    return requests.length === 1 ? route.abort("internetdisconnected") : route.continue();
  });
  await page.locator("#agent-label").fill("Claude");
  await submit(page).click();
  await expect(page.locator("#agentReceipt")).toBeFocused();
  await expect(submit(page)).toBeDisabled();
  const download = page.waitForEvent("download", { timeout: 8000 });
  await page.locator(".agentOutcome button").click();
  await (await download).delete();
  await expect(rows(page)).toHaveCount(1);
  expect(requests).toEqual([requests[0], requests[0]]);
  for (let i = 0; i < 5; i++) {
    const created = await page.request.post(server + agents, { data: { label: "Reader " + i, base_url: server } });
    expect(created.status()).toBe(200);
    await created.dispose();
  }
  await page.locator(".agentList header button").click();
  await expect(rows(page)).toHaveCount(6);
  let deletes = 0;
  const target = rows(page).last().locator("button.agentRevoke");
  await page.route("**" + agents + "/*", async route => {
    if (++deletes === 1) return route.fulfill({ status: 503, json: { detail: "Unavailable" } });
    const result = await route.fetch();
    expect(result.status()).toBe(200);
    await result.dispose();
    return route.abort("connectionreset");
  });
  await confirmRemoval(page, target);
  await expect(page.locator("#agentRowError")).toBeFocused();
  await expect(page.locator("#agentRowError")).toBeInViewport();
  await expect(rows(page)).toHaveCount(6);
  await capture(page, "revogacao-erro");
  await confirmRemoval(page, target);
  await expect(page.locator("#agentNotice")).toBeFocused();
  await expect(rows(page)).toHaveCount(5);
  expect(deletes).toBe(2);
});

test("form validation, extended access, localization and responsive list", async ({ page, server }) => {
  await openPanel(page, server);
  const nameError = page.locator("#agentNameHint");
  const daysError = page.locator("#agentDaysHint");
  await expect(nameError).toBeHidden();
  await expect(daysError).toBeHidden();
  await submit(page).click();
  await expect(page.locator("#agent-label")).toBeFocused();
  await expect(nameError).toBeVisible();
  await page.locator("#agent-label").fill("Codex");
  await expect(nameError).toBeHidden();
  await page.locator("#agent-ttl_days").fill("366");
  await submit(page).click();
  await expect(page.locator("#agent-ttl_days")).toBeFocused();
  await expect(daysError).toBeVisible();
  await page.locator("#agent-ttl_days").fill("30");
  await expect(daysError).toBeHidden();
  const address = page.locator("#agent-base_url");
  await address.fill("https://example.test/ingress/temporary");
  await submit(page).click();
  await expect(address).toBeFocused();
  await address.fill(server);
  await expect(page.locator(".agentEmpty")).toBeVisible();
  const names = ["Diagnóstico da rede", "Relatório diário", "Claude · Revisão da instalação", "Codex", "Codex"];
  for (const [index, label] of names.entries()) {
    const created = await page.request.post(server + agents, {
      data: { label, base_url: server, images: index >= 3, sensitive: index === 2, ttl_days: index === 2 ? 7 : 30 },
    });
    expect(created.status()).toBe(200);
    await created.dispose();
  }
  await page.getByRole("button", { name: "Usuários", exact: true }).click();
  await agentTab(page).click();
  await expect(rows(page)).toHaveCount(5);
  await address.fill("https://casa.example/toposync");
  await page.locator("#agent-label").fill("Codex · Garagem");
  const options = page.locator(".agentLayout").getByRole("checkbox");
  await options.first().check();
  await capture(page, "desktop");
  for (const width of [861, 768, 390, 320]) {
    await page.setViewportSize({ width, height: 844 });
    await expect(page.locator(".agentLayout")).toBeVisible();
    expect(await page.evaluate(() => Array.from(document.querySelectorAll(".accessRoot,.agentLayout,.agentForm,.agentList,.agentRow"))
      .every(el => el.scrollWidth <= el.clientWidth + 1))).toBe(true);
    if (width === 390) await capture(page, "celular");
  }
  await options.last().check();
  await expect(page.locator(".agentPermissions [role=alert]")).toBeVisible();
  await address.fill(server);
  const elevated = await issue(page, "A".repeat(80));
  expect(elevated.scopes).toEqual(["read", "operate", "images", "sensitive"]);
  await expect(options.first()).not.toBeChecked();
  await expect(options.last()).not.toBeChecked();
  await rows(page).first().locator(".agentRevoke").click();
  await expect(dialog(page)).toContainText(elevated.id);
  expect(await dialog(page).evaluate(el => el.scrollWidth <= el.clientWidth)).toBe(true);
  await capture(page, "confirmacao");
  await page.keyboard.press("Escape");
});

test("a downloaded kit previews both views without owner cookies and saves exactly once", async ({ page, server, browser }) => {
  await previewComposition(page, server, browser, false);
});

test("a media kit loads an imported image in both views before and after saving", async ({ page, server, browser }) => {
  await previewComposition(page, server, browser, true);
});

async function previewComposition(page, server, browser, withImage) {
  await openPanel(page, server);
  const mode = page.locator("#agent-mode");
  await mode.selectOption("full");
  await expect(page.locator(".agentLayout")).toContainText(/credenciais independentes|independent credentials/);
  const options = page.locator(".agentLayout").getByRole("checkbox");
  await expect(options.first()).toBeChecked();
  await expect(options.last()).toBeChecked();
  await options.last().uncheck();
  await expect(mode).toHaveValue("operate");
  if (!withImage) await options.first().uncheck();
  const kit = await issue(page, "Planta");
  expect(kit.scopes).toEqual(withImage ? ["read", "operate", "images"] : ["read", "operate"]);
  const headers = { Authorization: "Bearer " + kit.token };
  const get = path => fetch(kit.base_url + path, { headers, redirect: "error" });
  const catalog = await (await fetch(kit.catalog_url + "?q=planta", { headers, redirect: "error" })).json();
  const operation = (method, path) => catalog.items.find(item => item.method === method && item.path === path);
  const source = operation("GET", "/api/composition");
  const preview = operation("POST", "/api/compositions/preview");
  const save = operation("PUT", source.path);
  const read = await get(source.path);
  const revision = read.headers.get("etag");
  const candidate = await read.json();
  const detail = await (await get(preview.detail_path)).json();
  const png = Buffer.from("iVBORw0KGgoAAAANSUhEUgAAAAUAAAADCAIAAADUVFKvAAAAE0lEQVR4nGO8zBvDgASYkDlY+AA5/wFCDJOPaAAAAABJRU5ErkJggg==", "base64");
  let asset;
  if (withImage) {
    const image = detail.geometry.elements["com.toposync.images"][0];
    const form = new FormData();
    form.append("file", new Blob([png], { type: "image/png" }), "plan.png");
    const upload = await fetch(kit.base_url + "/api/files/upload", { method: "POST", headers, body: form, redirect: "error" });
    expect(upload.status).toBe(200);
    asset = await upload.json();
    candidate.elements.push({
      id: "plan", type: image.type, name: "Plan", position: { x: 2.5, y: 0, z: 1.5 },
      props: { ...image.props, dir: asset.dir, file: asset.filename },
    });
  }
  const wall = detail.geometry.elements["com.toposync.structural"].find(template => template.type.endsWith(".wall"));
  const corners = [{ x: 0, z: 0 }, { x: 5, z: 0 }, { x: 5, z: 3 }, { x: 0, z: 3 }];
  corners.forEach((a, index) => candidate.elements.push({
    id: "wall-" + index, type: wall.type, name: "Wall " + index,
    props: { ...wall.props, a, b: corners[(index + 1) % corners.length], openings: index ? [] : wall.props.openings },
  }));
  const send = (item, payload) => fetch(kit.base_url + item.path, {
    method: item.method, redirect: "error", body: JSON.stringify(payload),
    headers: { ...headers, "Content-Type": "application/json", "If-Match": revision },
  });
  async function renderView(view, composition, version, captureName) {
    const result = await send(preview, { revision: version, composition, view });
    expect(result.status).toBe(200);
    const { measurements, render } = await result.json();
    expect(measurements["wall-0"].length_m).toBe(5);
    expect(measurements["wall-1"].length_m).toBe(3);
    const context = await browser.newContext({ serviceWorkers: "block" });
    try {
      const client = await context.newPage();
      await client.route("**/*", async route => {
        const request = route.request();
        const url = new URL(request.url());
        if (url.origin !== new URL(kit.base_url).origin || request.method() !== "GET") return route.abort();
        if (url.pathname === "/api/extensions" || url.pathname.startsWith("/extensions/") || url.pathname === asset?.url) {
          return route.fulfill({ response: await route.fetch({ headers, maxRedirects: 0 }) });
        }
        if (url.pathname.startsWith("/api/")) return route.abort();
        return route.continue();
      });
      await client.addInitScript(data => { window.toposyncPreview = data; }, render);
      const imageLoaded = asset && client.waitForResponse(kit.base_url + asset.url);
      await client.goto(kit.base_url + render.page);
      if (imageLoaded) {
        const response = await imageLoaded;
        expect(response.status()).toBe(200);
        expect(await response.body()).toEqual(png);
      }
      await expect(client.locator('[data-preview="' + view + '"]')).toHaveAttribute("data-missing-types", "");
      await expect(client.locator(view === "2d" ? "svg" : "canvas").first()).toBeVisible();
      await client.evaluate(() => new Promise(resolve => requestAnimationFrame(() => requestAnimationFrame(resolve))));
      await capture(client, withImage ? captureName : captureName + "-basic");
      expect(await context.cookies()).toEqual([]);
      return render.composition;
    } finally {
      await context.close();
    }
  }
  await renderView("2d", candidate, revision, "composition-2d");
  const projected = await renderView("3d", candidate, revision, "composition-3d");
  expect((await get(source.path)).headers.get("etag")).toBe(revision);
  expect((await send(save, candidate)).status).toBe(200);
  expect((await send(save, candidate)).status).toBe(409);
  const saved = await get(source.path);
  const reopened = await renderView("3d", await saved.json(), saved.headers.get("etag"), "composition-saved");
  expect(reopened.elements).toEqual(projected.elements);
  await confirmRemoval(page, rows(page).getByRole("button"));
  await expect(rows(page)).toHaveCount(0);
  expect((await get(source.path)).status).toBe(401);
  if (asset) expect((await get(asset.url)).status).toBe(401);
}
