const { test, expect } = require("@playwright/test");
const path = require("node:path");
const { deferred } = require("./fixtures/composition");

const streamingStatic = process.env.TOPOSYNC_TEST_STREAMING_STATIC ||
  path.resolve(__dirname, "../extensions/streaming/src/toposync_ext_streaming/static");

function engine(revision, state = "applied", reason = null) {
  return {
    running: state === "applied", host_server_id: "local",
    desired_revision: revision, applied_revision: state === "applied" || state === "stopped" ? revision : null,
    application_state: state, application_reason: reason,
  };
}

const failure = status => ({ status, json: { detail: { error: "private-marker" } } });
const statusNotice = page => page.locator(".streamingApplication");
const streams = page => page.locator(".settingsSplitSidebar .choiceItem");
const dialog = page => page.getByRole("dialog", { name: /^(Create stream|Criar transmissão)$/ });

const healthyJsmpeg = {
  sessions_by_transmission: {}, warnings: [], running_session_count: 0, frames_encoded: 0, bytes_sent: 0, last_error: null,
};

async function openStreams(page, { locale = "en", prefix = "", list = [], jsmpeg = healthyJsmpeg } = {}) {
  const state = {
    jsmpeg, diagnosticReads: 0, list, engine: engine("initial"), writes: [], listReads: 0, statusReads: 0,
    errors: [], outsidePrefix: [], onWrite: null, onList: null, onStatus: null,
  };
  page.on("pageerror", error => state.errors.push(error.message));
  const space = { id: "fixture", name: "Fixture", elements: [] };
  const reads = {
    "/api/auth/status": { mode: "bypass", authenticated: true },
    "/api/extensions": [{
      id: "com.toposync.streaming", name: "Streams", version: "test",
      frontend: { kind: "module-federation", remote_entry_url: "/streams-assets/remoteEntry.js", scope: "streaming", module: "./activate" },
    }],
    "/api/settings/diagnostics": { state: "ok", can_manage: true },
    "/api/settings": { core: {}, extensions: {} },
    "/api/compositions": { active_composition_id: space.id, compositions: [space] },
    "/api/composition": space,
    "/api/processing-servers": { servers: [{ id: "local" }, { id: "remote" }] },
    "/api/streams/settings": { engine: { enabled: true } },
    "/api/streams/live-views": [],
    "/api/streams/health": { status: "ok" },
    "/api/notifications/count": { total: 0, by_priority: {}, unread_total: 0, unread_by_priority: {} },
  };
  await page.addInitScript(({ prefix, locale }) => {
    localStorage.setItem("toposync.locale", locale);
    localStorage.setItem("toposync.render_mode.v1", "2d");
    window.__TOPOSYNC_PUBLIC_BASE_PATH__ = prefix;
  }, { prefix, locale });
  await page.route("**/streams-assets/*.js", route => route.fulfill({
    path: path.join(streamingStatic, path.basename(new URL(route.request().url()).pathname)),
    contentType: "application/javascript",
  }));
  await page.route("**/api/**", async route => {
    const request = route.request();
    const pathname = new URL(request.url()).pathname;
    if (!pathname.startsWith(prefix + "/api/")) {
      state.outsidePrefix.push(pathname);
      return route.fulfill({ status: 404 });
    }
    const endpoint = pathname.slice(prefix.length);
    if (request.method() !== "GET") {
      const write = { method: request.method(), endpoint, body: request.postDataJSON() };
      state.writes.push(write);
      if (state.onWrite) return state.onWrite(route, write);
      return route.fulfill(failure(500));
    }
    if (endpoint === "/api/streams/jsmpeg/status") {
      state.diagnosticReads++;
      return route.fulfill({ json: state.jsmpeg });
    }
    if (endpoint === "/api/streams/transmissions") {
      state.listReads++;
      if (state.onList) return state.onList(route);
      return route.fulfill({ json: state.list });
    }
    if (endpoint === "/api/streams/engine/status") {
      state.statusReads++;
      if (state.onStatus) return state.onStatus(route);
      return route.fulfill({ json: state.engine });
    }
    if (endpoint === "/api/notifications/stream") return route.fulfill({ status: 204 });
    return route.fulfill({ json: reads[endpoint] ?? {} });
  });
  await page.goto(prefix + "/settings");
  await page.getByRole("button", { name: /^(Streams|Transmissões)\b/ }).first().click();
  await page.getByRole("tab", { name: /^(Advanced|Avançado)$/ }).click();
  await expect.poll(() => state.statusReads).toBeGreaterThan(0);
  await expect.poll(() => state.listReads).toBeGreaterThan(0);
  return state;
}

