const { test, expect } = require("@playwright/test");

async function openGallery(page, isMobile) {
  await page.goto("/settings");
  if (isMobile) await page.locator(".settingsMobileNavigation select").selectOption({ label: "Pessoas e pets" });
  else await page.getByRole("button", { name: /^Pessoas e pets/ }).click();
  return page.locator(".identityGallery");
}

test("gallery retains authorized selection on refresh and clears removed or revoked photos", async ({ page, isMobile }) => {
  await page.addInitScript(() => localStorage.setItem("toposync.locale", "pt-BR"));
  let identities = [{ id: "cat", name: "Nina", species: "cat", references: 0, occurrences: 1, representative_id: null }];
  await page.route("**/api/vision/identities", route => route.fulfill({ json: {
    identities, revision: 1, permissions: { curate: true, history: false },
  } }));
  let observations = ["first", "second"].map(id => ({ id, occurrence_id: "visit", species: "cat",
    identity_id: null, eligible: true, confirmed: false, reference: false, cluster_id: null, editable: true }));
  let revoked = false;
  await page.route("**/api/vision/identities/observations?*", route => revoked
    ? route.fulfill({ status: 403, json: { detail: "revoked" } })
    : route.fulfill({ json: { observations: new URL(route.request().url()).searchParams.has("identity_id") && !identities.length ? [] : observations, revision: 1, next_cursor: null } }));
  let partialAvailable = false;
  await page.route("**/api/vision/identities/observations/*/image", route => partialAvailable || route.request().url().includes("/first/image")
    ? route.fulfill({ contentType: "image/svg+xml", body: '<svg xmlns="http://www.w3.org/2000/svg" width="32" height="32"><circle cx="16" cy="16" r="12"/></svg>' })
    : route.fulfill({ status: 404 }));
  const gallery = await openGallery(page, isMobile);
  await gallery.getByRole("checkbox", { name: "Para revisar", exact: true }).check();
  await gallery.getByRole("checkbox", { name: "Selecionar as 2 fotos exibidas do grupo 1", exact: true }).check();
  await expect(gallery.getByText("2 fotos selecionadas", { exact: true })).toBeVisible();
  await gallery.getByRole("button", { name: "Identificar seleção" }).click();
  await expect(gallery.getByRole("button", { name: "Remover associações selecionadas" })).toHaveCount(0);
  const editor = gallery.locator("form");
  const save = editor.getByRole("button", { name: "Salvar", exact: true });
  await editor.getByRole("radio", { name: "Nina" }).check();
  await expect(save).toBeEnabled();
  await editor.getByRole("searchbox").fill("outra gata");
  await page.evaluate(() => window.dispatchEvent(new PageTransitionEvent("pagehide")));
  await expect(page.getByRole("searchbox")).toHaveCount(0);
  await page.evaluate(() => window.dispatchEvent(new PageTransitionEvent("pageshow", { persisted: true })));
  await expect(editor.getByRole("searchbox")).toHaveValue("outra gata");
  await expect(editor.getByRole("radio", { name: "Nina" })).toHaveCount(0);
  await expect(save).toBeDisabled();
  let submissions = 0;
  await page.route("**/api/vision/identities/curation", route => {
    submissions++;
    return route.fulfill({ status: 409, json: { detail: "unexpected mutation" } });
  });
  await editor.evaluate(form => form.requestSubmit());
  await editor.getByRole("searchbox").fill("Nina");
  await expect(save).toBeEnabled();
  expect(submissions).toBe(0);
  await editor.locator("summary", { hasText: "Fotos de referência" }).press("Enter");
  const first = editor.getByRole("checkbox", { name: "Usar foto 1" });
  await expect(first).toBeEnabled();
  await expect(first).not.toBeChecked();
  const viewFirst = editor.getByRole("button", { name: "Ver foto 1", exact: true });
  await viewFirst.press("Enter");
  const preview = editor.getByRole("region", { name: "Foto retida", exact: true });
  await expect(preview.getByRole("heading")).toBeFocused();
  await expect(preview.locator("img")).toHaveAttribute("src", /first\/image$/);
  await expect(first).not.toBeChecked();
  await preview.getByRole("button", { name: "Voltar às fotos" }).press("Enter");
  await expect(preview).toHaveCount(0);
  await expect(viewFirst).toBeFocused();
  await expect(editor.getByRole("radio", { name: "Nina" })).toBeChecked();
  await expect(editor.getByRole("button", { name: "Ver foto 2", exact: true })).toHaveCount(0);
  await expect(editor.getByRole("checkbox", { name: "Usar foto 2" })).toBeDisabled();
  const retryPhoto = editor.getByRole("button", { name: "Recarregar foto 2" });
  await retryPhoto.press("Enter");
  await expect(retryPhoto).toBeEnabled();
  await expect(retryPhoto).toBeFocused();
  partialAvailable = true;
  await retryPhoto.press("Enter");
  await expect(editor.getByRole("checkbox", { name: "Usar foto 2" })).toBeFocused();
  await editor.locator('img[src*="/first/image"]').click();
  await expect(first).toBeChecked();
  const submitted = page.waitForRequest(request => request.url().endsWith("/curation") && request.method() === "POST");
  await save.press("Enter");
  const { values } = (await submitted).postDataJSON();
  expect(values.observation_ids).toEqual(["first", "second"]);
  expect(values.reference_observation_ids).toEqual(["first"]);
  await expect(editor.getByRole("alert")).toBeVisible();
  await editor.getByRole("button", { name: "Cancelar" }).click();
  await expect(gallery.getByRole("button", { name: "Identificar seleção" })).toBeFocused();
  await expect(gallery.getByRole("checkbox", { name: "Selecionar as 2 fotos exibidas do grupo 1", exact: true })).toBeChecked();
  const refresh = gallery.getByRole("button", { name: "Atualizar", exact: true });
  await refresh.click();
  await expect(refresh).toBeEnabled();
  await expect(gallery.getByText("2 fotos selecionadas", { exact: true })).toBeVisible();
  await expect(refresh).toBeFocused();
  observations = observations.slice(1);
  await refresh.click();
  await expect(gallery.getByText("1 foto selecionada", { exact: true })).toBeVisible();
  revoked = true;
  await refresh.click();
  await expect(gallery.getByRole("alert")).toBeVisible();
  await expect(gallery.getByRole("checkbox", { name: /Selecionar/ })).toHaveCount(0);
  revoked = false;
  await gallery.getByRole("alert").getByRole("button").click();
  await expect(gallery.getByText("0 fotos selecionadas", { exact: true })).toBeVisible();
  identities = [{ id: "profile", name: "Perfil de ensaio", species: "cat", references: 0, occurrences: 1, representative_id: null }];
  await refresh.click();
  await gallery.getByRole("checkbox", { name: "Para revisar", exact: true }).uncheck();
  await gallery.getByRole("button", { name: /Perfil de ensaio/ }).click();
  await expect(gallery.getByRole("heading", { name: "Perfil de ensaio", exact: true })).toBeVisible();
  identities = [];
  await refresh.click();
  await gallery.getByRole("checkbox", { name: "Para revisar", exact: true }).check();
  await expect(gallery.getByRole("checkbox", { name: "Selecionar foto 1", exact: true })).toBeVisible();
});

