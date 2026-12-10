const { test, expect } = require("@playwright/test");

async function showNotificationCard(card, toggle) {
  await expect(async () => {
    if (!await card.isVisible() && await toggle.isVisible()) await toggle.click({ timeout: 500 });
    await expect(card).toBeVisible({ timeout: 800 });
  }).toPass({ timeout: 8000 });
}

test("choosing a namesake suggestion opens a draft tied to the reviewed visit", async ({ page }) => {
  await page.addInitScript(() => localStorage.setItem("toposync.locale", "pt-BR"));
  const notification = { id: "suggestion-notice", type: "pipelines.event", title: "Visita com sugestões", priority: "high",
    payload: { data: { recognition: { occurrence_id: "suggestion-visit" } } } };
  const identities = [1, 2, 3].map(index => ({ id: String(index), name: "Nina", species: "cat", references: index,
    representative_id: null, occurrences: index }));
  identities.push(...["João", "Joao"].map((name, index) => ({
    id: String(4 + index), name, species: "cat", references: 0, representative_id: null, occurrences: 1,
  })));
  let revision = 1;
  let candidateIds = ["2", "1"];
  let submissions = 0;
  let retained = true;
  let secondPhoto = false;
  let earlierAvailable = true;
  await page.route(/\/api\/notifications(?:\?.*)?$/, route => route.fulfill({ json: { notifications: [notification], next_cursor: null } }));
  await page.route("**/api/notifications/suggestion-notice", route => route.fulfill({ json: notification }));
  await page.route("**/api/vision/identities", route => route.fulfill({ json: { identities, revision, permissions: { curate: true } } }));
  await page.route("**/api/vision/identities/occurrences/suggestion-visit", route => route.fulfill({ json: {
    id: "suggestion-visit", closed: true, species: "cat", revision, identities: identities.slice(0, 2), editable: true,
    decision: { identity_id: null, status: "suggested", candidate_ids: candidateIds },
    observations: [
      ...(secondPhoto ? [{ id: "earlier", has_image: earlierAvailable, editable: true, eligible: true, reference: false, confirmed: false }] : []),
      { id: "vector-only", has_image: false, editable: true, eligible: true, reference: false, confirmed: false },
      { id: "photo", has_image: retained, editable: true, eligible: true, reference: false, confirmed: false },
    ],
  } }));
  await page.route("**/api/vision/identities/observations/*/image", route => route.fulfill({
    contentType: "image/svg+xml", body: '<svg xmlns="http://www.w3.org/2000/svg" width="32" height="32"/>',
  }));
  await page.route("**/api/vision/identities/curation", route => {
    submissions++;
    return route.fulfill({ status: 409, json: { detail: "unexpected mutation" } });
  });

  await page.goto("/#/main?notification=suggestion-notice");
  await expect(page.locator("html")).toHaveAttribute("lang", "pt-BR");
  const notice = page.getByRole("button", { name: /Visita com sugestões/ }).first();
  const toggle = page.locator(".notificationsToggleButton:visible");
  await expect(notice.or(toggle).first()).toBeVisible();
  await showNotificationCard(notice, toggle);
  await notice.click();
  const dialog = page.getByRole("dialog");
  if (!await dialog.isVisible()) await page.getByRole("button", { name: /detalhes da notifica/i }).click();
  const cover = dialog.getByRole("button", { name: "Ver foto retida" });
  await expect(cover.locator("img")).toHaveAttribute("src", /observations\/photo\/image/);
  const suggestions = dialog.getByRole("button", { name: /^Escolher Nina/ });
  await expect(suggestions).toHaveCount(2);
  await expect(suggestions.first()).toHaveAccessibleName("Escolher Nina · sugestão 1 de 2 · 2 fotos de referência");
  await suggestions.first().press("Enter");
  const form = dialog.locator(".identityForm");
  const chosen = form.getByRole("radio", { name: "Nina · sugestão 1 de 2 · 2 fotos de referência" });
  await expect(chosen).toBeChecked();
  await expect(chosen).toHaveValue("2");
  const existing = form.getByRole("radio", { name: "Escolher uma identidade existente" });
  const create = form.getByRole("radio", { name: "Criar uma nova identidade" });
  await existing.press("ArrowDown");
  await expect(create).toBeFocused();
  await expect(create).toBeChecked();
  await expect(form.getByRole("textbox", { name: "Nome", exact: true })).toBeVisible();
  await create.press("ArrowUp");
  await expect(existing).toBeFocused();
  await expect(existing).toBeChecked();
  await expect(form.getByRole("searchbox", { name: "Buscar por nome" })).toBeVisible();
  await chosen.press("Tab");
  await expect(form.locator("summary", { hasText: "Fotos de referência" })).toBeFocused();
  await expect(chosen).toBeChecked();
  await expect(form.getByRole("radio", { name: /Nina · perfil 3 de 3/ })).not.toBeChecked();
  const search = form.getByRole("searchbox");
  await search.fill("outro");
  await search.press("Escape");
  await expect(search).toBeFocused();
  await expect(search).toHaveValue("");
  await expect(chosen).toBeChecked();
  await search.press("Escape");
  await expect(suggestions.first()).toBeFocused();
  await suggestions.first().press("Enter");
  await search.fill("  JOAO ");
  const accented = form.getByRole("radio", { name: "João", exact: true });
  const unaccented = form.getByRole("radio", { name: "Joao", exact: true });
  await expect(accented).toHaveValue("4");
  await expect(unaccented).toHaveValue("5");
  await expect(form.getByRole("button", { name: "Salvar" })).toBeDisabled();
  await accented.check();
  await expect(accented).toBeChecked();
  await expect(unaccented).not.toBeChecked();
  await expect(form.getByRole("button", { name: "Salvar" })).toBeEnabled();
  await form.getByRole("button", { name: "Cancelar" }).press("Enter");
  await expect(suggestions.first()).toBeFocused();
  await suggestions.first().press("Enter");
  const save = form.getByRole("button", { name: "Salvar" });
  await expect(save).toBeEnabled();
  candidateIds = ["1"];
  await page.evaluate(() => { window.dispatchEvent(new Event("blur")); window.dispatchEvent(new Event("focus")); });
  await expect(form.getByRole("alert")).toContainText("Esse perfil deixou de ser sugerido");
  await expect(save).toBeDisabled();
  await form.evaluate(element => element.requestSubmit());
  expect(submissions).toBe(0);
  await form.getByRole("button", { name: "Cancelar" }).press("Enter");
  await suggestions.first().press("Enter");
  await expect(save).toBeEnabled();
  revision++;
  await page.evaluate(() => { window.dispatchEvent(new Event("blur")); window.dispatchEvent(new Event("focus")); });
  await expect(form.getByRole("alert")).toContainText("A galeria mudou");
  await expect(save).toBeDisabled();
  await form.evaluate(element => element.requestSubmit());
  expect(submissions).toBe(0);
  await form.getByRole("button", { name: "Cancelar" }).press("Enter");
  await suggestions.first().press("Enter");
  await expect(form.getByRole("heading", { name: "Quem é?" })).toBeFocused();
  await form.locator("summary", { hasText: "Fotos de referência" }).click();
  await form.getByRole("checkbox", { name: "Usar foto 1" }).check();
  await expect(save).toBeEnabled();
  const referencePreview = form.locator(".identityInspector");
  await form.getByRole("button", { name: "Ver foto 1" }).press("Enter");
  await expect(referencePreview.getByRole("heading")).toBeFocused();
  secondPhoto = true;
  retained = false;
  await page.evaluate(() => window.dispatchEvent(new Event("toposync:identity-gallery-changed")));
  await expect(referencePreview).toHaveCount(0);
  // The newly arrived photo is outside the draft, so no selected reference remains.
  await expect(form.locator("summary", { hasText: "Fotos de referência" })).toHaveCount(0);
  await expect(form.getByRole("heading", { name: "Quem é?" })).toBeFocused();
  retained = true;
  secondPhoto = false;
  await page.evaluate(() => window.dispatchEvent(new Event("toposync:identity-gallery-changed")));
  await expect(form.getByRole("button", { name: "Ver foto 1" })).toBeVisible();
  await expect(referencePreview).toHaveCount(0);
  retained = false;
  await page.evaluate(() => { window.dispatchEvent(new Event("blur")); window.dispatchEvent(new Event("focus")); });
  await expect(form.getByRole("alert")).toContainText("A galeria mudou");
  await expect(save).toBeDisabled();
  await form.evaluate(element => element.requestSubmit());
  expect(submissions).toBe(0);
  await form.getByRole("button", { name: "Cancelar" }).press("Enter");
  await expect(dialog.getByText("Ainda não há foto retida disponível para esta visita.")).toBeVisible();
  await expect(cover).toHaveCount(0);
  retained = true;
  await page.evaluate(() => { window.dispatchEvent(new Event("blur")); window.dispatchEvent(new Event("focus")); });
  await cover.press("Enter");
  const inspector = dialog.locator(".identityInspector");
  await expect(inspector.getByRole("heading")).toBeFocused();
  secondPhoto = true;
  await page.evaluate(() => window.dispatchEvent(new Event("toposync:identity-gallery-changed")));
  await expect(inspector.getByRole("heading")).toHaveText("Foto 2 de 2");
  const previousPhoto = inspector.getByRole("button", { name: "Foto anterior" });
  await previousPhoto.press("Enter");
  await expect(previousPhoto).toBeFocused();
  await expect(previousPhoto).toHaveAttribute("aria-disabled", "true");
  await expect(inspector.locator("img")).toHaveAttribute("src", /observations\/earlier\/image/);
  await inspector.getByRole("button", { name: "Próxima foto" }).press("Enter");
  secondPhoto = false;
  await page.evaluate(() => window.dispatchEvent(new Event("toposync:identity-gallery-changed")));
  await expect(previousPhoto).toHaveCount(0);
  await expect(inspector.getByRole("heading")).toBeFocused();
  retained = false;
  await page.evaluate(() => { window.dispatchEvent(new Event("blur")); window.dispatchEvent(new Event("focus")); });
  await expect(inspector).toHaveCount(0);
  await expect(dialog.getByRole("button", { name: "Escolher outro nome" })).toBeFocused();

  retained = true;
  secondPhoto = true;
  identities[0].representative_id = "confirmed-portrait";
  const refresh = () => page.evaluate(() => window.dispatchEvent(new Event("toposync:identity-gallery-changed")));
  await refresh();
  await expect(dialog.locator(".identityVisitPhotos img")).toHaveAttribute("src", /earlier\/image$/);
  await suggestions.first().press("Enter");
  const compare = form.getByRole("button", { name: "Comparar fotos" });
  await expect(compare).toHaveAttribute("aria-expanded", "true");
  const selector = form.getByRole("combobox", { name: "Foto para comparar" });
  await selector.focus();
  earlierAvailable = false;
  await refresh();
  await expect(selector).toHaveCount(0);
  await expect(compare).toBeFocused();
  await expect(form.locator("figure").first().locator("img")).toHaveAttribute("src", /photo\/image$/);
  retained = false;
  await refresh();
  await expect(compare).toHaveCount(0);
  await expect(form.getByRole("heading", { name: "Quem é?" })).toBeFocused();
  expect(submissions).toBe(0);
  await form.getByRole("button", { name: "Cancelar" }).press("Enter");
  retained = earlierAvailable = true;
  await refresh();
  await expect(dialog.locator(".identityVisitPhotos img")).toHaveAttribute("src", /earlier\/image$/);
  await suggestions.first().press("Enter");
  await form.locator("summary", { hasText: "Escolher as fotos para identificar" }).press("Enter");
  await form.getByRole("checkbox", { name: "Selecionar registro 1" }).uncheck();
  await form.getByRole("checkbox", { name: "Selecionar foto 1" }).uncheck();
  const photoTwo = form.getByRole("checkbox", { name: "Selecionar foto 2" });
  await form.locator("summary", { hasText: "Fotos de referência" }).press("Enter");
  const referenceTwo = form.getByRole("checkbox", { name: "Usar foto 2" });
  await referenceTwo.check();
  await photoTwo.press("Space");
  await expect(photoTwo).toBeFocused();
  await expect(save).toBeDisabled();
  await photoTwo.press("Space");
  await expect(referenceTwo).toBeVisible();
  await expect(referenceTwo).not.toBeChecked();
  const submitted = page.waitForRequest(request => request.method() === "POST" && request.url().endsWith("/curation"));
  await save.press("Enter");
  expect((await submitted).postDataJSON().values).toMatchObject({
    identity_id: "1", observation_ids: ["photo"], reference_observation_ids: [], photos_only: true,
  });
});