async function create(page, name = "Studio", host = "local") {
  await page.getByRole("button", { name: /^(Add stream|Adicionar transmissão)$/, exact: true }).first().click();
  const form = dialog(page);
  await form.locator("input").first().fill(name);
  if (host !== "local") await form.locator("select").first().selectOption(host);
  await form.getByRole("button", { name: /^(Create stream|Criar transmissão)$/ }).click();
}

test("a saved stream survives an engine status error and a list error under ingress", async ({ page }) => {
  const state = await openStreams(page, { locale: "pt-BR", prefix: "/ingress/isolated" });
  const initialReads = state.listReads;
  state.onWrite = (route, { body }) => {
    const saved = { ...body, id: "studio" };
    state.list = [saved, { ...saved, name: "Other", id: "other", path: "other", outputs: [] }];
    state.onList = state.onStatus = route => route.fulfill(failure(503));
    return route.fulfill({ status: 202, json: saved });
  };
  await create(page);
  await expect(dialog(page)).toHaveCount(0);
  await expect(streams(page)).toHaveText([/Studio/]);
  const notice = statusNotice(page);
  await expect(notice).toContainText("Transmissão salva. Ainda não foi possível confirmar a aplicação.");
  expect(state.listReads).toBeGreaterThan(initialReads);
  await expect(notice).toContainText("Não foi possível atualizar a lista");
  await expect(page.locator("body")).not.toContainText("private-marker");
  state.engine = engine("next", "stopped");
  state.onStatus = state.onList = null;
  await notice.getByRole("button", { name: "Verificar novamente" }).press("Enter");
  await expect(notice).toContainText("Motor parado conforme configurado.");
  await expect(streams(page)).toHaveCount(2);
  expect(state.writes.map(write => write.endpoint)).toEqual(["/api/streams/transmissions"]);
  expect(state.outsidePrefix).toEqual([]);
  expect(state.errors).toEqual([]);
});

const localStream = { id: "studio", name: "Studio", path: "studio", host_server_id: "local", enabled: true, outputs: [] };

test("reapplies only the latest revision after a conflict, with no second creation", async ({ page }, testInfo) => {
  const state = await openStreams(page);
  const notice = statusNotice(page);
  const apply = notice.getByRole("button", { name: "Apply current revision" });
  const release = deferred();
  state.onWrite = async (route, { endpoint, body }) => {
    if (endpoint === "/api/streams/transmissions") {
      state.list = [{ ...body, id: "studio" }];
      state.engine = engine("r1", "failed", "port_blocked");
      return route.fulfill({ status: 202, json: state.list[0] });
    }
    if (body.expected_revision === "r1") {
      await release.promise;
      state.engine = engine("r2", "pending", "waiting_recovery");
      return route.fulfill(failure(409));
    }
    state.engine = engine("r2");
    return route.fulfill({ json: state.engine });
  };
  await create(page);
  await expect(notice).toContainText("Stream saved. The local engine could not apply the settings.");
  await expect(notice).toContainText("A required port is unavailable.");
  await expect(notice).toBeFocused();
  await page.screenshot({ path: testInfo.outputPath("port-blocked.png") });
  await apply.click();
  await expect(apply).toBeDisabled();
  await expect(notice).toContainText("Checking the local engine");
  release.resolve();
  await expect(notice).toContainText("The revision changed.");
  await expect(notice).toContainText("Waiting for recovery.");
  await apply.click();
  await expect(notice).toContainText("The local engine applied the current settings.");
  await expect(apply).toHaveCount(0);
  await expect(streams(page)).toHaveCount(1);
  expect(state.writes.slice(1)).toEqual(["r1", "r2"].map(expected_revision => ({
    method: "POST", endpoint: "/api/streams/engine/apply", body: { expected_revision },
  })));
  expect(state.errors).toEqual([]);
});

test("does not repeat an ambiguous creation when the first read also fails", async ({ page }) => {
  const state = await openStreams(page);
  state.onWrite = (route, { body }) => {
    state.list = [{ ...body, id: "studio", host_server_id: "LOCAL" }];
    state.onList = route => route.fulfill(failure(503));
    return route.abort();
  };
  await create(page);
  await expect(dialog(page).getByRole("alert")).toContainText("Could not confirm creation.");
  await expect(dialog(page).locator("input").first()).toHaveValue("Studio");
  expect(state.writes[0].body.outputs[0].id).toBeTruthy();
  state.onList = null;
  await dialog(page).getByRole("button", { name: "Check saved streams" }).press("Enter");
  await expect(dialog(page)).toHaveCount(0);
  await expect(streams(page)).toHaveText([/Studio/]);
  await expect(statusNotice(page)).toContainText("Stream saved.");
  expect(state.writes).toHaveLength(1);
  expect(state.errors).toEqual([]);
});