test("profile promotes displayed photos and allows removing a legacy reference without a photo", async ({ page, isMobile }) => {
  await page.addInitScript(() => localStorage.setItem("toposync.locale", "pt-BR"));
  const profile = { id: "profile", name: "Nina", species: "cat", references: 1, occurrences: 3 };
  const rows = ["retry", "missing", "legacy"].map((id, index) => ({
    id, occurrence_id: id, species: "cat", identity_id: profile.id, eligible: true, confirmed: true,
    reference: id === "legacy", editable: true, has_image: index === 0,
  }));
  await page.route("**/api/vision/identities", route => route.fulfill({
    json: { identities: [profile], revision: 1, permissions: { curate: true } },
  }));
  await page.route("**/api/vision/identities/observations?*", route => route.fulfill({
    json: { observations: rows, revision: 1, next_cursor: null },
  }));
  let photoReady = false;
  const loads = [];
  await page.route("**/api/vision/identities/observations/*/image", route => {
    const id = new URL(route.request().url()).pathname.split("/").at(-2);
    loads.push(id);
    return photoReady && id === "retry"
      ? route.fulfill({ contentType: "image/svg+xml", body: '<svg xmlns="http://www.w3.org/2000/svg" width="32" height="32"/>' })
      : route.fulfill({ status: 404 });
  });
  const gallery = await openGallery(page, isMobile);
  await gallery.getByRole("button", { name: /Nina/ }).click();
  const select = index => gallery.getByRole("checkbox", { name: (index === 1 ? "Selecionar foto " : "Selecionar registro ") + index, exact: true });
  const add = gallery.getByRole("button", { name: "Usar seleção como referência" });
  await select(1).check();
  const retry = gallery.getByRole("button", { name: "Recarregar foto 1" });
  await expect(retry).toBeVisible();
  await expect(add).toBeDisabled();
  photoReady = true;
  await retry.press("Enter");
  await expect(add).toBeEnabled();
  await expect(gallery.getByRole("button", { name: "Ver foto 1", exact: true })).toBeFocused();
  await select(2).check();
  await expect(add).toBeDisabled();
  await expect(gallery.getByText("2 registros selecionados", { exact: true })).toBeVisible();
  await expect(gallery.getByRole("button", { name: "Ver foto 2" })).toBeDisabled();
  await select(1).uncheck();
  await select(2).uncheck();
  await select(3).check();
  await expect(add).toBeDisabled();
  await expect(gallery.getByRole("button", { name: "Deixar de usar referências selecionadas" })).toBeEnabled();
  expect(loads).toEqual(["retry", "retry"]);
});

