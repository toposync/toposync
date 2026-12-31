const { test, expect } = require("@playwright/test");
const { openComponent } = require("./fixtures/openComponent");

const prefix = "/ingress/demo";
const sequenceId = "n" + "1".repeat(32);
const marker = index => ({
  ts: 1810 - index, pipeline_name: "Entrada norte", node_id: "store",
  metric_id: "store.image", rel_path: "eventos/foto #"+index+".jpg", event_id: "evt-001", group_id: sequenceId,
  camera_id: "entry", camera_name: "Entrada da garagem", confidence: 0.89,
  size_bytes: 24031, notification_id: index < 9 ? "n1" : null,
});
const response = (start, size, total) => ({
  markers: Array.from({ length: size }, (_, i) => marker(start + i)), groups: [], bins: [],
  group_count: 1, total, partial: false, earliest_ts: 1010, next_cursor: start + size < total ? String(start + size) : null,
});

async function prepare(page, query, dimensions) {
  await page.route("**/api/pipelines/telemetry/all/captures?*", route => {
    const url = new URL(route.request().url());
    expect(url.pathname).toBe(prefix + "/api/pipelines/telemetry/all/captures");
    if (!url.searchParams.has("notification_id")) {
      expect(url.searchParams.get("created_after")).toBe("1000");
      expect(url.searchParams.get("created_before")).toBe("1900");
    }
    return query(route, url.searchParams);
  });
  await page.route("**/api/pipeline-image-evidence?*", route => route.fulfill({ json: {} }));
  await page.route("**/files/**", route => {
    const path = new URL(route.request().url()).pathname;
    expect(path).toContain(prefix + "/files/eventos/foto%20%23");
    if (dimensions) {
      const [width, height] = dimensions[Number(path.match(/%23(\d+)\.jpg$/)[1]) % dimensions.length];
      return route.fulfill({ contentType: "image/svg+xml", body: `<svg xmlns="http://www.w3.org/2000/svg" width="${width || 80}" height="${height || 100}"/>` });
    }
    if (path.endsWith("%231.jpg")) return route.fulfill({ status: 404 });
    return route.fulfill({ contentType: "image/svg+xml", body: '<svg xmlns="http://www.w3.org/2000/svg" viewBox="0 0 360 220"><rect width="360" height="220" fill="#32566d"/><path d="M10 200V110L180 10L350 110V200" fill="#559996"/><path d="M150 200V105H210V200" fill="#233147"/></svg>' });
  });
  await openComponent(page, "capture-browser", prefix);
}

test("gallery pages are bounded, use ingress, and return to the selected tile", async ({ page }) => {
  const requests = [];
  await prepare(page, (route, params) => {
    requests.push(params.get("cursor"));
    return route.fulfill({ json: response(Number(params.get("cursor")), 60, 180) });
  });
  const cards = page.locator(".captureTile");
  await expect(cards.first()).toBeVisible();
  await expect(cards.first()).toHaveAccessibleName(/^Entrada da garagem Entrada norte .*evt-001/);
  await expect(cards.first().locator("img")).toHaveAttribute("src", /\.jpg\?preview=1$/);
  await expect(page.locator(".captureMissing").first()).toBeVisible();
  expect(await cards.count()).toBeLessThan(60);
  await page.locator(".captureScroller").evaluate(node => node.scrollTop = node.scrollHeight);
  await expect.poll(() => requests).toEqual([null, "60"]);
  const tile = page.locator('.capturePosition[aria-posinset="61"] button').first();
  await tile.focus();
  const y = await page.locator(".captureScroller").evaluate(node => node.scrollTop);
  await page.keyboard.press("Enter");
  await expect(page.getByRole("dialog")).toContainText("89%");
  await expect(page.locator(".captureLarge img")).toHaveAttribute("src", /\.jpg$/);
  await page.keyboard.press("Escape");
  await expect(tile).toBeFocused();
  expect(await page.locator(".captureScroller").evaluate(node => node.scrollTop)).toBe(y);
});