test("a shared path alone or an edited output cannot confirm a lost creation", async ({ page }) => {
  const state = await openStreams(page);
  state.onWrite = (route, { body }) => {
    const output = body.outputs[0];
    const changed = state.writes.length === 1 ? { ...output, id: "unrelated" } : { ...output, fps_limit: 90 };
    state.list = [{ ...body, id: "other", outputs: [changed] }];
    return route.abort();
  };
  await create(page);
  const form = dialog(page);
  await expect(form.getByRole("alert")).toContainText("conflicts");
  await expect(page.getByText(/Stream saved\./)).toHaveCount(0);
  await form.locator("input").first().fill("Studio two");
  await form.getByRole("button", { name: "Create stream" }).click();
  await expect(form.getByRole("alert")).toContainText("conflicts");
  await expect(form.locator("input").first()).toHaveValue("Studio two");
  await expect(page.getByText(/Stream saved\./)).toHaveCount(0);
  expect(state.writes).toHaveLength(2);
  expect(state.errors).toEqual([]);
});

test("a missing stream may be sent again only on explicit action after a fresh read", async ({ page }) => {
  const state = await openStreams(page);
  const before = state.listReads;
  state.onWrite = (route, { body }) => {
    if (state.writes.length === 1) return route.abort();
    state.list = [{ ...body, id: "studio" }];
    return route.fulfill({ json: state.list[0] });
  };
  await create(page);
  await expect(dialog(page).getByRole("alert")).toContainText("stream was not found");
  expect(state.listReads).toBeGreaterThan(before);
  expect(state.writes).toHaveLength(1);
  await dialog(page).getByRole("button", { name: "Create stream" }).click();
  await expect(statusNotice(page)).toContainText("Stream saved.");
  expect(state.writes).toHaveLength(2);
  expect(state.writes[1]).toEqual(state.writes[0]);
});

test("remote changes never inherit confirmation or retry from a local engine", async ({ page }) => {
  const state = await openStreams(page);
  state.onWrite = (route, { body }) => {
    state.list = [{ ...body, id: "remote-output" }];
    return route.fulfill({ status: 202, json: state.list[0] });
  };
  await create(page, "Studio", "remote");
  const notice = statusNotice(page);
  await expect(notice).toContainText("Application on the remote server has not been confirmed.");
  await expect(notice).not.toContainText("local engine");
  await expect(notice.getByRole("button", { name: "Apply current revision" })).toHaveCount(0);
  expect(state.writes[0].body.host_server_id).toBe("remote");
  expect(state.errors).toEqual([]);
});

test("deletion remains confirmed while the engine is blocked and retry is forbidden", async ({ page }) => {
  const state = await openStreams(page, { list: [localStream] });
  state.onWrite = (route, { method }) => {
    if (method === "DELETE") {
      state.list = [];
      state.engine = engine("r3", "failed", "port_blocked");
      return route.fulfill({ status: 202, json: { ok: true } });
    }
    return route.fulfill(failure(403));
  };
  await page.locator(".settingsSplitMain").getByRole("button", { name: "Delete", exact: true }).click();
  await page.getByRole("dialog", { name: "Delete stream" }).getByRole("button", { name: "Delete", exact: true }).click();
  const notice = statusNotice(page);
  await expect(notice).toContainText("Stream deleted.");
  await expect(streams(page)).toHaveCount(0);
  const apply = notice.getByRole("button", { name: "Apply current revision" });
  await apply.click();
  await expect(notice.getByRole("alert")).toContainText("do not have permission");
  await expect(apply).toHaveCount(0);
  await expect(page.locator("body")).not.toContainText("private-marker");
  expect(state.writes.map(item => item.endpoint)).toEqual(["/api/streams/transmissions/studio", "/api/streams/engine/apply"]);
  expect(state.errors).toEqual([]);
});