test("a card mounted in the background checks permission before displaying a closed visit's name", async ({ page, isMobile }) => {
  await page.addInitScript(() => {
    window.testWindowActive = false;
    Object.defineProperty(document, "hidden", { get: () => !window.testWindowActive });
    Object.defineProperty(document, "hasFocus", { value: () => window.testWindowActive });
  });
  const notice = { id: "card", title: "Closed visit", type: "pipelines.event", priority: "high",
    payload: { priority: "high", data: { recognition: { occurrence_id: "private-visit" } } } };
  await page.route(/\/api\/notifications(?:\?.*)?$/, route => route.fulfill({ json: { notifications: [notice], next_cursor: null } }));
  let allowed = true;
  let summaryReads = 0;
  let detailReads = 0;
  await page.route("**/api/vision/identities/occurrences/private-visit", route => {
    detailReads++;
    return route.fulfill({ status: 403, json: {} });
  });
  await page.route("**/api/vision/identities/occurrences/private-visit/summary", route => {
    summaryReads++;
    return route.fulfill(allowed ? { json: { name: "Luna", closed: true } } : { status: 403, json: {} });
  });
  const focus = active => page.evaluate(value => {
    window.testWindowActive = value;
    document.dispatchEvent(new Event("visibilitychange"));
    window.dispatchEvent(new Event(value ? "focus" : "blur"));
  }, active);
  await page.goto("/#/main");
  const card = page.getByRole("button", { name: /Closed visit/ }).first();
  if (isMobile) await page.locator(".notificationsToggleButton:visible").click();
  await expect(card).toBeVisible();
  allowed = false;
  await focus(true);
  await expect.poll(() => summaryReads).toBe(1);
  await expect(card).not.toContainText("Luna");
  await focus(false);
  allowed = true;
  await focus(true);
  await expect(card).toContainText("Luna");
  await focus(false);
  await expect(card).not.toContainText("Luna");
  allowed = false;
  await focus(true);
  await expect.poll(() => summaryReads).toBe(3);
  await expect(card).not.toContainText("Luna");
  expect(detailReads).toBe(0);
});