test("reviewers can compare and select photos within a single group", async ({ page, isMobile }) => {
  await page.addInitScript(() => localStorage.setItem("toposync.locale", "pt-BR"));
  const observations = ["missing", "first", "compare", "elsewhere"].map(id => ({
    id, occurrence_id: id === "elsewhere" ? id : "group", identity_id: null, species: "cat",
    has_image: id !== "missing", eligible: true, confirmed: false, reference: false, editable: true,
  }));
  await page.route("**/api/vision/identities", route => route.fulfill({
    json: { identities: [], revision: 1, permissions: { curate: true } },
  }));
  await page.route("**/api/vision/identities/observations?*", route => route.fulfill({
    json: { observations, revision: 1, next_cursor: null },
  }));
  let comparisonFailed = false;
  await page.route("**/api/vision/identities/observations/*/image", route => {
    if (comparisonFailed && route.request().url().endsWith("/compare/image")) return route.fulfill({ status: 404 });
    return route.fulfill({ contentType: "image/svg+xml", body: '<svg xmlns="http://www.w3.org/2000/svg" width="32" height="32"/>' });
  });
  const gallery = await openGallery(page, isMobile);
  await gallery.getByRole("checkbox", { name: "Para revisar", exact: true }).check();
  const cover = gallery.getByRole("button", { name: "Ver foto 1", exact: true });
  await expect(cover).toBeEnabled();
  await expect(cover.locator("img")).toHaveAttribute("src", /first\/image$/);
  await cover.press("Enter");
  const inspector = gallery.locator(".identityInspector");
  await expect(inspector.getByRole("heading")).toHaveText("Foto 1 de 2");
  const next = inspector.getByRole("button", { name: "Próxima foto" });
  await next.press("Enter");
  await expect(next).toBeFocused();
  await expect(next).toHaveAttribute("aria-disabled", "true");
  await expect(inspector.locator("img")).toHaveAttribute("src", /compare\/image$/);
  const choice = inspector.getByRole("checkbox", { name: "Selecionar para identificar" });
  await expect(choice).toBeEnabled();
  await choice.press("Space");
  await expect(choice).toBeChecked();
  await inspector.getByRole("button", { name: "Foto anterior" }).press("Enter");
  await expect(choice).not.toBeChecked();
  await inspector.getByRole("button", { name: "Voltar às fotos" }).press("Enter");
  await expect(cover).toBeFocused();
  await expect(gallery.getByText("1 foto selecionada", { exact: true })).toBeVisible();
  await gallery.locator("summary", { hasText: "Revisar 3 fotos" }).press("Enter");
  await expect(gallery.getByRole("checkbox", { name: "Selecionar foto 3 do grupo 1" })).toBeChecked();
  comparisonFailed = true;
  await gallery.getByRole("button", { name: "Ver foto 3 do grupo 1" }).press("Enter");
  await expect(inspector.getByText("Foto indisponível")).toBeVisible();
  await expect(choice).toBeChecked();
  await choice.press("Space");
  await expect(choice).not.toBeChecked();
  await expect(choice).toBeDisabled();
});

