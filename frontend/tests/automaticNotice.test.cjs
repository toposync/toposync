const { test } = require("node:test");
const assert = require("node:assert/strict");
const fs = require("node:fs");
const path = require("node:path");
const ts = require("typescript");
const { chromium } = require("playwright");

function source(fileName) {
  return ts.transpileModule(fs.readFileSync(path.resolve(__dirname, "../src", fileName), "utf8"), {
    fileName, compilerOptions: { jsx: ts.JsxEmit.React, esModuleInterop: true,
      module: ts.ModuleKind.CommonJS, target: ts.ScriptTarget.ES2022 },
  }).outputText;
}

test("a real notice stays discoverable after the two-minute hint", async context => {
  const browser = await chromium.launch();
  context.after(() => browser.close());
  const page = await browser.newPage();
  await page.clock.install({time: new Date("2026-01-01T12:00:00Z")});
  await page.clock.pauseAt(new Date("2026-01-01T12:00:05Z"));
  await page.setContent('<div id="root"></div>');
  for (const lib of ["react", "react-dom"]) {
    await page.addScriptTag({path: path.join(path.dirname(require.resolve(lib)), "umd", lib + ".development.js")});
  }
  await page.evaluate(([activity, view]) => {
    let record, calls = 0;
    const modules = {
      react: React, "@toposync/plugin-api": { resolveToposyncUrl: value => value },
      "./api": { requestJson: async url => {
        calls++;
        const query = new URL(url, "http://localhost").searchParams;
        if (query.get("objective_id") !== "garden" || query.get("in_app_only") !== "true") throw Error("scope");
        const result = record && record.created_at >= Number(query.get("created_after")) ? [record] : [];
        if (window.hold) await new Promise(resolve => { window.release = () => { window.hold = false; resolve(); }; });
        return { occurrences: result };
      }},
      "../../util/api": { fetchAutomatic: async () => ({captured_at: 5000}) },
      "../../util/i18n": {i18n: {useI18n: () => ({locale:"en", t: key => key})}},
      "./ActivityView": {}, "./activityLabels": { activityDate: () => "", activityState: () => "" },
    };
    function load(code) {
      const exports = {};
      new Function("require", "exports", code)(name => modules[name], exports);
      return exports;
    }
    modules["../../util/activity"] = load(activity);
    const { AutomaticNotice } = load(view);
    const root = ReactDOM.createRoot(document.querySelector("#root"));
    window.begin = (key, active = true) => {
      record = null;
      calls = 0;
      ReactDOM.flushSync(() => root.render(React.createElement(AutomaticNotice, {
        key, startedAt: 1000, activity: {state: "active"}, intent: {id:"garden", requested:active},
        place: "Garden", observing: true,
      })));
    };
    window.count = () => calls;
    window.signalActivity = () => window.dispatchEvent(new Event("toposync:activity-update"));
    window.arrive = notify => {
      record = { id: "a".repeat(64), objective_id:"garden", status:"CLOSE",
        created_at: 1001, show_in_app:true, in_app_notification_id:"late" };
      if (notify) { window.signalActivity(); window.signalActivity(); }
    };
  }, [source("util/activity.ts"), source("ui/notifications/AutomaticNotice.tsx")]);
  const open = page.locator('[data-notification-id="late"]');
  for (const [index, seconds] of [60,119,120,121,121,130,253,300,600].entries()) {
    await page.evaluate(key => window.begin(key), index);
    if (index === 4) {
      await page.clock.runFor(112500);
      await page.evaluate(() => window.signalActivity());
    }
    await page.clock.runFor(seconds * 1000 - (index === 4 ? 112500 : 0));
    const before = await page.evaluate(() => window.count());
    if (seconds === 600) assert.ok(before < 60);
    await page.evaluate(signal => window.arrive(signal), seconds !== 300);
    await page.clock.runFor(seconds === 300 ? 16000 : 500);
    await open.waitFor({timeout: 2000});
    assert.equal(await page.evaluate(() => window.count()), before + 1);
    await page.clock.runFor(30000);
    assert.equal(await page.evaluate(() => window.count()), before + 1);
  }
  await page.evaluate(() => {window.hold = true; window.begin("busy");});
  await page.evaluate(() => {window.arrive(true); window.release();});
  await page.clock.runFor(500);
  await open.waitFor({timeout: 2000});
  assert.equal(await page.evaluate(() => window.count()), 2);
  await page.setViewportSize({ width: 390, height: 844 });
  for (const mode of ["hidden", "offline"]) {
    await page.evaluate(mode => {
      window.begin(mode);
      if (mode === "hidden") {
        Object.defineProperty(document, "hidden", { configurable: true, value: true });
        document.dispatchEvent(new Event("visibilitychange"));
      } else {
        Object.defineProperty(navigator, "onLine", { configurable: true, value: false });
        window.dispatchEvent(new Event("offline"));
      }
      window.arrive(true);
    }, mode);
    await page.clock.runFor(300000);
    assert.equal(await page.evaluate(() => window.count()), 1);
    await page.evaluate(mode => {
      delete document.hidden;
      delete navigator.onLine;
      if (mode === "hidden") document.dispatchEvent(new Event("visibilitychange"));
      else window.dispatchEvent(new Event("online"));
    }, mode);
    await open.waitFor({timeout: 2000});
    assert.equal(await page.evaluate(() => window.count()), 2);
  }
  await page.evaluate(() => {
    window.begin("pause");
    window.begin("pause", false);
    window.arrive(true);
  });
  await page.clock.runFor(600000);
  assert.equal(await page.evaluate(() => window.count()), 0);
  assert.equal(await open.count(), 0);
});