test("timeline opens a complete group and individual images at mobile width", async ({ page }) => {
  await page.setViewportSize({ width: 320, height: 660 });
  await prepare(page, (route, params) => {
    const data = response(0, 9, 9);
    if (params.get("mode") === "groups") {
      data.groups = [{ id: sequenceId, count: 9, markers: data.markers.slice(0, 4) }];
      data.markers = [];
    }
    if (params.has("group_id")) expect(params.getAll("group_id")).toEqual([sequenceId]);
    return route.fulfill({ json: data });
  });
  await page.getByText("Timeline", { exact: true }).click();
  await expect(page.locator(".captureStory")).toContainText("9 capturas");
  await expect(page.locator(".captureTile.isGroup")).toHaveAccessibleName(/Entrada da garagem 9 capturas \+5/);
  await page.locator(".captureTile.isGroup").click();
  const sequence = page.getByRole("dialog", { name: "Sequência de capturas" });
  await expect(sequence.locator(".captureTile").first()).toBeVisible();
  expect(await sequence.evaluate(el => el.scrollWidth <= el.clientWidth)).toBeTruthy();
  await sequence.locator(".captureTile").nth(2).click();
  await expect(page.locator(".fullscreenImageViewerCounter")).toContainText("3 / 9");
  await page.keyboard.press("ArrowRight");
  await expect(page.locator(".fullscreenImageViewerCounter")).toContainText("4 / 9");
  const counter = page.locator(".fullscreenImageViewerCounter");
  const box = page.locator(".fullscreenImageViewerImageBox");
  const gesture = async (startX, endX, endY = 90) => {
    await box.evaluate((element, { startX, endX, endY }) => {
      const touch = (name, x, y) => {
        const point = { identifier: 1, clientX: x, clientY: y };
        const event = new Event(name, { bubbles: true });
        Object.assign(event, { touches: name === "touchstart" ? [point] : [], changedTouches: [point] });
        element.dispatchEvent(event);
      };
      touch("touchstart", startX, 90);
      touch("touchend", endX, endY);
    }, { startX, endX, endY });
  };
  await gesture(190, 90);
  await expect(counter).toContainText("5 / 9");
  await gesture(90, 190, 205);
  await expect(counter).toContainText("5 / 9");
  await gesture(90, 190);
  await expect(counter).toContainText("4 / 9");
  await page.locator(".fullscreenImageViewerNav.isPrev").click();
  await expect(counter).toContainText("3 / 9");
  await page.keyboard.press("Escape");
  await sequence.getByRole("button", { name: "Abrir notificação" }).first().click();
  await expect(page.locator("output")).toHaveText("n1");
  await expect(sequence).toBeHidden();
});

test("gallery recovers from empty filters and denied access without stale data", async ({ page }) => {
  let denied = true;
  await prepare(page, (route, params) => {
    if (denied) return route.fulfill({ status: 403, json: { detail: "forbidden" } });
    const size = params.has("linked_only") ? 0 : 8;
    return route.fulfill({ json: { ...response(0, size, size), matched_notifications: params.has("match_notifications") } });
  });
  await expect(page.getByRole("alert")).toContainText("Você não tem acesso");
  denied = false;
  await page.getByText("Tentar novamente", { exact: true }).click();
  await expect(page.locator(".captureTile").first()).toBeVisible();
  await page.getByRole("button", { name: "Com aviso", exact: true }).click();
  await expect(page.locator(".captureTile")).toHaveCount(0);
  await page.getByRole("button", { name: "Limpar filtros" }).click();
  await expect(page.locator(".captureTile").first()).toBeVisible();
});

test("refresh preserves a reader's position across pages and views", async ({ page }) => {
  await page.clock.install();
  let total = 180;
  await prepare(page, (route, params) => {
    const data = response(Number(params.get("cursor")), 60, total);
    if (params.get("mode") === "groups") {
      data.groups = [{ id: sequenceId, count: 9, markers: data.markers.slice(0, 4) }];
      data.markers = [];
      data.next_cursor = null;
    }
    return route.fulfill({ json: data });
  });
  const scroller = page.locator(".captureScroller");
  const position = () => scroller.evaluate(node => node.scrollTop);
  await scroller.evaluate(node => node.scrollTop = node.scrollHeight);
  const next = page.locator('.capturePosition[aria-posinset="61"]');
  await expect(next).toHaveCount(1);
  const top = await position();
  expect(top).toBeGreaterThan(0);
  await page.getByText("Timeline", { exact: true }).click();
  await expect(page.locator(".captureStory")).toHaveCount(1);
  await page.getByText("Gallery", { exact: true }).click();
  await expect(next).toHaveCount(1);
  await expect.poll(position).toBe(top);
  const anchor = await next.boundingBox();
  total = 181;
  await page.clock.fastForward(16000);
  const latest = page.getByRole("button", { name: "Ver capturas atualizadas" });
  await expect(latest).toBeVisible();
  await expect(page.locator(".captureTotals")).toHaveText("180 capturas");
  expect(await position()).toBe(top);
  expect((await next.boundingBox()).y).toBe(anchor.y);
  await latest.click();
  await expect(page.locator(".captureTotals")).toHaveText("181 capturas");
  expect(await position()).toBe(0);
});

