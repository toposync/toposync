const assert = require("node:assert/strict");
const { test } = require("node:test");
const fs = require("node:fs");
const path = require("node:path");
const vm = require("node:vm");
const ts = require("typescript");

function harness({ language = "en-US", stored, setup = true, storageBlocked = false } = {}) {
  const document = { documentElement: { lang: "en" } };
  const storage = {
    getItem() { if (storageBlocked) throw new Error("blocked"); return stored; },
    setItem(key, value) { if (storageBlocked) throw new Error("blocked"); stored = value; },
  };
  const state = [];
  let cursor = 0, mounted = false;
  const hooks = {
    useSyncExternalStore: (_subscribe, read) => read(),
    useCallback: handler => handler,
    useEffect: handler => { if (!mounted) handler(); },
    useState(initial) {
      const index = cursor++;
      if (!(index in state)) state[index] = typeof initial === "function" ? initial() : initial;
      return [state[index], value => { state[index] = value; }];
    },
  };
  const api = {
    getAuthStatus: async () => ({ requires_setup: setup, authenticated: false }),
    login: async () => { throw Object.assign(new Error("Invalid credentials"), { status: 401 }); },
  };
  const modules = new Map();
  function load(file) {
    if (modules.has(file)) return modules.get(file);
    const exports = {};
    modules.set(file, exports);
    // Compare actual locale resources, before the runtime falls back to English.
    const catalog = file.endsWith(path.join("util", "i18n.ts")) ? "\nexport { translationsByLocale };" : "";
    const source = ts.transpileModule(fs.readFileSync(file, "utf8") + catalog, {
      compilerOptions: { target: ts.ScriptTarget.ES2022, module: ts.ModuleKind.CommonJS, jsx: ts.JsxEmit.ReactJSX },
    }).outputText;
    vm.runInNewContext(source, {
      exports, document, navigator: { language, userAgent: "test" }, localStorage: storage, Error,
      require(name) {
        if (name === "react") return hooks;
        if (name === "../App") return {};
        if (name === "../../util/api") return api;
        return name.startsWith(".") ? load(path.resolve(path.dirname(file), name + ".ts")) : require(name);
      },
    }, { filename: file });
    return exports;
  }
  const source = file => load(path.resolve(__dirname, "../src", file));
  const { i18n, translationsByLocale } = source("util/i18n.ts");
  const { compositionDisplayName } = source("util/compositionName.ts");
  const { AuthGate } = source("ui/auth/AuthGate.tsx");
  function render() {
    cursor = 0;
    const result = AuthGate();
    mounted = true;
    return result;
  }
  return { documentationUrl: source("util/documentation.ts").documentationUrl, i18n, translationsByLocale, document, storage, compositionDisplayName, render, async mount() {
    render();
    await new Promise(setImmediate);
  } };
}

