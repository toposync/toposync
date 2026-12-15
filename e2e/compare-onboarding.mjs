import { access, mkdtemp, readFile, writeFile } from "node:fs/promises";
import { homedir } from "node:os";
import path from "node:path";
import { equivalent } from "./onboarding.steps.js";

const root = path.join(homedir(), ".codex", "task-artifacts", "toposync", "onboarding-primeira-notificacao");
const names = process.argv.slice(2);
if (names.length !== 2 || names.some(name => !/^[0-9][\w-]+$/.test(name))) {
  throw new Error("Informe os nomes de duas pastas de rodada, primeiro a de referência.");
}

function escape(value) {
  return String(value).replaceAll("&", "&amp;").replaceAll("<", "&lt;")
    .replaceAll(">", "&gt;").replaceAll('"', "&quot;");
}

async function readRun(name) {
  const folder = path.join(root, name);
  const result = JSON.parse(await readFile(path.join(folder, "resultado.json"), "utf8"));
  const frames = new Map();
  for (const frame of result.frames) {
    if (!/^[\w-]+\.png$/.test(frame.file)) throw new Error("Nome de captura inválido.");
    await access(path.join(folder, frame.file));
    // The original gallery only had file names. Step 14 was renamed when the empty state went away.
    const filename = frame.file.slice(0, -4).replace(/^14-automatico-vazio$/, "14-automatico");
    const id = equivalent[filename] ?? filename;
    if (frames.has(id)) throw new Error(`Captura repetida em ${name}: ${id}`);
    frames.set(id, frame);
  }
  return { name, frames, result, locale: result.locale === "en" ? "en" : "pt-BR", legacy: !result.viewport };
}