test("camera origin can be inferred only after the explicit opt-in", async ({ page }) => {
  await page.setViewportSize({ width: 390, height: 768 });
  const calls = [];
  await prepare(page, (route, params) => {
    const data = response(0, 1, 1);
    const inferred = params.has("include_inferred");
    calls.push([params.get("mode"), inferred, params.get("camera_id")]);
    if (inferred) data.markers[0].camera_inferred = true;
    else Object.assign(data.markers[0], { camera_id: null, camera_name: null });
    if (params.get("mode") === "cameras") {
      data.groups = [{ id: "source", count: 1, markers: data.markers }];
      data.markers = [];
    }
    return route.fulfill({ json: data });
  });
  await expect(page.locator(".captureCaption")).toContainText("Sem câmera");
  await page.getByRole("button", { name: "Filtros", exact: true }).click();
  await expect(page.getByRole("dialog")).toContainText("Nenhuma câmera encontrada neste período.");
  await page.getByRole("checkbox").check();
  await page.getByRole("radio", { name: "Entrada da garagem" }).check();
  await page.getByRole("button", { name: "Aplicar filtros" }).click();
  await expect(page.locator(".captureCaption")).toContainText("Inferida");
  await expect(page.locator(".captureTile")).toHaveAccessibleName(/Inferida pelo fluxo atual/);
  expect(calls).toEqual([["items", false, null], ["cameras", false, null], ["cameras", true, null], ["items", true, "entry"]]);
  await page.getByRole("button", { name: "Filtros", exact: true }).click();
  await page.getByRole("checkbox").uncheck();
  await expect(page.getByRole("alert")).toContainText("A câmera selecionada não tem capturas");
  await expect(page.getByRole("button", { name: "Aplicar filtros" })).toBeDisabled();
  await page.getByRole("checkbox").check();
  await expect(page.getByRole("radio", { name: "Entrada da garagem" })).toBeChecked();
});

test("camera selection survives inference in either order and options scroll above the action", async ({ page }) => {
  await page.setViewportSize({ width: 320, height: 584 });
  const queries = [];
  await prepare(page, (route, params) => {
    const data = response(0, 1, 1);
    if (params.get("mode") === "cameras") {
      data.groups = Array.from({ length: 20 }, (_, i) => ({
        id: String(i), count: 1, markers: [{ ...marker(i), camera_id: "cam" + i, camera_name: "Câmera " + i }],
      }));
      data.markers = [];
    } else queries.push(Object.fromEntries(params));
    return route.fulfill({ json: data });
  });
  const filters = page.getByRole("button", { name: "Filtros", exact: true });
  const camera = page.getByRole("radio", { name: "Câmera 8", exact: true });
  const apply = page.getByRole("button", { name: "Aplicar filtros" });
  await filters.click();
  await camera.check();
  await page.getByRole("checkbox").check();
  await expect(camera).toBeChecked();
  const scroll = page.locator(".captureDialogScroll");
  await scroll.evaluate(el => el.scrollTop = el.scrollHeight);
  const last = await page.getByText("Câmera 19", { exact: true }).boundingBox();
  expect(last.y + last.height).toBeLessThan((await apply.boundingBox()).y);
  await apply.click();
  await expect.poll(() => queries.at(-1)).toMatchObject({ camera_id: "cam8", include_inferred: "true" });
  await filters.click();
  await page.getByRole("radio", { name: "Todas as câmeras" }).check();
  await page.getByRole("checkbox").uncheck();
  await apply.click();
  await expect.poll(() => queries.length).toBe(3);
  await filters.click();
  await page.getByRole("checkbox").check();
  await camera.check();
  await apply.click();
  await expect.poll(() => queries.at(-1)).toEqual(queries[1]);
});

