const { test, expect } = require("@playwright/test");
const { compositionFixture, deferred } = require("./fixtures/composition");

const id = "light.fixture";
function reading(state, sequence, generation = 1, valid = 1500, status = "current") {
  return {
    entity_id: id, state, toposync: {
      generation, sequence, age_ms: 0, valid_for_ms: valid, status, reason: status === "current" ? null : status,
    },
  };
}

for (const locale of ["pt-BR", "en"]) {
  test(`live light expires without restoring the composition, then recovers in ${locale}`, async ({ page }) => {
    const { composition, writes, unexpectedWrites } = await compositionFixture(page, { locale });
    composition.elements = [{
      id: "lamp", type: "com.toposync.home_assistant.item", name: "Lamp",
      position: { x: 0, y: 0, z: 0 }, rotation: { x: 0, y: 0, z: 0 },
      props: { server_id: "local", items: [{ kind: "entity", domain: "light", id }],
        primary_entity_id: id, primary_state: "on", special_view: "lamp", lamp_intensity: 2 },
    }];
    await page.route("**/api/extensions", route => route.continue());
    await page.route("**/api/files/exists?**", route => route.fulfill({ json: { exists: true } }));
    const image = "data:image/svg+xml,%3Csvg xmlns='http://www.w3.org/2000/svg' width='100' height='100'/%3E";
    await page.route("**/files/render2d/*_manifest.json", route => route.fulfill({ json: {
      version: 9, compositionId: composition.id, widthPx: 100, heightPx: 100, bounds: { minX: -5, maxX: 5, minZ: -5, maxZ: 5 },
      base: { url: image }, overlays: [{ elementId: "lamp", kind: "lamp", url: image }],
    } }));
    let response = null;
    await page.route("**/api/home_assistant/local/states", route => response
      ? route.fulfill({ json: { [id]: response } }) : route.fulfill({ status: 503, json: {} }));
    await page.addInitScript(() => {
      const original = window.EventSource;
      window.streams = [];
      window.EventSource = class extends EventTarget {
        constructor(url) {
          super();
          if (!url.includes("home_assistant/")) return new original(url);
          this.url = url;
          window.streams.push(this);
        }
        close() { this.closed = true; }
      };
    });
    await page.goto("/");
    const marker = page.locator(".main2dHomeAssistantMarker");
    const overlay = page.locator(".main2dOverlay");
    await expect(marker).toHaveClass(/isUnknown/);
    await expect(overlay).toHaveCSS("opacity", "0");
    await expect.poll(() => page.evaluate(() => window.streams.length)).toBe(1);
    await marker.dblclick();
    const button = page.getByRole("button", { name: locale === "en" ? "Toggle" : "Alternar", exact: true });
    await expect(button).toBeDisabled();
    const push = (state, index = 0, snapshot = false) => page.evaluate(({ state, index, snapshot }) => {
      const key = state.entity_id;
      const data = snapshot ? { [key]: state } : { entity_id: key, state };
      window.streams[index].dispatchEvent(new MessageEvent(snapshot ? "snapshot" : "state_changed", { data: JSON.stringify(data) }));
    }, { state, index, snapshot });
    await push(reading("on", 4));
    await expect(overlay).toHaveCSS("opacity", "1");
    await expect(button).toBeEnabled();
    await expect(marker).toHaveClass(/isUnknown/);
    await expect(overlay).toHaveCSS("opacity", "0");
    await expect(button).toBeDisabled();
    await expect(page.getByText(locale === "en" ? /Last reading/ : /Última leitura/)).toBeVisible();
    await push(reading("on", 4));
    await push(reading("on", 3));
    await expect(button).toBeDisabled();
    await push(reading("unavailable", 5, 1, 0, "removed"));
    await expect(page.getByText(locale === "en" ? /Entity removed/ : /Entidade removida/)).toBeVisible();
    await page.evaluate(() => window.streams[0].onerror());
    await expect.poll(() => page.evaluate(() => window.streams.length)).toBe(2);
    await push(reading("off", 1, 2), 1, true);
    await expect(marker).toHaveClass(/isOff/);
    await push(reading("on", 99, 3));
    response = reading("on", 100, 1);
    await expect(page.getByText(locale === "en" ? /• Off/ : /• Desligado/)).toBeVisible();
    await expect(overlay).toHaveCSS("opacity", "0");
    response = reading("on", 2, 2);
    await expect(overlay).toHaveCSS("opacity", "1");
    await expect(button).toBeEnabled();
    expect(writes).toEqual([]);
    expect(unexpectedWrites).toEqual([]);
  });
}