test("late reads from an older write cannot undo a newer confirmation", async ({ page }) => {
  const state = await openStreams(page);
  const release = deferred();
  const delayed = [deferred(), deferred()];
  const finished = [deferred(), deferred()];
  const hold = (index, json) => async route => {
    delayed[index].resolve();
    await release.promise;
    try {
      await route.fulfill({ json });
    } finally {
      finished[index].resolve();
    }
  };
  state.onWrite = (route, { body }) => {
    const stream = { ...body, id: body.path };
    state.list = [stream, ...state.list];
    if (state.writes.length === 1) {
      state.onList = hold(0, state.list);
      state.onStatus = hold(1, engine("r1", "failed", "port_blocked"));
    } else {
      state.onList = state.onStatus = null;
      state.engine = engine("r2");
    }
    return route.fulfill({ json: stream });
  };
  await create(page);
  await Promise.all(delayed.map(item => item.promise));
  await expect(statusNotice(page)).toContainText("Checking the local engine");
  await create(page, "Second");
  await expect(statusNotice(page)).toContainText("The local engine applied");
  release.resolve();
  await Promise.all(finished.map(item => item.promise));
  await expect(streams(page)).toHaveText([/Second/, /Studio/]);
  await expect(statusNotice(page)).toContainText("The local engine applied");
  expect(state.errors).toEqual([]);
});

test("a rejected save before switching streams keeps the dirty draft", async ({ page }) => {
  const state = await openStreams(page, { list: [localStream, { ...localStream, name: "Other", id: "other", path: "other" }] });
  const name = page.locator(".streamingFormGridTransmissionPrimary input").first();
  await name.fill("Updated studio");
  state.onWrite = route => route.fulfill(failure(409));
  await streams(page).filter({ hasText: "Other" }).click();
  await page.locator(".modalPanel").getByRole("button", { name: "Save", exact: true }).click();
  await expect(page.locator(".settingsSplitMain [role=alert]")).toContainText("conflicts");
  await expect(name).toHaveValue("Updated studio");
  await expect(streams(page).first()).toHaveClass(/isSelected/);
  state.onWrite = (route, { body }) => {
    state.list[0] = body;
    state.engine = engine("updated", "pending", "applying");
    return route.fulfill({ status: 202, json: body });
  };
  await page.locator(".settingsSplitMain").getByRole("button", { name: "Save", exact: true }).click();
  await expect(statusNotice(page)).toContainText("Applying settings");
  await expect(statusNotice(page).getByRole("button", { name: "Apply current revision" })).toHaveCount(0);
  await expect(streams(page).first()).toContainText("Updated studio");
  expect(state.writes.map(item => item.endpoint)).toEqual(["/api/streams/transmissions/studio", "/api/streams/transmissions/studio"]);
  expect(state.errors).toEqual([]);
});

test("reopening the panel shows pending remote application separately from local confirmation", async ({ page }) => {
  const state = await openStreams(page);
  state.engine.remote_destinations = [{ ...engine("remote", "pending", "unconfirmed"), host_server_id: "remote" }];
  await page.reload();
  await page.getByRole("button", { name: /^Streams\b/ }).first().click();
  const notice = statusNotice(page);
  await expect(notice).toContainText("The local engine applied the current settings.");
  await expect(notice).toContainText("Application on the remote server has not been confirmed.");
  await expect(notice.getByRole("button", { name: "Apply current revision" })).toHaveCount(0);
  expect(state.writes).toHaveLength(0);
  expect(state.errors).toEqual([]);
});

test("an interrupted delete is verified by identity without repeating DELETE", async ({ page }) => {
  const state = await openStreams(page, { list: [localStream] });
  state.onWrite = route => {
    state.onList = route => route.fulfill(failure(503));
    state.list = [{ ...localStream, id: "replacement", name: "Replacement" }];
    return route.abort();
  };
  await page.locator(".settingsSplitMain").getByRole("button", { name: "Delete", exact: true }).click();
  const modal = page.getByRole("dialog", { name: "Delete stream" });
  await modal.getByRole("button", { name: "Delete", exact: true }).click();
  await expect(modal.getByRole("alert")).toContainText("Could not confirm deletion");
  state.onList = null;
  await modal.getByRole("button", { name: "Check saved streams" }).click();
  await expect(statusNotice(page)).toContainText("Stream deleted.");
  await expect(streams(page)).toHaveText([/Replacement/]);
  expect(state.writes.map(item => item.method)).toEqual(["DELETE"]);
  expect(state.errors).toEqual([]);
});