test("gallery bell selects directly and viewer keeps detail, focus and navigation in sync", async ({ page }) => {
  await page.setViewportSize({ width: 320, height: 584 });
  const requests = [];
  await prepare(page, (route, params) => {
    const offset = Number(params.get("cursor"));
    requests.push(offset);
    const data = response(offset, 6, 18);
    data.markers = data.markers.map((item, i) => ({ ...item, notification_id: "notice-" + (offset + i) }));
    return route.fulfill({ json: data });
  });
  await page.locator(".captureNotice").first().click();
  await expect(page.locator("output")).toHaveText("notice-0");
  await expect(page.getByRole("dialog")).toHaveCount(0);
  await page.locator(".captureTile").first().click();
  const open = page.getByRole("dialog").getByRole("button", { name: "Abrir notificação" });
  await expect(open).toBeInViewport({ ratio: 1 });
  const expand = page.getByRole("button", { name: "Ampliar imagem" });
  const counter = page.locator(".fullscreenImageViewerCounter");
  const detailImage = await expand.boundingBox();
  await expand.click();
  await expect(counter).toHaveText("1 / 18");
  const expandedImage = await page.locator(".fullscreenImageViewerImageBox").boundingBox();
  expect(expandedImage.width).toBeGreaterThan(detailImage.width);
  await expect(page.locator(".fullscreenImageViewerNav.isPrev")).toBeDisabled();
  await page.keyboard.press("ArrowLeft");
  await expect(counter).toHaveText("1 / 18");
  expect(requests).toEqual([0]);
  const next = page.locator(".fullscreenImageViewerNav.isNext");
  const bounds = await next.boundingBox();
  expect(bounds.y).toBeGreaterThanOrEqual(expandedImage.y + expandedImage.height);
  await next.hover();
  expect(await next.boundingBox()).toEqual(bounds);
  await page.mouse.down();
  expect(await next.boundingBox()).toEqual(bounds);
  await page.mouse.up();
  await expect(counter).toHaveText("2 / 18");
  await expect(page.locator(".fullscreenImageViewerImageBox")).toContainText("Imagem indisponível");
  for (let index = 3; index <= 9; ++index) {
    await next.click();
    await expect(counter).toHaveText(index + " / 18");
  }
  await expect.poll(() => requests).toEqual([0, 6, 12]);
  await page.keyboard.press("Escape");
  await expect(page.locator(".captureLarge img")).toHaveAttribute("src", /%238\.jpg$/);
  await page.setViewportSize({ width: 844, height: 390 });
  await expect(page.locator(".captureFacts dd").last()).toBeInViewport({ ratio: 1 });
  await expect(open).toBeInViewport({ ratio: 1 });
  await page.setViewportSize({ width: 320, height: 584 });
  await page.keyboard.press("Escape");
  const lastViewed = page.locator('.capturePosition[aria-posinset="9"] .captureTile');
  await expect(lastViewed).toBeFocused();
  await expect(lastViewed).toBeInViewport();
  await lastViewed.click();
  await expand.click();
  await next.click();
  await page.keyboard.press("Escape");
  await open.click();
  await expect(page.locator("output")).toHaveText("notice-9");
});

test("a failed next page can be retried without leaving the viewer or wrapping the sequence", async ({ page }) => {
  let attempts = 0;
  await prepare(page, (route, params) => {
    const offset = Number(params.get("cursor"));
    if (offset && ++attempts === 1) return route.fulfill({ status: 503, json: {} });
    return route.fulfill({ json: response(offset, 2, 4) });
  });
  await page.locator(".captureTile").first().click();
  await page.getByRole("button", { name: "Ampliar imagem" }).click();
  const next = page.locator(".fullscreenImageViewerNav.isNext");
  const counter = page.locator(".fullscreenImageViewerCounter");
  await next.click();
  await expect(counter).toHaveText("2 / 4");
  await expect(next).toBeDisabled();
  await page.locator(".fullscreenImageViewerFooter").getByRole("button", { name: "Tentar novamente" }).click();
  await next.click();
  await expect(counter).toHaveText("3 / 4");
  await next.click();
  await expect(counter).toHaveText("4 / 4");
  await expect(next).toBeDisabled();
  await page.keyboard.press("ArrowRight");
  await expect(counter).toHaveText("4 / 4");
  expect(attempts).toBe(2);
});

test("activity without a flow capture offers the authorized sequence in gallery and timeline", async ({ page }) => {
  await prepare(page, route => route.fulfill({ json: response(0, 0, 0) }));
  await page.getByText("Activity", { exact: true }).click();
  const shortcut = page.getByRole("button", { name: "Ver imagens da ocorrência" });
  await shortcut.click();
  await expect(page.locator("output")).toHaveText("activity");
  await page.getByText("Timeline", { exact: true }).click();
  await expect(shortcut).toBeVisible();
  await page.getByText("Focus B", { exact: true }).click();
  await expect(shortcut).toHaveCount(0);
});

test("metric focus stays on the last expanded capture when the viewer closes", async ({ page }) => {
  await prepare(page, route => route.fulfill({ json: response(0, 9, 9) }));
  const output = page.locator("output");
  await expect(output).toHaveAttribute("data-focus", "1810/false");
  await page.locator(".captureTile").nth(2).click();
  await page.getByRole("button", { name: "Ampliar imagem" }).click();
  await expect(output).toHaveAttribute("data-focus", "1808/true");
  await page.keyboard.press("ArrowRight");
  await expect(output).toHaveAttribute("data-focus", "1807/true");
  await page.keyboard.press("Escape");
  await expect(page.locator(".fullscreenImageViewerCounter")).toBeHidden();
  await expect(output).toHaveAttribute("data-focus", "1807/true");
});

function selectedResponse(params) {
  const id = params.get("notification_id");
  const size = id === "n2" ? 0 : 2;
  const data = response(0, size, size);
  data.group_count = size ? 1 : 0;
  data.markers = data.markers.map(item => ({
    ...item, notification_id: id, camera_name: "Quintal", camera_id: "back",
    ts: params.has("created_after") ? item.ts : item.ts - 1000,
  }));
  if (params.get("mode") !== "items") {
    data.groups = size ? [{ id: sequenceId, count: size, markers: data.markers }] : [];
    data.markers = [];
  }
  return data;
}