test("an empty observation does not imply loss of the camera image", () => {
  const messages = {};
  new Function("exports", source("ui/automatic/messages.ts"))(messages);
  const waiting = messages.automaticIssueMessage("observation_pending", "waiting");
  assert.equal(messages.automaticText("en", waiting), "Waiting for a detection");
  assert.equal(messages.automaticText("pt-BR", waiting), "Aguardando detecção");
  assert.notEqual(waiting, "waitingForVideo");
});

test("a visit update retains the selected frame and focus while waiting, and clears them on revocation", async context => {
  const browser = await chromium.launch();
  context.after(() => browser.close());
  const page = await browser.newPage({viewport: {width: 390, height: 844}});
  await page.setContent('<div id="root"></div>');
  for (const lib of ["react", "react-dom"]) {
    await page.addScriptTag({path: path.join(path.dirname(require.resolve(lib)), "umd", lib + ".development.js")});
  }
  await page.evaluate(([activity, labels, view]) => {
    const modules = {
      react: React, "@toposync/plugin-api": { resolveToposyncUrl: value => value },
      "./api": {requestJson: () => new Promise((resolve, reject) => {
        window.receive = interrupted => resolve({
          occurrence:{id:"a".repeat(64), revision:1, visit_update_sequence:1, status:"UPDATE",
            observation_state:interrupted?"interrupted":"observing", evidence:{}, participants:{},
            duration_status:interrupted?"interrupted":"observed", duration_seconds:interrupted?null:1,
            started_at:1, last_observed_at:2, expires_at:Date.now()/1000+120, artifacts:[], enrichments:[],
            coverage:{gaps:interrupted}, retention:{event_text:{}, images:{}, private_identity:{}, diagnostics:{}, video:{}}},
          permissions:{manage:false}, revisions:[], deliveries:[],
        });
        window.fail = status => reject({status});
      })},
      "../../util/api": {isAbortError:()=>false},
      "../../util/i18n": {i18n: {useI18n: () => ({locale:"en", t: key => key})}},
      "./ActivitySequence": { ActivitySequence: () => React.createElement("input",{id:"frame",type:"range"}) },
    };
    function load(code) {
      const exports = {};
      new Function("require", "exports", code)(name => modules[name], exports);
      return exports;
    }
    modules["../../util/activity"] = load(activity);
    modules["./activityLabels"] = load(labels);
    const {ActivityView} = load(view);
    const root = ReactDOM.createRoot(document.querySelector("#root"));
    window.render = revision => ReactDOM.flushSync(() => root.render(React.createElement(ActivityView, {
      notification: {id:"notice", type:"occurrences.activity", updatedAt:revision,
        payload:{occurrence_id:"a".repeat(64), occurrence_revision:revision}},
    })));
    window.render(1);
    window.receive(false);
  }, [source("util/activity.ts"), source("ui/notifications/activityLabels.ts"), source("ui/notifications/ActivityView.tsx")]);
  const frame = page.locator("#frame");
  await frame.focus();
  await frame.evaluate(element => {element.value = "73"; window.render(2);});
  const kept = () => frame.evaluate(element => element.value === "73" && document.activeElement === element);
  assert.ok(await kept());
  await page.evaluate(() => window.receive(true));
  await page.locator("h3", {hasText:"activity.interrupted"}).waitFor({timeout:2000});
  assert.ok(await kept());
  await page.evaluate(() => { window.render(3); window.fail(500); });
  await page.locator('[role="alert"]', {hasText:"activity.failed"}).waitFor({timeout:2000});
  assert.ok(await kept());
  await page.evaluate(() => { window.render(4); window.fail(403); });
  await page.locator('[role="alert"]', {hasText:"activity.unavailable"}).waitFor({timeout:2000});
  assert.equal(await frame.count(), 0);
});