test("choosing a profile photo keeps the second page and keyboard focus", async ({ page, isMobile }) => {
  await page.addInitScript(() => localStorage.setItem("toposync.locale", "pt-BR"));
  const profile = { id: "cat", name: "Nina", species: "cat", references: 0, occurrences: 2,
    representative_id: "first", portrait_selected: false };
  await page.route("**/api/vision/identities", route => route.fulfill({
    json: { identities: [profile], permissions: { curate: true }, revision: 7 },
  }));
  let initialPages = 0;
  await page.route("**/api/vision/identities/observations?*", route => {
    const next = new URL(route.request().url()).searchParams.has("cursor");
    if (!next) initialPages++;
    const id = next ? "second" : "first";
    return route.fulfill({ json: { observations: [{ id, occurrence_id: id, identity_id: "cat",
      editable: true, confirmed: true, has_image: true }], revision: 7, next_cursor: next ? null : "next" } });
  });
  await page.route("**/api/vision/identities/observations/*/image", route => route.fulfill({
    contentType: "image/svg+xml", body: '<svg xmlns="http://www.w3.org/2000/svg" width="32" height="32"/>',
  }));
  await page.route("**/api/vision/identities/cat/portrait", route => {
    expect(route.request().method()).toBe("PUT");
    expect(route.request().postDataJSON()).toEqual({
      observation_id: "second", previous_observation_id: null, expected_revision: 7,
    });
    profile.representative_id = "second";
    profile.portrait_selected = true;
    return route.fulfill({ json: { observation_id: "second" } });
  });
  const gallery = await openGallery(page, isMobile);
  await gallery.getByRole("button", { name: /Nina/ }).click();
  await gallery.getByRole("button", { name: "Carregar mais fotos" }).press("Enter");
  const second = gallery.getByRole("button", { name: "Ver foto 2" });
  await second.press("Enter");
  const inspector = gallery.locator(".identityInspector");
  const choose = inspector.getByRole("button", { name: "Usar como foto do perfil" });
  await expect(choose).toBeEnabled();
  const before = initialPages;
  await choose.press("Enter");
  await expect(inspector.getByRole("button", { name: "Voltar à escolha automática da foto" })).toBeFocused();
  await inspector.getByRole("button", { name: "Voltar às fotos" }).press("Enter");
  await expect(second).toBeFocused();
  await expect(second.locator("..").getByText("Foto do perfil", { exact: true })).toBeVisible();
  expect(initialPages).toBe(before);
});