test("speech keeps selections and draft through speaker expiry and recovery", async ({ page }) => {
  const { installPipelineEditorFixture, openPipelineEditor } = require("./fixtures/pipeline-editor");
  const fixture = await installPipelineEditorFixture(page);
  await page.route("**/api/extensions", route => route.continue());
  await page.route("**/api/pipelines/operators", route => route.fulfill({ json: {
    operators: ["camera.source", "home_assistant.speak"].map(id => ({
      id, description: id, defaults: {}, config_schema: {}, capabilities: [], share_strategy: "never",
      inputs: id === "camera.source" ? [] : [{ name: "in", type: "frame" }], outputs: [{ name: "out", type: "frame" }],
    })),
  } }));
  const voice = "tts.local", speaker = "media_player.local";
  fixture.pipeline.graph.nodes[1] = { id: "store", operator: "home_assistant.speak", config: {
    server_id: "local", tts_entity_id: voice, media_player_entity_id: speaker, enabled: false, message: "Welcome",
  } };
  let sequence = 0, available = true;
  await page.route("**/api/home_assistant/**", route => {
    const path = new URL(route.request().url()).pathname;
    if (path.endsWith("/servers")) return route.fulfill({ json: [{ id: "local", name: "Fixture" }] });
    if (path.endsWith("/registry")) return route.fulfill({ json: { entities: [{ entity_id: voice }, { entity_id: speaker }] } });
    if (path.endsWith("/services")) return route.fulfill({ json: [{ service: "speak" }] });
    if (path.endsWith("/stream")) return route.fulfill({ status: 204 });
    if (!available) return route.fulfill({ status: 503, json: {} });
    return route.fulfill({ json: {
      [voice]: { ...reading("unknown", ++sequence), entity_id: voice },
      [speaker]: { ...reading("idle", ++sequence), entity_id: speaker, attributes: { supported_features: 512 } },
    } });
  });
  await openPipelineEditor(page);
  await page.locator('.react-flow__node[data-id="store"]').click();
  const enable = page.getByRole("checkbox", { name: /Enable spoken output|Ativar saída falada/ });
  await expect(enable).toBeEnabled();
  const text = page.getByLabel(/Description \(optional\)|Descrição \(opcional\)/);
  await text.fill("Edited locally");
  available = false;
  await expect(enable).toBeDisabled();
  await expect(page.getByLabel(/Speaker|Alto-falante/)).toHaveValue(speaker);
  await expect(text).toHaveValue("Edited locally");
  available = true;
  await expect(enable).toBeEnabled();
  await expect(text).toHaveValue("Edited locally");
  expect(fixture.saves).toEqual([]);
  expect(fixture.unexpected).toEqual([]);
});