test("notification focus ignores previous filters, restores reading, and distinguishes missing media", async ({ page }) => {
  const queries = [];
  await prepare(page, (route, params) => {
    queries.push(Object.fromEntries(params));
    if (params.has("notification_id")) return route.fulfill({ json: selectedResponse(params) });
    const data = response(0, 60, 60);
    if (params.has("match_notifications")) data.matched_notifications = true;
    if (params.get("mode") === "cameras") {
      data.groups = [{ id: sequenceId, count: 60, markers: data.markers.slice(0, 4) }];
      data.markers = [];
    }
    return route.fulfill({ json: data });
  });
  await page.getByText("Com aviso", { exact: true }).click();
  await page.getByText("Filtros", { exact: true }).click();
  await page.getByRole("radio", { name: "Entrada da garagem" }).check();
  await page.getByText("Aplicar filtros", { exact: true }).click();
  const scroller = page.locator(".captureScroller");
  await scroller.evaluate(element => element.scrollTop = 630);
  await expect(page.locator(".capturePosition").first()).not.toHaveAttribute("aria-posinset", "1");
  const original = queries.at(-1);
  expect(original).toMatchObject({ linked_only: "true", camera_id: "entry", match_notifications: "true", priority: "high" });
  await expect(page.locator(".captureTotals")).toContainText("Filtros do sino aplicados");
  expect(queries[0]).not.toHaveProperty("match_notifications");
  await page.getByText("Focus A").click();
  await expect(page.locator(".captureTile")).toHaveCount(2);
  await expect(page.locator(".captureTile").first()).toContainText("Quintal");
  expect(queries.at(-1)).toEqual({ notification_id: "n1", mode: "items", limit: "60" });
  await expect(page.locator(".captureToolbar")).toContainText("Notificação selecionada · 2 capturas");
  await expect(page.locator(".captureToolbar button")).toHaveCount(0);
  await page.getByText("Focus B").click();
  await expect(page.getByRole("status").filter({ hasText: "Esta notificação não tem capturas disponíveis." })).toBeVisible();
  await expect(page.locator(".captureTile")).toHaveCount(0);
  await expect(page.getByText("Experimente outro período.")).toHaveCount(0);
  expect(queries.at(-1).notification_id).toBe("n2");
  await page.getByText("Clear", { exact: true }).click();
  await expect(page.getByText("Com aviso", { exact: true })).toHaveAttribute("aria-pressed", "true");
  await expect.poll(() => scroller.evaluate(element => element.scrollTop)).toBe(630);
  expect(queries.at(-1)).toEqual(original);
});

test("timeline sequence, metric interval and live camera isolate the selected notification", async ({ page }) => {
  await page.setViewportSize({ width: 390, height: 760 });
  const queries = [];
  await prepare(page, (route, params) => {
    queries.push(Object.fromEntries(params));
    const data = params.has("notification_id") ? selectedResponse(params) : response(0, 1, 1);
    return route.fulfill({ json: data });
  });
  await page.getByText("Focus A").click();
  await page.getByText("Timeline", { exact: true }).click();
  await expect(page.locator(".captureStory")).toContainText("2 capturas");
  expect(queries.at(-1)).toEqual({ notification_id: "n1", mode: "groups", limit: "32" });
  await page.locator(".captureTile.isGroup").click();
  await expect(page.getByRole("dialog").locator(".captureTile")).toHaveCount(2);
  expect(queries.at(-1)).toEqual({ notification_id: "n1", mode: "items", limit: "60", group_id: sequenceId });
  await page.keyboard.press("Escape");
  await page.getByText("Metric bin").click();
  await expect(page.locator(".captureTile")).toHaveCount(2);
  expect(queries.at(-1)).toEqual({ notification_id: "n1", mode: "items", limit: "60",
    created_after: "1000", created_before: "1900", pipeline_name: "Entrada norte" });
  await page.getByText("Focus B").click();
  await expect(page.getByText("Nenhuma captura desta notificação no trecho selecionado.")).toBeVisible();
  await page.getByText("Live", { exact: true }).click();
  const button = page.locator(".liveCapturesButton");
  await expect(button).toContainText("0");
  await page.getByText("Focus A").click();
  await expect(button).toContainText("2");
  expect(queries.at(-1)).toEqual({ notification_id: "n1", mode: "cameras", limit: "1" });
  await button.click();
  await expect(page.getByRole("dialog")).toContainText("2 capturas");
  expect(queries.at(-1)).toEqual({ notification_id: "n1", mode: "groups", limit: "32" });
  await page.keyboard.press("Escape");
  await page.getByText("Clear", { exact: true }).click();
  await expect(button).toContainText("1");
  expect(queries.at(-1)).toMatchObject({ camera_id: "other", created_after: "1000", created_before: "1900" });
  expect(queries.at(-1)).not.toHaveProperty("notification_id");
});