test("photo comparison follows the selected profile and only the retained draft photos", async ({ page, isMobile }) => {
  await page.addInitScript(() => localStorage.setItem("toposync.locale", "pt-BR"));
  const profile = { id: "cat", name: "Nina", species: "cat", representative_id: "portrait", references: 0, occurrences: 2 };
  let requests = 0;
  await page.route("**/api/vision/identities", route => route.fulfill({
    json: { identities: [profile], permissions: { curate: true }, revision: 3 },
  }));
  await page.route("**/api/vision/identities/observations?*", route => route.fulfill({ json: {
    observations: ["earlier", "later"].map(id => ({ id, occurrence_id: id, species: "cat", identity_id: profile.id,
      has_image: true, editable: true, eligible: true, confirmed: true, reference: false })),
    revision: 3, next_cursor: null,
  } }));
  await page.route("**/api/vision/identities/observations/*/image", route => route.fulfill({
    contentType: "image/svg+xml", body: '<svg xmlns="http://www.w3.org/2000/svg" width="64" height="48"/>',
  }));
  await page.route("**/api/vision/identities/curation", route => {
    requests++;
    return route.fulfill({ status: 409, json: {} });
  });
  const gallery = await openGallery(page, isMobile);
  await gallery.getByRole("button", { name: /Nina/ }).click();
  for (const n of [1, 2]) await gallery.getByRole("checkbox", { name: "Selecionar foto " + n }).check();
  await gallery.getByRole("button", { name: "Identificar ou mover seleção" }).click();
  const form = gallery.locator("form");
  await form.getByRole("radio", { name: "Nina", exact: true }).check();
  const toggle = form.getByRole("button", { name: "Comparar fotos" });
  const chooser = form.getByRole("combobox", { name: "Foto para comparar" });
  await expect(toggle).toHaveAttribute("aria-expanded", "false");
  await toggle.press("Enter");
  await chooser.selectOption("later");
  const figures = form.locator("figure");
  await expect(figures.nth(0).locator("img")).toHaveAttribute("src", /later\/image$/);
  await expect(figures.nth(1).locator("img")).toHaveAttribute("src", /portrait\/image$/);
  await chooser.focus();
  profile.representative_id = "later";
  await page.evaluate(() => window.dispatchEvent(new Event("toposync:identity-portrait-changed")));
  await expect(toggle).toBeFocused();
  await expect(toggle).toHaveAttribute("aria-expanded", "false");
  await toggle.press("Enter");
  await expect(chooser).toHaveCount(0);
  await expect(figures.nth(0).locator("img")).toHaveAttribute("src", /earlier\/image$/);
  await expect(figures.nth(1).locator("img")).toHaveAttribute("src", /later\/image$/);
  await form.getByRole("radio", { name: "Criar uma nova identidade" }).check();
  await expect(toggle).toHaveCount(0);
  await expect(figures).toHaveCount(0);
  await expect(form.getByRole("textbox", { name: "Nome", exact: true })).toBeVisible();
  expect(requests).toBe(0);
});

test("gallery masks previous access while a restored page is revalidated", async ({ page, isMobile }) => {
  await page.addInitScript(() => localStorage.setItem("toposync.locale", "pt-BR"));
  let revoked = false;
  let release;
  const pending = new Promise(resolve => { release = resolve; });
  await page.route("**/api/vision/identities", async route => {
    if (revoked) {
      await pending;
      return route.fulfill({ status: 403, json: { detail: "revoked" } });
    }
    return route.fulfill({ json: { revision: 1, permissions: { curate: true, history: true },
      identities: [{ id: "private", name: "Nome reservado", species: "cat", references: 0, occurrences: 1 }] } });
  });
  const gallery = await openGallery(page, isMobile);
  await expect(gallery.getByText("Nome reservado")).toBeVisible();
  await page.evaluate(() => window.dispatchEvent(new PageTransitionEvent("pagehide")));
  await expect(page.getByText("Nome reservado")).toHaveCount(0);
  revoked = true;
  const request = page.waitForRequest(r => new URL(r.url()).pathname.endsWith("/vision/identities"));
  await page.evaluate(() => window.dispatchEvent(new PageTransitionEvent("pageshow", { persisted: true })));
  await request;
  await expect(page.getByText("Nome reservado")).toHaveCount(0);
  release();
  await expect(gallery.getByRole("alert")).toBeVisible();
  await expect(page.getByText("Nome reservado")).toHaveCount(0);
});