test("group cards use an authorized summary without opening member photos", async ({ page }) => {
  await page.addInitScript(() => localStorage.setItem("toposync.locale", "pt-BR"));
  const notification = { id: "two-cats", updatedAt: new Date().toISOString(), type: "pipelines.event", title: "Dois gatos",
    payload: { data: { subject: { type: "group_event", members: ["one", "two"].map(id => ({
      recognition_occurrence_id: id, category: "cat",
    })) } } } };
  await page.route(/\/api\/notifications(?:\?.*)?$/, route => route.fulfill({ json: { notifications: [notification], next_cursor: null } }));
  let memberReads = 0;
  page.on("request", request => {
    if (/\/vision\/identities\/(occurrences|observations)\//.test(request.url())) memberReads++;
  });
  let ready = false;
  await page.route("**/identities/notifications/two-cats/group-summary", route => {
    if (!ready) { ready = true; return route.fulfill({ status: 404, json: {} }); }
    return route.fulfill({ json: { names: ["Amora"], remaining: { cat: 1 }, closed: true } });
  });
  await page.goto("/#/main");
  const card = page.getByRole("button", { name: /Dois gatos/ }).first();
  const toggle = page.locator(".notificationsToggleButton:visible");
  await expect(card.or(toggle).first()).toBeVisible();
  await showNotificationCard(card, toggle);
  await expect(card).toContainText("Amora · 1 gato por identificar");
  expect(memberReads).toBe(0);
});

test("group review only edits a visible member whose visit matches the notification", async ({ page }) => {
  await page.addInitScript(() => localStorage.setItem("toposync.locale", "pt-BR"));
  const members = Array.from({ length: 13 }, (_, i) => ({ recognition_occurrence_id: `member-${i + 1}`, category: "cat" }));
  const notification = { id: "group-review", type: "pipelines.event", title: "Gatos no jardim",
    payload: { data: { subject: { type: "group_event", members } } } };
  const unrelated = { id: "person", name: "Pessoa de outra visita", species: "person", references: 1 };
  let revoked = false;
  let lastMemberReads = 0;
  await page.route(/\/api\/notifications(?:\?.*)?$/, route => route.fulfill({ json: { notifications: [notification], next_cursor: null } }));
  await page.route("**/api/notifications/group-review", route => route.fulfill({ json: notification }));
  await page.route("**/api/vision/identities", route => route.fulfill({ json: { identities: [], revision: 1, permissions: { curate: true } } }));
  await page.route("**/api/vision/identities/occurrences/member-*", route => {
    const id = new URL(route.request().url()).pathname.split("/").pop();
    if (id === "member-13") lastMemberReads++;
    if (id === "member-3" || (revoked && id === "member-13")) return route.fulfill({ status: 403 });
    const mismatch = id === "member-2";
    return route.fulfill({ json: { id, species: mismatch ? "person" : "cat", closed: true, revision: 1, editable: true,
      identities: mismatch ? [unrelated] : [], decision: { identity_id: mismatch ? unrelated.id : null, candidate_ids: [], status: mismatch ? "recognized" : "unobservable", reason: "identity_conflict" },
      observations: [{ id: `photo-${id}`, editable: true, has_image: false, eligible: false, confirmed: false, reference: false }] } });
  });
  await page.goto("/#/main?notification=group-review");
  const notice = page.getByRole("button", { name: /Gatos no jardim/ }).first();
  const toggle = page.locator(".notificationsToggleButton:visible");
  await expect(notice.or(toggle).first()).toBeVisible();
  await showNotificationCard(notice, toggle);
  await notice.click();
  const dialog = page.getByRole("dialog");
  if (!await dialog.isVisible()) await page.getByRole("button", { name: /detalhes da notifica/i }).click();
  const group = dialog.getByRole("region", { name: "Pessoas e pets nesta visita" });
  const tile = n => group.locator(".identityGrid").first().locator(":scope > .identityTile").nth(n);
  await expect(tile(1)).toContainText("Visita indisponível ou restrita");
  await expect(group.getByText(unrelated.name)).toHaveCount(0);
  await expect(tile(1)).toBeDisabled();
  await expect(tile(2)).toBeDisabled();
  await tile(0).press("Enter");
  await group.getByRole("button", { name: "Identificar", exact: true }).press("Enter");
  await group.getByRole("textbox", { name: "Nome", exact: true }).fill("Primeiro gato");
  await group.getByRole("button", { name: "Próximos indivíduos" }).press("Enter");
  await expect(group.locator(".identityForm")).toHaveCount(0);
  await expect(group.getByRole("heading", { name: "Pessoas e pets nesta visita" })).toBeFocused();
  await expect(tile(0)).toBeEnabled();
  await expect(tile(0)).toHaveAttribute("aria-pressed", "false");
  await page.keyboard.press("Tab");
  await expect(tile(0)).toBeFocused();
  await page.keyboard.press("Enter");
  await group.getByRole("button", { name: "Identificar", exact: true }).press("Enter");
  await expect(group.getByRole("textbox", { name: "Nome", exact: true })).toHaveValue("");
  expect(lastMemberReads).toBe(1);
  revoked = true;
  await page.evaluate(() => window.dispatchEvent(new Event("blur")));
  await expect(group.locator(".identityForm")).toBeHidden();
  await page.evaluate(() => window.dispatchEvent(new Event("focus")));
  await expect(tile(0)).toContainText("Visita indisponível ou restrita");
  await expect(group.locator(".identityForm")).toHaveCount(0);
});

test("a new notification retries a missing recognition once, including across focus changes", async ({ page, isMobile }) => {
  const now = new Date("2026-11-01T12:00:00Z");
  await page.addInitScript(() => {
    window.testWindowActive = false;
    Object.defineProperty(document, "hidden", { get: () => !window.testWindowActive });
    Object.defineProperty(document, "hasFocus", { value: () => window.testWindowActive });
  });
  const focus = active => page.evaluate(value => {
    window.testWindowActive = value;
    document.dispatchEvent(new Event("visibilitychange"));
    window.dispatchEvent(new Event(value ? "focus" : "blur"));
  }, active);
  let reads = 0;
  await page.route(/\/api\/notifications(?:\?.*)?$/, route => route.fulfill({ json: { notifications: [{
    id: "late", type: "pipelines.event", title: "Visit arriving before its name", priority: "high",
    createdAt: now.toISOString(),
    payload: { priority: "high", data: { recognition: { occurrence_id: "queued-visit" } } },
  }], next_cursor: null } }));
  const summaryPath = "/api/vision/identities/occurrences/queued-visit/summary";
  await page.route("**" + summaryPath, route => {
    reads++;
    return reads < 4 ? route.fulfill({ status: 404 }) : route.fulfill({ json: { name: "Larry", closed: true } });
  });
  const response = () => page.waitForResponse(reply => reply.url().endsWith(summaryPath));
  await page.goto("/#/main");
  const card = page.getByRole("button", { name: /Visit arriving before its name/ }).first();
  if (isMobile) await page.locator(".notificationsToggleButton:visible").click();
  await expect(card).toBeVisible();
  await page.clock.install({ time: new Date(now.getTime() - 1000) });
  await page.clock.pauseAt(now);
  const initial = response();
  await focus(true);
  await (await initial).finished();
  await page.clock.fastForward(200);
  expect(reads).toBe(1);
  const early = response();
  await page.clock.fastForward(150);
  await (await early).finished();
  expect(reads).toBe(2);

  // A returning window must recheck permission immediately, without restarting the early polling budget.
  await focus(false);
  const refocused = response();
  await focus(true);
  await (await refocused).finished();
  await page.clock.fastForward(1750);
  expect(reads).toBe(3);
  const regular = response();
  await page.clock.fastForward(300);
  await (await regular).finished();
  await expect(card).toContainText("Larry");
  await page.clock.fastForward(5000);
  expect(reads).toBe(4);
});

test("a group identification teaches only the chosen member photo, even when the save response is lost", async ({ page }) => {
  await page.addInitScript(() => localStorage.setItem("toposync.locale", "pt-BR"));
  const members = ["first", "second"].map(id => ({ recognition_occurrence_id: id, category: "cat" }));
  const notification = { id: "teach-one", type: "pipelines.event", title: "Dois gatos no jardim", priority: "high",
    payload: { data: { subject: { type: "group_event", members } } } };
  const profile = { id: "mimi", species: "cat", name: "Mimi", references: 1, occurrences: 1 };
  const writes = [];
  await page.route(/\/api\/notifications(?:\?.*)?$/, route => route.fulfill({ json: { notifications: [notification], next_cursor: null } }));
  await page.route("**/api/notifications/teach-one", route => route.fulfill({ json: notification }));
  await page.route("**/api/vision/identities", route => route.fulfill({ json: {
    identities: writes.length ? [profile] : [], revision: 1 + writes.length, permissions: { curate: true },
  } }));
  await page.route("**/api/vision/identities/occurrences/*", route => {
    const id = new URL(route.request().url()).pathname.split("/").pop();
    const named = id === "second" && writes.length > 0;
    return route.fulfill({ json: { id, closed: true, species: "cat", revision: 1 + writes.length, editable: true,
      identities: named ? [profile] : [], decision: { status: named ? "recognized" : "unknown", reason: named ? "confirmed_photos" : "identity_conflict", candidate_ids: [], identity_id: named ? profile.id : null },
      observations: [1, 2].map(index => ({ id: id + index, has_image: true, editable: true, eligible: true, reference: named && index === 2, confirmed: named && index === 2 })) } });
  });
  await page.route("**/api/vision/identities/observations/*/image", route => route.fulfill({
    contentType: "image/svg+xml", body: '<svg xmlns="http://www.w3.org/2000/svg" width="32" height="32"/>',
  }));
  await page.route("**/api/vision/identities/curation", route => {
    writes.push(route.request().postDataJSON());
    return route.fulfill({ status: 503 });
  });
  await page.goto("/#/main?notification=teach-one");
  const card = page.getByRole("button", { name: /Dois gatos no jardim/ }).first();
  await showNotificationCard(card, page.locator(".notificationsToggleButton:visible"));
  await card.click();
  const dialog = page.getByRole("dialog");
  if (!await dialog.isVisible()) await page.getByRole("button", { name: /detalhes da notifica/i }).click();
  const group = dialog.getByRole("region", { name: "Pessoas e pets nesta visita" });
  await group.locator(".identityGrid").first().locator(":scope > .identityTile").nth(1).click();
  await group.getByRole("button", { name: "Identificar", exact: true }).click();
  const form = group.locator("form");
  await form.getByRole("checkbox", { name: "Selecionar foto 2", exact: true }).check();
  await form.getByRole("textbox", { name: "Nome", exact: true }).fill("Mimi");
  const teach = form.getByRole("checkbox", { name: "Usar esta foto para reconhecer Mimi nas próximas visitas" });
  await expect(teach).not.toBeChecked();
  await teach.check();
  const save = form.getByRole("button", { name: "Salvar", exact: true });
  await save.click();
  await expect(form.getByRole("alert")).toContainText("Não foi possível confirmar");
  await expect(save).toBeDisabled();
  await form.getByRole("alert").getByRole("button").click();
  await expect(group.getByRole("heading", { name: "Mimi", exact: true })).toBeVisible();
  expect(writes).toHaveLength(1);
  expect(writes[0].values).toMatchObject({ name: "Mimi", observation_ids: ["second2"], reference_observation_ids: ["second2"] });
});