test("a server ignoring the selected notification cannot display unrelated media", async ({ page }) => {
  await prepare(page, route => route.fulfill({ json: response(0, 1, 1) }));
  await expect(page.locator(".captureTile")).toHaveCount(1);
  await page.getByText("Focus B").click();
  await expect(page.getByRole("alert")).toContainText("Não foi possível carregar as capturas.");
  await expect(page.locator(".captureTile")).toHaveCount(0);
});

test("a server ignoring the bell filters cannot display unrelated captures", async ({ page }) => {
  await prepare(page, route => route.fulfill({ json: response(0, 1, 1) }));
  await expect(page.locator(".captureTile")).toHaveCount(1);
  await page.getByText("Com aviso", { exact: true }).click();
  await expect(page.getByRole("alert")).toBeVisible();
  await expect(page.locator(".captureTile")).toHaveCount(0);
  await expect(page.locator(".captureTotals")).not.toContainText("Filtros do sino aplicados");
});

test("a visibility refresh cannot drop the viewer's request for page two", async ({ page }) => {
  let release;
  const pending = new Promise(resolve => { release = resolve; });
  const requests = [];
  await prepare(page, async (route, query) => {
    const start = Number(query.get("cursor"));
    requests.push(start);
    if (requests.length === 2) await pending;
    return route.fulfill({ json: response(start, 60, 120) });
  });
  await page.locator(".captureTile").first().click();
  await page.locator(".captureLarge").click();
  const counter = page.locator(".fullscreenImageViewerCounter");
  for (let index = 1; index < 56; ++index) await page.keyboard.press("ArrowRight");
  await expect(counter).toHaveText("56 / 120");
  await page.evaluate(() => document.dispatchEvent(new Event("visibilitychange")));
  await expect.poll(() => requests).toEqual([0, 0]);
  for (let index = 56; index < 60; ++index) await page.keyboard.press("ArrowRight");
  release();
  await expect(counter).toHaveText("60 / 120");
  await expect(page.locator(".fullscreenImageViewerNav.isNext")).toBeEnabled();
  await page.keyboard.press("ArrowRight");
  await expect(counter).toHaveText("61 / 120");
  expect(requests).toEqual([0, 0, 60]);
});

test("restoring and resuming a gallery revalidates links on the visible second page", async ({ page }) => {
  let link;
  await prepare(page, (route, query) => {
    const start = Number(query.get("cursor"));
    const data = response(start, 60, 120);
    if (start === 60) data.markers[0].notification_id = link ?? null;
    if (query.get("mode") === "groups") {
      data.groups = [{ id: sequenceId, count: 120, markers: data.markers.slice(0, 4) }];
      data.markers = [];
      data.next_cursor = null;
    }
    return route.fulfill({ json: data });
  });
  const scroller = page.locator(".captureScroller");
  await scroller.evaluate(node => node.scrollTop = node.scrollHeight);
  const tile = page.locator('.capturePosition[aria-posinset="61"]');
  await expect(tile).toHaveCount(1);
  await expect(tile.locator(".captureNotice")).toHaveCount(0);
  const position = await scroller.evaluate(node => node.scrollTop);
  await page.getByText("Timeline", { exact: true }).click();
  await expect(page.locator(".captureStory")).toBeVisible();
  link = "late";
  await page.getByText("Gallery", { exact: true }).click();
  await expect(tile.locator(".captureNotice")).toBeVisible();
  await expect.poll(() => scroller.evaluate(node => node.scrollTop)).toBe(position);
  link = null;
  await page.evaluate(() => document.dispatchEvent(new Event("visibilitychange")));
  await expect(tile.locator(".captureNotice")).toHaveCount(0);
  await expect(tile).toHaveCount(1);
  expect(await scroller.evaluate(node => node.scrollTop)).toBe(position);
});

test("partial history at zero still offers the authorized alert", async ({ page }) => {
  await prepare(page, (route, params) => route.fulfill({ json: params.has("notification_id")
    ? { ...selectedResponse(params), partial: true } : response(0, 1, 1) }));
  await page.getByText("Focus B").click();
  for (const mode of ["Gallery", "Timeline"]) {
    await page.getByText(mode, { exact: true }).click();
    await expect(page.locator(".captureBrowser")).toContainText(/histórico de capturas.*incompleto/i);
    await expect(page.locator(".captureBrowser")).not.toContainText(/não tem capturas|0 capturas/);
    await page.getByRole("button", { name: "Abrir notificação", exact: true }).click();
    await expect(page.locator("output")).toHaveText("n2");
  }
  for (const [mode, selector] of [["Live", ".liveCapturesButton"], ["Spatial", ".spatialActivityButton"]]) {
    await page.getByText(mode, { exact: true }).click();
    const trigger = page.locator(selector);
    await expect(trigger).toHaveAccessibleName(/histórico de capturas.*incompleto/i);
    await trigger.click();
    const dialog = page.getByRole("dialog");
    await expect(dialog).toContainText(/histórico de capturas.*incompleto/i);
    await expect(dialog).not.toContainText(/não tem capturas|0 capturas|Nenhuma captura/);
    await dialog.getByRole("button", { name: "Abrir notificação", exact: true }).click();
    await expect(dialog).toHaveCount(0);
  }
});