test("album exposes distinct namesakes, restores focus and keeps favorites personal", async ({ page }) => {
  await page.addInitScript(() => localStorage.setItem("toposync.locale", "pt-BR"));
  const identities = ["Ana", "Nina", "Nina"].map((name, index) => ({
    name, id: String(index), species: "cat", favorite: false, references: 1, occurrences: 1, representative_id: null,
  }));
  let order = "name";
  await page.route("**/api/vision/identities", route => route.fulfill({ json: {
    identities, revision: 1, permissions: { curate: false, history: false }, album: { order, personal: true },
  } }));
  await page.route("**/api/vision/identities/2/favorite", route => {
    identities[2].favorite = route.request().postDataJSON().favorite;
    return route.fulfill({ json: {} });
  });
  await page.route("**/api/vision/identities/preferences/order", route => {
    order = route.request().postDataJSON().order;
    return route.fulfill({ json: {} });
  });
  await page.route("**/api/vision/identities/observations?*", route => route.fulfill({ json: { observations: [], revision: 1 } }));
  await page.goto("/");
  await page.getByRole("button", { name: "Pessoas e pets", exact: true }).click();
  const grid = page.locator(".identityAlbumGrid");
  const favorite = grid.getByRole("button", { name: "Favoritar Nina (2/2)", exact: true });
  await favorite.focus();
  await page.keyboard.press("Space");
  await expect(favorite).toHaveAttribute("aria-pressed", "true");
  await expect(favorite).toBeFocused();
  await page.getByRole("combobox", { name: "Ordenar" }).selectOption("favorites_first");
  const profile = grid.locator("[data-profile]").first();
  await expect(profile).toHaveAttribute("data-profile", "2");
  await favorite.focus();
  await page.keyboard.press("Space");
  await expect(favorite).toHaveAttribute("aria-pressed", "false");
  await expect(favorite).toBeFocused();
  await page.keyboard.press("Space");
  await expect(profile).toHaveAttribute("data-profile", "2");
  await profile.click();
  await expect(page.getByRole("heading", { name: "Nina", exact: true })).toBeVisible();
  await page.getByRole("button", { name: "Voltar à galeria" }).click();
  await expect(profile).toBeFocused();
  await expect(page.getByRole("button", { name: "Excluir identidade e fotos" })).toHaveCount(0);
});

test("profile draft recovers only for the same authorized viewer and revision", async ({ page }) => {
  await page.addInitScript(() => localStorage.setItem("toposync.locale", "pt-BR"));
  let viewer = "first";
  let revision = 3;
  let unavailable = false;
  const writes = [];
  await page.route("**/api/vision/identities", route => route.fulfill(unavailable ? { status: 503 } : { json: {
    identities: [{ id: "cat", name: "Mimi", species: "cat", references: 1, occurrences: 2 }],
    viewer_scope: viewer, revision, permissions: { curate: true, history: false },
  } }));
  await page.route("**/api/vision/identities/observations?*", route => route.fulfill({ json: { revision, observations: [] } }));
  page.on("request", request => { if (request.url().endsWith("/curation")) writes.push(request.method()); });
  await page.goto("/");
  await page.getByRole("button", { name: "Pessoas e pets", exact: true }).click();
  const gallery = page.locator(".identityAlbum");
  const search = gallery.getByPlaceholder("Buscar por nome");
  const card = gallery.locator("[data-profile=cat]");
  await gallery.getByRole("button", { name: "Buscar e filtrar" }).click();
  await search.fill("Mi");
  await card.click();
  const startRename = async () => {
    await gallery.locator("summary", { hasText: "Editar perfil" }).click();
    await gallery.getByRole("button", { name: "Renomear" }).click();
    await gallery.getByRole("textbox", { name: "Nome", exact: true }).fill("Rascunho de Mimi");
  };
  await startRename();
  const name = gallery.getByRole("textbox", { name: "Nome", exact: true });
  const interrupt = async () => {
    unavailable = true;
    await page.evaluate(() => window.dispatchEvent(new PageTransitionEvent("pagehide")));
    await expect(name).toHaveCount(0);
    await page.evaluate(() => window.dispatchEvent(new PageTransitionEvent("pageshow", { persisted: true })));
    await expect(gallery.getByRole("alert")).toBeVisible();
    await expect(page.locator('input[value="Rascunho de Mimi"]')).toHaveCount(0);
    unavailable = false;
  };
  await interrupt();
  await gallery.getByRole("alert").getByRole("button").click();
  await expect(name).toHaveValue("Rascunho de Mimi");
  await expect(name).toBeFocused();
  await page.goBack();
  await expect(card).toBeFocused();
  await expect(search).toHaveValue("Mi");
  await page.goForward();
  await expect(gallery.getByRole("heading", { name: "Mimi" })).toBeVisible();
  await startRename();
  await interrupt();
  revision++;
  await gallery.getByRole("alert").getByRole("button").click();
  await expect(gallery.getByText("O contexto da edição mudou. Abra o item novamente para continuar.")).toBeVisible();
  await expect(name).toHaveCount(0);
  await startRename();
  await interrupt();
  viewer = "second";
  await gallery.getByRole("alert").getByRole("button").click();
  await expect(card).toBeVisible();
  await expect(search).toHaveValue("");
  await expect(name).toHaveCount(0);
  expect(writes).toEqual([]);
});