test("a saved flow opens authorized history and image coordinates without an in-app notification", async context => {
  const browser = await chromium.launch();
  context.after(() => browser.close());
  const page = await browser.newPage({ viewport: { width: 390, height: 844 } });
  page.setDefaultTimeout(3000);
  await page.setContent('<div id="root"></div>');
  for (const lib of ["react", "react-dom"]) {
    await page.addScriptTag({ path: path.join(path.dirname(require.resolve(lib)), "umd", lib + ".development.js") });
  }
  const files = ["util/activity.ts", "ui/notifications/activityLabels.ts", "ui/notifications/ActivityView.tsx",
    "ui/notifications/AutomaticNotice.tsx", "ui/notifications/PipelineActivityHistory.tsx"];
  await page.evaluate(([activity, labels, view, automatic, history]) => {
    const id = "a".repeat(64);
    const objective = "camera_objects:one";
    window.requests = [];
    const record = { id, objective_id: objective, show_in_app: false, in_app_notification_id: null,
      title: "Object activity", created_at: 1300, expires_at: Date.now() / 1000 + 1000, status: "CLOSE" };
    const modules = {
      react: React, "@toposync/plugin-api": { resolveToposyncUrl: url => "/ingress" + url },
      "./api": { requestJson: async url => {
        window.requests.push(url);
        if (url.startsWith("/ingress/api/activity?")) return { occurrences: [
          { ...record, objective_id: "other" }, { ...record, id: "../invalid" }, record,
        ] };
        if (url !== "/ingress/api/activity/" + id || window.denied) throw Object.assign(new Error("denied"), { status: 403 });
        return { permissions: { manage: false }, deliveries: [], revisions: [], occurrence: {
          ...record, coverage: {}, started_at: 1300, last_observed_at: 1301, duration_seconds: 1, revision: 1,
          participants: { one: { id: "one", category: "cat", identification: { status: "unknown" } } },
          evidence: { sample: { participant_id: "one", camera_id: "one", source_id: "data", position: null,
            observed_at: 1301, clock_domain: "one", image_box: { width: 1280, height: 720, box: [18, 90, 160, 210] } } },
          artifacts: [], enrichments: [], retention: { event_text: {}, images: {}, private_identity: {}, diagnostics: {}, video: {} },
        }};
      }},
      "../../util/api": { isAbortError: () => false }, "./ActivitySequence": { ActivitySequence: () => null },
      "../../util/i18n": { i18n: { useI18n: () => ({ locale: "en", t: (key, vars) =>
        key === "activity.imageBox" ? JSON.stringify(vars) : key }) } },
    };
    function load(code) {
      const exports = {};
      new Function("require", "exports", code)(name => modules[name], exports);
      return exports;
    }
    modules["../../util/activity"] = load(activity);
    modules["./activityLabels"] = load(labels);
    modules["./ActivityView"] = load(view);
    modules["./AutomaticNotice"] = load(automatic);
    const { PipelineActivityHistory } = load(history);
    const root = ReactDOM.createRoot(document.querySelector("#root"));
    ReactDOM.flushSync(() => root.render(React.createElement(PipelineActivityHistory, {
      graph: { nodes: [{ operator: "core.record_occurrence", config: { objective_id: objective, notice: "none" } }] },
      name: "Porch", panels: [{ id: "recording", renderOccurrence: value => React.createElement("span", { id: "recording" }, value) }],
    })));
  }, files.map(source));
  assert.deepEqual(await page.evaluate(() => window.requests), []);
  await page.locator("summary").click();
  const open = page.getByRole("button", { name: "activity.occurrences.openNotice" });
  await open.click();
  assert.equal(await page.locator("#recording").textContent(), "a".repeat(64));
  assert.match(await page.locator(".activityObservations").textContent(), /"width":1280,"height":720,"left":18,"top":90,"right":160,"bottom":210/);
  const [list, detail] = await page.evaluate(() => window.requests);
  assert.ok(list.startsWith("/ingress/api/activity?"));
  const parameters = new URL(list, "https://test.invalid").searchParams;
  assert.equal(parameters.get("in_app_only"), "false");
  assert.equal(parameters.get("objective_id"), "camera_objects:one");
  assert.equal(detail, "/ingress/api/activity/" + "a".repeat(64));
  await page.getByRole("button", { name: "activity.back" }).click();
  await page.evaluate(() => { window.denied = true; });
  await open.click();
  await page.getByText("activity.unavailable").waitFor();
  assert.equal(await page.locator("#recording").count(), 0);
});