test("tab leaves a virtual gallery and arrows move among captures and groups", async ({ page, browserName }) => {
  await prepare(page, (route, params) => {
    const data = response(0, 60, 60);
    if (params.get("mode") === "groups") {
      data.groups = data.markers.map((item, index) => ({ id: sequenceId + index, count: 1, markers: [item] }));
      data.markers = [];
      data.group_count = 60;
    }
    return route.fulfill({ json: data });
  });
  const tab = browserName === "webkit" ? "Alt+Tab" : "Tab";
  const first = page.locator('.capturePosition[aria-posinset="1"] .captureTile');
  const second = page.locator('.capturePosition[aria-posinset="2"] .captureTile');
  const notice = page.locator('.capturePosition[aria-posinset="2"] .captureNotice');
  await first.press("ArrowRight");
  await expect(second).toBeFocused();
  await page.keyboard.press(tab);
  await expect(notice).toBeFocused();
  await expect(notice).toHaveAccessibleName(/Abrir notificação.*Entrada da garagem.*\d\d:\d\d:\d\d/);
  await page.keyboard.press(tab);
  await expect(page.locator(".captureShelf :focus")).toHaveCount(0);
  await page.getByText("Timeline", { exact: true }).click();
  await first.press("ArrowDown");
  await expect(second).toBeFocused();
  await page.keyboard.press("Enter");
  await expect(page.getByRole("dialog")).toBeVisible();
  await page.keyboard.press("Escape");
  await expect(second).toBeFocused();
  await page.keyboard.press("End");
  await expect(page.locator('.capturePosition[aria-posinset="60"] .captureTile')).toBeFocused();
  await page.keyboard.press("Home");
  await expect(first).toBeFocused();
});

test("rotation keeps the same photo in the visible part of a long gallery", async ({ page }) => {
  await page.setViewportSize({ width: 390, height: 723 });
  await prepare(page, (route, params) => route.fulfill({ json: response(Number(params.get("cursor")), 60, 180) }));
  const scroller = page.locator(".captureScroller");
  await scroller.evaluate(node => node.scrollTop = 3270);
  const firstVisible = () => scroller.evaluate(element => {
    const { top, bottom } = element.getBoundingClientRect();
    return Array.from(element.querySelectorAll(".capturePosition")).filter(tile => {
      const rect = tile.getBoundingClientRect();
      return rect.bottom >= top + 40 && rect.top < bottom;
    }).map(tile => tile.getAttribute("aria-posinset"));
  });
  await expect.poll(async () => Number((await firstVisible())[0])).toBeGreaterThan(15);
  const original = (await firstVisible())[0];
  await page.setViewportSize({ width: 844, height: 329 });
  await expect.poll(async () => scroller.evaluate(node => node.clientWidth)).toBeGreaterThan(600);
  await expect.poll(firstVisible).toContain(original);
  await page.setViewportSize({ width: 390, height: 723 });
  await expect.poll(() => scroller.evaluate(node => node.scrollTop)).toBe(3270);
});

test("clearing an alert returns keyboard focus to its original tile even after an insert", async ({ page }) => {
  let inserted = false;
  await prepare(page, (route, params) => {
    if (params.has("notification_id")) return route.fulfill({ json: selectedResponse(params) });
    const data = response(0, 9, 9);
    if (inserted) {
      data.markers.unshift(marker(-1));
      data.total++;
    }
    return route.fulfill({ json: data });
  });
  await page.getByText("Follow link").click();
  await page.locator('.capturePosition[aria-posinset="3"] .captureNotice').press("Enter");
  await expect(page.locator(".captureTotals")).toContainText("Notificação selecionada");
  inserted = true;
  await page.getByText("Clear", { exact: true }).click();
  const origin = page.locator('.capturePosition[aria-posinset="4"] .captureTile');
  await expect(origin).toBeFocused();
  await expect(origin).toBeInViewport();
});