const runs = await Promise.all(names.map(readRun));
const locale = runs[0].locale;
const local = (pt, en) => locale === "en" ? en : pt;
const comparingLanguages = locale !== runs[1].locale;
function description({ result, locale }) {
  const size = result.viewport ? `${result.viewport.width} × ${result.viewport.height}` : local("tamanho não registrado", "size unknown");
  const detector = {
    extension: local("detector local", "local detector"),
    missing: local("sem detector inicial", "no detector at first"),
    supplied: local("detector fornecido", "supplied detector"),
  };
  const condition = detector[result.detectorSource] || local("origem do detector não registrada", "detector source unknown");
  const status = local(result.status, { concluído: "completed", bloqueado: "blocked", falhou: "failed",
    inconclusivo: "inconclusive", "em andamento": "in progress" }[result.status] ?? result.status);
  return [locale, result.profile, size, condition, status, result.revision, result.localChanges && local("mudanças locais", "local changes")]
    .filter(Boolean).map(escape).join(" · ");
}
const ids = [...new Set([runs[1], runs[0]].flatMap(run => [...run.frames.keys()]))];
if (!ids.length) throw new Error("As duas rodadas estão sem capturas.");
function difference(id) {
  if (runs.every(run => run.frames.has(id))) return "";
  // A failed or shorter replay does not imply that the feature was removed.
  if (runs[0].result.journey !== "spaces" && runs[1].result.journey === "spaces") {
    if (!runs[0].frames.has(id) && !Object.values(equivalent).includes(id) && /^[ECMPFR]\d{2}$/.test(id))
      return local("Etapa nova", "New step");
    if (!runs[1].frames.has(id) && /^(?:02-primeira-tela|03-|04-|14-|15-|16[a-z]?-|17[a-z]?-|2[12][a-z]?-)/.test(id))
      return local("Etapa retirada", "Removed step");
  }
  return local("Sem captura nesta rodada", "Not captured in this run");
}
const options = ids.map(id => {
  const preferred = comparingLanguages ? 0 : 1;
  const title = runs[preferred].frames.get(id)?.title ?? runs[1 - preferred].frames.get(id).title;
  const note = difference(id);
  return `<option value="${id}">${escape(title)}${note ? " · " + note : ""}</option>`;
});
function panel(run, column, id) {
  const frame = run.frames.get(id);
  const source = `../${run.name}/${frame?.file}`;
  const label = comparingLanguages ? (run.locale === "en" ? "English" : "Português (Brasil)")
    : column ? local("Nova rodada", "New run") : local("Referência", "Reference");
  return `<article>
    <a lang="${run.locale}" href="../${run.name}/index.html">${label} · ${run.name.slice(0, 19).replace("T", " ").replace(/-(\d\d)-(\d\d)$/, ":$1:$2")} UTC</a>
    <p>${description(run)}</p>
    ${frame ? `<h2 lang="${run.locale}">${escape(frame.title)}</h2><a lang="${run.locale}" href="${source}"><img loading="lazy" src="${source}" alt="${escape(frame.title)}"></a>`
      : `<h2>${difference(id)}</h2>`}
    ${frame ? `<p>${escape(frame.action || frame.stage || "")} · ${escape(frame.seconds ?? "—")} s</p>` : ""}
  </article>`;
}
const html = `<!doctype html>
<html lang="${locale}"><meta charset="utf-8"><meta name="viewport" content="width=device-width,initial-scale=1">
<title>Toposync · ${local("Comparar o primeiro acesso", "Compare onboarding")}</title>
<style>
*{box-sizing:border-box}body{margin:0 auto;max-width:3000px;padding:1.2rem;background:#0d1421;color:#edf2fa;font:16px/1.45 system-ui}
h1{font-size:1.4rem;margin:0}p{color:#bfcee2;font-size:.9rem;margin:.3em 0}a{color:#82e6da}
nav,section:not([hidden]){display:flex;gap:1rem}nav{margin:1rem 0}article,select{flex:1;min-width:0}
button,select{font:inherit;background:#192739;border:1px solid #526580;color:inherit;border-radius:.5rem;padding:.5rem;cursor:pointer}
button:disabled{opacity:.55;cursor:default}img{display:block;max-width:100%;max-height:72vh;margin:auto}
h2{font-size:1rem;margin:.75em 0}a:focus-visible,button:focus-visible,select:focus-visible{outline:3px solid #82e6da}
@media(max-width:750px){section{flex-direction:column}body{padding:.75rem}nav{gap:.4em}button{font-size:.85rem}}
</style>
<h1>${local("Da primeira abertura ao aviso com foto", "From first launch to a notification with a photo")}</h1>
<p>${local("Escolha a etapa ou use as setas do teclado. Abra a imagem para ver em tamanho original.", "Choose a step or use the arrow keys. Open a screenshot to see it at full size.")}</p>
${runs.some(run => run.legacy) ? `<p>${local("A galeria antiga usava um roteiro de diagnóstico. Compare as telas. A conclusão daquela rodada, sozinha, não comprova a entrega do aviso interno.", "The earlier gallery used a diagnostic test. Its screenshots alone do not confirm delivery of the in-app notification.")}</p>` : ""}
<nav><button id="back">${local("Anterior", "Previous")}</button><select aria-label="${local("Etapa", "Step")}">${options.join("")}</select><button id="next">${local("Próxima", "Next")}</button></nav>
<main aria-live="polite">${ids.map(id => `<section hidden data-step="${id}">${runs.map((run, column) => panel(run, column, id)).join("")}</section>`).join("")}</main>
<script>
const step = document.querySelector("select");
const back = document.querySelector("#back"), next = document.querySelector("#next");
function render() {
  step.value = location.hash.slice(1);
  if (step.selectedIndex < 0) step.selectedIndex = 0;
  for (const section of document.querySelectorAll("section")) section.hidden = section.dataset.step !== step.value;
  back.disabled = !step.selectedIndex;
  next.disabled = step.selectedIndex === step.length - 1;
}
step.onchange = () => {location.hash = step.value};
back.onclick = () => {location.hash = step.options[step.selectedIndex - 1].value};
next.onclick = () => {location.hash = step.options[step.selectedIndex + 1].value};
addEventListener("keydown", event => {
  if (event.target === step || event.altKey || event.ctrlKey || event.metaKey) return;
  if (event.key === "ArrowLeft") back.click();
  if (event.key === "ArrowRight") next.click();
});
addEventListener("hashchange", render);
render();
</script></html>`;
const directory = await mkdtemp(path.join(root, "comparacao-"));
const output = path.join(directory, "index.html");
await writeFile(output, html, { mode: 0o600 });
console.log(output);