test("invalid JSMPEG diagnostics do not prevent creation or expose the response", async ({ page }) => {
  const state = await openStreams(page, { jsmpeg: {} });
  const diagnostic = page.getByRole("alert").filter({ hasText: "JSMPEG diagnostics are unavailable" });
  await expect(diagnostic).toBeVisible();
  state.jsmpeg = { ...healthyJsmpeg, sessions_by_transmission: { unexpected: {} }, warnings: ["private-marker"] };
  state.onWrite = (route, { body }) => {
    state.list = [{ ...body, id: "studio" }];
    state.engine = engine("r1", "failed", "port_blocked");
    return route.fulfill({ status: 202, json: state.list[0] });
  };
  await create(page);
  await expect(statusNotice(page)).toContainText("Stream saved. The local engine could not apply the settings.");
  await expect(streams(page)).toHaveText([/Studio/]);
  await expect.poll(() => state.diagnosticReads).toBeGreaterThan(1);
  await expect(diagnostic).toBeVisible();
  await expect(page.locator("body")).not.toContainText("private-marker");
  state.jsmpeg = { ...healthyJsmpeg, frames_encoded: 73 };
  await expect(page.getByText(/Encoded frames: 73/)).toBeVisible();
  await expect(diagnostic).toHaveCount(0);
  expect(state.writes).toHaveLength(1);
  expect(state.errors).toEqual([]);
});

test("an invalid engine status cannot confirm a saved change or supply a retry revision", async ({ page }) => {
  const state = await openStreams(page);
  state.onWrite = (route, { body }) => {
    state.list = [{ ...body, id: "studio" }];
    state.engine = engine(123);
    return route.fulfill({ status: 202, json: state.list[0] });
  };
  await create(page);
  const notice = statusNotice(page);
  const check = notice.getByRole("button", { name: "Check again" });
  const unknown = "Stream saved. Application could not be confirmed yet.";
  await expect(notice).toContainText(unknown);
  for (const invalid of [
    { ...engine("r1"), running: false },
    { ...engine("r1"), host_server_id: " " },
    { ...engine("r1"), remote_destinations: [{}] },
    { ...engine("r1", "failed"), application_reason: "private-marker" },
  ]) {
    state.engine = invalid;
    const reads = state.statusReads;
    await check.click();
    await expect.poll(() => state.statusReads).toBeGreaterThan(reads);
    await expect(check).toBeEnabled();
    await expect(notice).toContainText(unknown);
    await expect(notice.getByRole("button", { name: "Apply current revision" })).toHaveCount(0);
    await expect(page.locator("body")).not.toContainText("private-marker");
  }
  state.engine = engine("r1");
  await check.click();
  await expect(notice).toContainText("The local engine applied the current settings.");
  expect(state.writes).toHaveLength(1);
  expect(state.errors).toEqual([]);
});

test("a confirmed engine can still need reconciliation, independently of permission to write", async ({ page }) => {
  const state = await openStreams(page, { locale: "pt-BR" });
  state.engine = { ...engine("current"), pipeline_reconciliation_pending: true, can_write_settings: false };
  await page.reload();
  await page.getByRole("button", { name: /^Transmissões\b/ }).first().click();
  const notice = statusNotice(page);
  const check = notice.getByRole("button", { name: "Verificar novamente" });
  const reconcile = page.getByRole("button", { name: "Reconciliar transmissões" });
  await expect(notice).toContainText("O motor local aplicou as configurações atuais.");
  await expect(notice).toContainText("Um administrador precisa sincronizar");
  await expect(reconcile).toHaveCount(0);
  state.engine = { ...engine("changed", "failed", "port_blocked"), can_write_settings: false };
  await check.click();
  await expect(notice).toContainText("Uma porta necessária");
  await expect(notice.getByRole("button", { name: "Aplicar revisão atual" })).toHaveCount(0);
  expect(state.writes).toHaveLength(0);
  state.engine = { ...engine("changed"), pipeline_reconciliation_pending: true, can_write_settings: true };
  await check.click();
  await expect(notice).toContainText("As alterações dos fluxos não foram sincronizadas.");
  await expect(reconcile).toHaveCount(1);
  state.onWrite = route => {
    state.engine.pipeline_reconciliation_pending = false;
    state.list = [{ ...localStream, created_at: null, updated_at: null }];
    return route.fulfill({ json: { transmissions: state.list } });
  };
  await reconcile.press("Enter");
  await expect(notice).toContainText("O motor local aplicou as configurações atuais.");
  await expect(notice).not.toContainText("não foram sincronizadas");
  await page.getByRole("tab", { name: "Avançado" }).click();
  await expect(streams(page)).toHaveText([/Studio/]);
  expect(state.writes.map(item => [item.method, item.endpoint])).toEqual([["POST", "/api/streams/reconcile"]]);
  expect(state.errors).toEqual([]);
});