test("refresh keeps the visible photo after an insert and revocation clears a restored second page", async ({ page }) => {
  let inserted = false, denySecondPage = false;
  await prepare(page, (route, params) => {
    const start = Number(params.get("cursor"));
    if (start && denySecondPage) return route.fulfill({ status: 403, json: {} });
    const count = 120 + Number(inserted);
    const data = response(start, Math.min(60, count - start), count);
    if (inserted) data.markers = data.markers.map((_, index) => marker(start + index - 1));
    if (params.has("match_notifications")) data.matched_notifications = true;
    return route.fulfill({ json: data });
  });
  await page.getByText("Metric bin").click();
  const scroller = page.locator(".captureScroller");
  await scroller.evaluate(element => element.scrollTop = element.scrollHeight);
  const item = page.locator('.capturePosition[aria-posinset="61"]');
  await expect(item).toBeVisible();
  await scroller.evaluate(element => element.scrollTop += 480);
  const firstPhoto = () => scroller.evaluate(element => {
    const { top, bottom } = element.getBoundingClientRect();
    return Array.from(element.querySelectorAll(".capturePosition")).filter(tile => {
      const rect = tile.getBoundingClientRect();
      return rect.bottom >= top + 40 && rect.top < bottom;
    }).map(tile => tile.querySelector(".captureTile").getAttribute("aria-label"));
  });
  await expect.poll(async () => (await firstPhoto()).length).toBeGreaterThan(0);
  const anchor = (await firstPhoto())[0];
  inserted = true;
  await page.getByText("Refresh", { exact: true }).click();
  await expect(page.locator(".capturePosition").first()).toHaveAttribute("aria-setsize", "121");
  await expect.poll(firstPhoto).toContain(anchor);
  denySecondPage = true;
  await page.evaluate(() => document.dispatchEvent(new Event("visibilitychange")));
  await expect(page.getByRole("alert")).toContainText("Você não tem acesso");
  await expect(page.locator(".captureTile")).toHaveCount(0);
});

test("panoramas and portraits keep the full frame and controls stay off photos across layouts", async ({ page }) => {
  await page.setViewportSize({ width: 390, height: 820 });
  const sizes = [[1182, 236], [90, 440], [84, 252], [0, 0], [320, 240]];
  await prepare(page, (route, params) => {
    const data = response(0, 60, 60);
    data.matched_notifications = params.has("match_notifications");
    data.markers.forEach((item, i) => {
      [item.image_width, item.image_height] = sizes[i % sizes.length];
      // Use a long code to exercise the caption in a narrow tile.
      item.event_code = "group-1234567890";
    });
    if (params.get("mode") === "groups") {
      data.groups = data.markers.map((item, index) => ({
        id: sequenceId + index, count: 4, markers: [item, ...data.markers.slice(3, 6)],
      }));
      data.markers = [];
      data.group_count = data.groups.length;
    }
    return route.fulfill({ json: data });
  }, sizes);
  const shelf = page.locator(".captureShelf");
  const first = shelf.locator(".captureFrame").first();
  const third = shelf.locator(".captureFrame").nth(2);
  await expect(first).toBeVisible();
  expect((await first.boundingBox()).width).toBeGreaterThan(1.9 * (await third.boundingBox()).width);
  expect((await third.boundingBox()).height).toBeGreaterThan((await third.boundingBox()).width);
  const checkFrames = async () => {
    await expect.poll(() => shelf.locator("img").evaluateAll(images =>
      images.length > 0 && images.every(image => image.naturalWidth > 0))).toBe(true);
    await expect(shelf.locator("img").first()).toHaveCSS("object-fit", "contain");
    const problems = await shelf.locator(".capturePosition").evaluateAll(cards => cards.flatMap(card => {
      const failures = [];
      const box = card.getBoundingClientRect();
      for (const image of card.querySelectorAll("img")) {
        const frame = image.getBoundingClientRect();
        if (!frame.height || !frame.width || getComputedStyle(image).objectFit !== "contain" ||
            frame.left < box.left - 1 || frame.right > box.right + 1 || frame.top < box.top - 1 || frame.bottom > box.bottom + 1) {
          failures.push("frame outside tile");
        }
        for (const label of card.querySelectorAll(".captureNotice, .captureEventBadge, time")) {
          const rect = label.getBoundingClientRect();
          if (rect.left < frame.right && rect.right > frame.left && rect.top < frame.bottom && rect.bottom > frame.top)
            failures.push("covered by " + label.className);
        }
      }
      return failures;
    }));
    expect(problems).toEqual([]);
  };
  await checkFrames();
  for (const mode of ["Timeline", "Metric bin"]) {
    await page.getByText(mode, { exact: true }).click();
    await expect(shelf.locator(mode === "Timeline" ? ".isStacked" : ".captureCaption").first()).toBeVisible();
    await checkFrames();
    await page.setViewportSize({ width: 320, height: 600 });
    await expect.poll(() => shelf.evaluate(el => {
      const photo = el.querySelector(".captureFrame").getBoundingClientRect();
      const bounds = el.getBoundingClientRect();
      return bounds.width <= 320 && photo.left >= bounds.left && photo.right <= bounds.right;
    })).toBe(true);
    await checkFrames();
  }
});