test("first steps and live video have both languages and the same placeholders before fallback", () => {
  const { en, "pt-BR": pt } = harness().translationsByLocale;
  const scope = /^(activity\.|core\.compositions\.|core\.ui\.(access\.agents|auth|tools|notifications|streams|composition|settings)\.)/;
  const keys = new Set([...Object.keys(pt), ...Object.keys(en)].filter(key => scope.test(key)));
  for (const screen of ["auth/AuthGate", "firstSteps", "streams/StreamsDashboard", "notifications/AutomaticNotice", "screens/AgentAccessPanel"]) {
    const source = fs.readFileSync(path.resolve(__dirname, "../src/ui", screen + ".tsx"), "utf8");
    for (const [, key] of source.matchAll(/\bt\(\s*"((?:core|activity)\.[\w.-]+)"/g)) keys.add(key);
    // Status and recovery text also use conditional keys within a single translation call.
    for (const [, key] of source.matchAll(/"(core\.ui\.access\.agents\.[\w.-]+)"/g)) keys.add(key);
  }
  for (const state of ["downloaded", "present", "unknown", "retry", "check", "used", "absent"]) {
    keys.add(`core.ui.access.agents.receipt.${state}`);
    keys.add(`core.ui.access.agents.next.${state}`);
  }
  const params = value => [...value.matchAll(/{{\s*([\w.-]+)\s*}}/g)].map(match => match[1]).sort();
  assert.deepEqual([...keys].filter(key => !en[key]?.trim() || !pt[key]?.trim()), []);
  for (const key of keys) assert.deepEqual(params(en[key]), params(pt[key]), key);
  assert.equal(pt["core.ui.streams.health.live_label"], "Ao vivo");
  assert.equal(en["core.ui.streams.health.live_label"], "Live");
});

test("the editor, space selector and settings use the same names in both languages", () => {
  const { i18n } = harness();
  for (const [locale, space, create, flows] of [
    ["pt-BR", "Espaço", "Criar espaço", "Fluxos e detecções"],
    ["en", "Space", "Create space", "Flows and detections"],
  ]) {
    i18n.setLocale(locale);
    const { t } = i18n.useI18n();
    assert.equal(t("core.ui.composition"), space);
    assert.equal(t("core.compositions.modal.title"), space + "s");
    assert.equal(t("core.ui.settings.sections.compositions"), space + "s");
    assert.equal(t("core.compositions.aria.create"), create);
    assert.equal(t("core.ui.settings.compositions.create"), create);
    assert.equal(t("core.ui.settings.nav.pipelines.title"), flows);
    assert.equal(t("core.ui.pipelines.title"), flows);
  }
});

function nodes(tree) {
  if (!tree || typeof tree !== "object") return [];
  if (Array.isArray(tree)) return tree.flatMap(nodes);
  return [tree, ...nodes(tree.props?.children)];
}

test("browser preference, saved language and late translations refresh the shell", () => {
  const { i18n, document, storage } = harness({ language: "en-US", stored: "pt-BR" });
  assert.equal(document.documentElement.lang, "pt-BR");
  const first = i18n.useI18n();
  assert.equal(first.t("core.ui.settings.compositions.first_title"), "Crie seu primeiro espaço");
  assert.equal(first.t("core.ui.settings.sections.compositions"), "Espaços");
  assert.equal(first.t("core.ui.notifications.details.meta.subject_type"), "Tipo de item detectado");
  const changes = [];
  const unsubscribe = i18n.subscribe(() => changes.push(document.documentElement.lang));
  first.setLocale("en");
  const next = i18n.useI18n();
  assert.notEqual(first.t, next.t);
  assert.equal(storage.getItem(), "en");
  assert.equal(next.t("core.ui.settings.compositions.first_title"), "Create your first space");
  assert.equal(next.t("core.ui.settings.sections.compositions"), "Spaces");
  assert.equal(next.t("core.ui.notifications.details.meta.subject_id"), "Subject ID");
  assert.equal(next.t("core.ui.settings.compositions.aria.active", { name: "Câmera {{area}} & Joe" }),
    "Câmera {{area}} & Joe is the active space");
  const bundle = { en: { "fixture.name": "New label" } };
  i18n.registerTranslations(bundle);
  assert.notEqual(i18n.useI18n(), next);
  assert.equal(i18n.useI18n().t("fixture.name"), "New label");
  i18n.registerTranslations(bundle);
  unsubscribe();
  assert.deepEqual(changes, ["en", "en"]);
});

test("only explicitly marked default floor names follow the language in memory", () => {
  const { i18n, compositionDisplayName } = harness();
  const original = Object.freeze({ id: "ground", name: "Térreo", meta: Object.freeze({ default_name_key: "ground" }) });
  const index = Object.freeze({ id: "ground", name: "Térreo", default_name_key: "ground" });
  const explicit = Object.freeze({ id: "ground", name: "Térreo", meta: {} });
  const custom = Object.freeze({ id: "ground", name: "Pátio <A> & B", meta: {} });
  const labels = () => [original, index, explicit, custom].map(item => compositionDisplayName(item, i18n.useI18n().locale));
  assert.deepEqual(labels(), ["Ground floor", "Ground floor", "Térreo", "Pátio <A> & B"]);
  i18n.setLocale("pt-BR");
  assert.deepEqual(labels(), ["Térreo", "Térreo", "Térreo", "Pátio <A> & B"]);
  i18n.setLocale("en");
  assert.deepEqual(labels(), ["Ground floor", "Ground floor", "Térreo", "Pátio <A> & B"]);
  assert.equal(original.name, "Térreo");
});

test("minimum account lengths use the chosen language, including after a failed attempt", async () => {
  const { render, mount, i18n } = harness();
  await mount();
  const submit = () => nodes(render()).find(node => node.type === "form").props.onSubmit({ preventDefault() {} });
  const error = () => nodes(render()).find(node => node.props?.role === "alert").props.children;
  await submit();
  assert.equal(error(), "Use at least 3 characters for your username.");
  nodes(render()).find(node => node.props?.id === "setupUsername").props.onChange({ target: { value: "João" } });
  await submit();
  assert.equal(error(), "Use at least 8 characters for your password.");
  i18n.setLocale("pt-BR");
  assert.equal(error(), "Use pelo menos 8 caracteres na senha.");
});

for (const setup of [true, false]) test(`language change preserves ${setup ? "setup" : "login"} inputs and translates errors`, async () => {
  const { render, mount, document } = harness({ language: "pt-PT", setup, storageBlocked: true });
  await mount();
  assert.equal(document.documentElement.lang, "pt-BR");
  const find = field => nodes(render()).find(node => node.props?.id === field);
  const input = setup ? "setupUsername" : "loginUsername";
  find(input).props.onChange({ target: { value: "João" } });
  find(setup ? "setupPassword" : "loginPassword").props.onChange({ target: { value: "fixture-password" } });
  if (setup) find("setupConfirm").props.onChange({ target: { value: "other-password" } });
  await nodes(render()).find(node => node.type === "form").props.onSubmit({ preventDefault() {} });
  const label = name => nodes(render()).find(node => node.props?.className === name)?.props.children;
  assert.equal(label("authSubtitle"), setup ? "Crie sua conta no Toposync" : "Entrar no Toposync");
  assert.equal(label("errorText"), setup ? "As senhas não conferem" : "Confira o usuário e a senha e tente novamente.");
  nodes(render()).find(node => node.props?.lang === "en").props.onClick();
  assert.equal(document.documentElement.lang, "en");
  assert.equal(label("authSubtitle"), setup ? "Create your Toposync account" : "Sign in to Toposync");
  assert.equal(label("errorText"), setup ? "Passwords do not match" : "Check your username and password and try again.");
  assert.equal(find(input).props.value, "João");
  assert.equal(find(setup ? "setupPassword" : "loginPassword").props.value, "fixture-password");
});

test("first-use help follows the selected language and links only to the public guide", () => {
  const { documentationUrl, i18n } = harness();
  for (const [locale, prefix, label] of [["pt-BR", "/pt-BR", "Como criar meu espaço"], ["en", "", "How to create a space"]]) {
    i18n.setLocale(locale);
    const { t } = i18n.useI18n();
    assert.equal(t("core.ui.settings.compositions.first_help"), label);
    assert.equal(documentationUrl(i18n.getLocale(), "firstSteps"), `https://docs.toposync.com${prefix}/docs/first-steps/`);
    assert.equal(documentationUrl(i18n.getLocale(), "installation"), `https://docs.toposync.com${prefix}/docs/installation/choose-your-installation/`);
  }
});