test.describe("Home Assistant action on mobile", () => {
  test.use({ viewport: { width: 390, height: 844 }, hasTouch: true });

  async function devices(page, initial) {
    const { composition } = await compositionFixture(page, { renderMode: "vector2d" });
    const states = {};
    const actions = [];
    function update(entity, state) {
      const sequence = (states[entity]?.toposync.sequence ?? 0) + 1;
      states[entity] = { ...reading(state, sequence, 1, 30000), entity_id: entity };
      return states[entity];
    }
    composition.elements = Object.entries(initial).map(([entity, state], index) => {
      update(entity, state);
      return {
        id: entity, type: "com.toposync.home_assistant.item", name: entity,
        position: { x: index * 4 - 2, y: 0, z: 0 }, rotation: { x: 0, y: 0, z: 0 },
        props: { server_id: "local", items: [{ kind: "entity", id: entity }], primary_entity_id: entity },
      };
    });
    await page.route("**/api/extensions", route => route.continue());
    await page.route("**/api/home_assistant/local/stream?**", route => route.fulfill({ status: 204 }));
    await page.route("**/api/home_assistant/local/states", route => route.fulfill({ json: states }));
    const fixture = { actions, update, respond: null };
    await page.route("**/api/events/home_assistant.primary_action_requested", route => {
      const payload = route.request().postDataJSON().payload;
      actions.push(payload);
      return fixture.respond(route, payload.entity_id);
    });
    await page.goto("/");
    return fixture;
  }

  test("two separate touch clicks cannot undo a fast confirmation without a native dblclick", async ({ page }) => {
    const fixture = await devices(page, { [id]: "on" });
    fixture.respond = (route, entity) => route.fulfill({ json: { result: {
      live_state: fixture.update(entity, fixture.actions.length % 2 ? "off" : "on"),
    } } });
    const marker = page.locator(".main2dHomeAssistantMarker");
    await expect(marker).toHaveClass(/isOn/);
    await marker.tap();
    await expect(marker).toHaveClass(/isOff/);
    // WebKit delivers another single click even when Chromium would synthesize a dblclick.
    await marker.dispatchEvent("click", { detail: 1 });
    await expect(page.getByRole("dialog")).toContainText("Off");
    expect(fixture.actions).toHaveLength(1);

    // The first deliberate action in the detail is independent of the marker.
    const button = page.getByRole("button", { name: "Toggle", exact: true });
    await button.tap();
    await expect(marker).toHaveClass(/isOn/);
    await button.dispatchEvent("click", { detail: 1 });
    await page.waitForTimeout(150);
    expect(fixture.actions).toHaveLength(2);
    await button.press("Enter");
    await expect(marker).toHaveClass(/isOff/);
    expect(fixture.actions).toHaveLength(3);
  });

  test("an earlier failure stays on its own device when another detail is open", async ({ page }) => {
    const fixture = await devices(page, { [id]: "on", "light.second": "on" });
    const response = deferred();
    fixture.respond = async route => {
      await response.promise;
      await route.fulfill({ status: 503, json: {} });
    };
    const first = page.locator(`button[title="${id}"]`);
    await expect(first).toHaveClass(/isOn/);
    await first.tap();
    await expect.poll(() => fixture.actions.length).toBe(1);
    await page.locator('button[title="light.second"]').dblclick();
    const detail = page.getByRole("dialog");
    await expect(detail).toContainText("light.second");
    await expect(first.locator(".fa-spinner")).toHaveCount(1);
    response.resolve();
    await expect(first.locator(".fa-spinner")).toHaveCount(0);
    await expect(detail).toContainText("light.second");
    await page.keyboard.press("Escape");
    await first.tap();
    await expect(detail).toContainText(id);
    await expect(detail.getByRole("alert")).toContainText("Could not confirm");
    expect(fixture.actions).toHaveLength(1);
  });

  for (const [entity, start, moving, end] of [
    ["cover.window", "open", "closing", "closed"],
    ["lock.front", "locked", "unlocking", "unlocked"],
  ]) {
    test(`${entity} needs an explicit command and a stable reading before another`, async ({ page }) => {
      const fixture = await devices(page, { [entity]: start });
      fixture.respond = route => route.fulfill({ json: { result: { live_state: fixture.update(entity, moving) } } });
      const marker = page.locator(".main2dHomeAssistantMarker");
      const toggle = page.getByRole("button", { name: "Toggle", exact: true });
      await expect(marker).toHaveAttribute("aria-label", /Details for/);
      await marker.tap();
      await expect(toggle).toBeEnabled();
      expect(fixture.actions).toEqual([]);
      await toggle.tap();
      const detail = page.getByRole("dialog");
      await expect(detail.getByRole("status")).toContainText(new RegExp(moving, "i"));
      await expect(toggle).toBeDisabled();
      await page.keyboard.press("Escape");
      await marker.tap();
      await expect(toggle).toBeDisabled();
      await expect(detail.getByRole("alert")).toHaveCount(0);
      fixture.update(entity, end);
      await expect(toggle).toBeEnabled();
      await expect(detail.getByRole("alert")).toHaveCount(0);
      expect(fixture.actions).toEqual([{ server_id: "local", entity_id: entity, expected_state: start }]);
    });
  }

  test("shortcut and reopened details share one toggle until confirmation", async ({ page }) => {
    const { composition, writes, unexpectedWrites } = await compositionFixture(page, { locale: "pt-BR", renderMode: "vector2d" });
    composition.elements = [{
      id: "lamp", type: "com.toposync.home_assistant.item", name: "Abajur",
      position: { x: 0, y: 0, z: 0 }, rotation: { x: 0, y: 0, z: 0 },
      props: { server_id: "local", items: [{ kind: "entity", id }], primary_entity_id: id },
    }];
    await page.route("**/api/extensions", route => route.continue());
    await page.route("**/api/home_assistant/local/stream?**", route => route.fulfill({ status: 204 }));
    let current = reading("on", 1, 1, 30000);
    await page.route("**/api/home_assistant/local/states", route => route.fulfill({ json: { [id]: current } }));
    const actions = [];
    const finish = deferred();
    await page.route("**/api/events/home_assistant.primary_action_requested", async route => {
      actions.push(route.request().postDataJSON().payload);
      if (actions.length === 1) {
        await new Promise(resolve => setTimeout(resolve, 1600));
        return route.fulfill({ status: 503, json: {} });
      }
      await finish.promise;
      current = reading("off", 3, 1, 30000);
      return route.fulfill({ json: { result: { live_state: current } } });
    });

    await page.goto("/");
    const marker = page.locator(".main2dHomeAssistantMarker");
    const toggle = page.getByRole("button", { name: "Alternar", exact: true });
    const alert = page.getByRole("alert").filter({ hasText: "Não foi possível confirmar o estado" });
    await expect(marker).toHaveClass(/isOn/);
    await marker.tap();
    await page.waitForTimeout(290);
    await marker.tap();
    await expect(alert).toBeVisible();
    await expect(toggle).toBeDisabled();
    await expect(page.getByText(/Aguardando nova leitura/)).toBeVisible();
    expect(actions).toEqual([{ server_id: "local", entity_id: id }]);

    // A newer observation, even with the same value, permits an explicit retry.
    current = reading("on", 2, 1, 30000);
    await expect(toggle).toBeEnabled();
    await toggle.tap();
    await expect(toggle).toHaveAttribute("aria-busy", "true");
    await page.keyboard.press("Escape");
    await expect(toggle).toHaveCount(0);
    await marker.dblclick();
    await expect(toggle).toBeDisabled();
    await expect(page.getByText(/Enviando comando/)).toBeVisible();
    await page.keyboard.press("Escape");
    // A tap started while pending must not become a toggle when the reply arrives.
    await marker.tap();
    finish.resolve();
    await expect(marker).toHaveClass(/isOff/);
    await expect(toggle).toBeEnabled();
    await expect(alert).toHaveCount(0);
    expect(actions).toHaveLength(2);
    expect(writes).toEqual([]);
    expect(unexpectedWrites).toEqual([]);
  });

  test("a denied command remains disabled when the only subscriber reopens", async ({ page }) => {
    const { composition } = await compositionFixture(page, { renderMode: "vector2d" });
    // A device with no primary entity subscribes only while its details are visible.
    composition.elements = [{
      id: "lamp", type: "com.toposync.home_assistant.item", name: "Lamp",
      position: { x: 0, y: 0, z: 0 }, rotation: { x: 0, y: 0, z: 0 },
      props: { server_id: "local", items: [{ kind: "device", id: "fixture" }] },
    }];
    await page.route("**/api/extensions", route => route.continue());
    await page.route("**/api/home_assistant/local/registry", route => route.fulfill({ json: { device_entities: { fixture: [id] } } }));
    await page.route("**/api/home_assistant/local/stream?**", route => route.fulfill({ status: 204 }));
    let sequence = 0;
    await page.route("**/api/home_assistant/local/states", route =>
      route.fulfill({ json: { [id]: reading("on", ++sequence) } }));
    let commands = 0;
    await page.route("**/api/events/home_assistant.primary_action_requested", route => {
      commands++;
      return route.fulfill({ status: 403, json: { detail: "Permission denied" } });
    });

    await page.goto("/");
    const marker = page.locator(".main2dHomeAssistantMarker");
    const toggle = page.getByRole("button", { name: "Toggle", exact: true });
    const denied = page.getByRole("alert").filter({ hasText: "Permission denied" });
    await marker.tap();
    await toggle.tap();
    await expect(denied).toBeVisible();
    await expect(toggle).toBeDisabled();
    await page.keyboard.press("Escape");
    await expect(toggle).toHaveCount(0);
    await marker.tap();
    await expect(page.getByText(/• On/)).toBeVisible();
    await expect(denied).toBeVisible();
    await expect(toggle).toBeDisabled();
    expect(commands).toBe(1);
  });
});
