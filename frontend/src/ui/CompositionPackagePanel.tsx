import React, { useState } from "react";
import { resolveToposyncUrl } from "@toposync/plugin-api";
import { i18n } from "../util/i18n";

i18n.registerTranslations({
  en: {
    "core.package.title": "Transfer composition",
    "core.package.export": "Download selected composition",
    "core.package.pipelines": "Optional pipeline names, separated by commas. Empty excludes all pipelines.",
    "core.package.file": "Composition package (.zip)",
    "core.package.preview": "Preview import",
    "core.package.apply": "Apply reviewed import",
    "core.package.choose": "Choose an existing camera and source",
    "core.package.files": "Files to create: {{created}}. Files reused: {{reused}}.",
    "core.package.conflicts": "Resolve these conflicts before importing",
    "core.package.pending": "Pending review",
    "core.package.restart": "Restart only Toposync after import to load panorama records.",
    "core.package.done": "Imported. Reopen the composition selector to choose the map.",
    "core.package.policy": "Credentials are excluded. Selected pipelines remain disabled. Existing compositions and different files are never overwritten.",
    "core.package.failure": "Package operation failed",
    "core.package.composition": "Composition: {{id}} ({{action}})",
    "core.package.create": "create",
    "core.package.reuse": "reuse",
  },
  "pt-BR": {
    "core.package.title": "Transferir composição",
    "core.package.export": "Baixar composição selecionada",
    "core.package.pipelines": "Nomes opcionais de pipelines, separados por vírgulas. Vazio exclui todos os pipelines.",
    "core.package.file": "Pacote de composição (.zip)",
    "core.package.preview": "Visualizar importação",
    "core.package.apply": "Aplicar importação revisada",
    "core.package.choose": "Escolha uma câmera e fonte existentes",
    "core.package.files": "Arquivos a criar: {{created}}. Arquivos reutilizados: {{reused}}.",
    "core.package.conflicts": "Resolva estes conflitos antes de importar",
    "core.package.pending": "Revisão pendente",
    "core.package.restart": "Reinicie somente o Toposync após importar para carregar os registros de panorama.",
    "core.package.done": "Importado. Reabra o seletor de composições para escolher o mapa.",
    "core.package.policy": "Credenciais são excluídas. Pipelines selecionados permanecem desativados. Composições existentes e arquivos diferentes nunca são sobrescritos.",
    "core.package.failure": "Falha na operação do pacote",
    "core.package.composition": "Composição: {{id}} ({{action}})",
    "core.package.create": "criar",
    "core.package.reuse": "reutilizar",
  },
});

type Preview = {
  composition_id: string;
  composition_action: string;
  package_sha256: string;
  destination_revision: string;
  sources: Array<{ camera_id: string; source_id: string }>;
  create_files: string[];
  reuse_files: string[];
  conflicts: string[];
  pending: string[];
  restart_required: boolean;
};

export function CompositionPackagePanel({ compositionId, onImported }: {
  compositionId: string; onImported: () => Promise<void>;
}): React.ReactElement {
  const { t } = i18n.useI18n();
  const [file, setFile] = useState<File | null>(null);
  const [pipelines, setPipelines] = useState("");
  const [mapping, setMapping] = useState<Record<string, string>>({});
  const [choices, setChoices] = useState<Array<{ id: string; name: string }>>([]);
  const [preview, setPreview] = useState<Preview | null>(null);
  const [dirty, setDirty] = useState(true);
  const [busy, setBusy] = useState(false);
  const [message, setMessage] = useState("");
  const [error, setError] = useState("");

  async function checked(response: Response): Promise<Response> {
    if (!response.ok) {
      const body = await response.json().catch(() => ({}));
      throw new Error(typeof body.detail === "string" ? body.detail : t("core.package.failure"));
    }
    return response;
  }

  async function perform(operation: () => Promise<void>) {
    setBusy(true);
    setError("");
    setMessage("");
    try { await operation(); }
    catch (failure) { setError(failure instanceof Error ? failure.message : t("core.package.failure")); }
    finally { setBusy(false); }
  }

  async function download() {
    const response = await checked(await fetch(resolveToposyncUrl(
      `/api/compositions/${encodeURIComponent(compositionId)}/package?pipelines=${encodeURIComponent(pipelines)}`,
    ), { credentials: "same-origin" }));
    const url = URL.createObjectURL(await response.blob());
    const link = document.createElement("a");
    link.href = url;
    link.download = "composition.zip";
    link.click();
    setTimeout(() => URL.revokeObjectURL(url), 1000);
  }

  async function upload(apply: boolean) {
    if (!file) return;
    const headers: Record<string, string> = {
      "Content-Type": "application/zip", "X-Composition-Mapping": JSON.stringify(mapping),
    };
    if (apply && preview) {
      headers["X-Package-Sha256"] = preview.package_sha256;
      headers["X-Destination-Revision"] = preview.destination_revision;
    }
    const response = await checked(await fetch(resolveToposyncUrl(
      `/api/compositions/package/${apply ? "import" : "preview"}`,
    ), { method: "POST", credentials: "same-origin", headers, body: file }));
    const result: Preview = await response.json();
    setPreview(result);
    setDirty(apply);
    if (apply) {
      setMessage(t("core.package.done"));
      await onImported();
    } else {
      const available = await checked(await fetch(resolveToposyncUrl("/api/compositions/package/sources"), { credentials: "same-origin" }));
      setChoices(await available.json());
    }
  }

  return <details>
    <summary>{t("core.package.title")}</summary>
    <p className="hint">{t("core.package.policy")}</p>
    <label className="field">
      <span>{t("core.package.pipelines")}</span>
      <input className="input" value={pipelines} disabled={busy} onChange={event => setPipelines(event.target.value)} />
    </label>
    <button className="chipButton" disabled={busy} onClick={() => void perform(download)}>{t("core.package.export")}</button>
    <label className="field">
      <span>{t("core.package.file")}</span>
      <input type="file" accept=".zip,application/zip" disabled={busy} style={{ maxWidth: "100%" }}
        onChange={event => { setFile(event.target.files?.[0] ?? null); setPreview(null); setMapping({}); setDirty(true); }} />
    </label>
    {preview?.sources.map(source => {
      const id = `${source.camera_id}/${source.source_id}`;
      return <label className="field" key={id}>
        <span style={{ overflowWrap: "anywhere" }}>{id}</span>
        <select className="input" value={mapping[id] ?? ""} disabled={busy}
          onChange={event => { setMapping(previous => ({ ...previous, [id]: event.target.value })); setDirty(true); }}>
          <option value="">{t("core.package.choose")}</option>
          {choices.map(choice => <option key={choice.id} value={choice.id}>{choice.name} ({choice.id})</option>)}
        </select>
      </label>;
    })}
    <div className="rowWrap">
      <button className="chipButton" disabled={busy || !file} onClick={() => void perform(() => upload(false))}>{t("core.package.preview")}</button>
      <button className="primaryButton" disabled={busy || dirty || !preview || preview.conflicts.length > 0}
        onClick={() => void perform(() => upload(true))}>{t("core.package.apply")}</button>
    </div>
    {preview && <div aria-live="polite" style={{ overflowWrap: "anywhere" }}>
      <p>{t("core.package.composition", { id: preview.composition_id, action: t(`core.package.${preview.composition_action}`) })}</p>
      <p>{t("core.package.files", { created: preview.create_files.length, reused: preview.reuse_files.length })}</p>
      {preview.conflicts.length > 0 && <><strong>{t("core.package.conflicts")}</strong><ul>{preview.conflicts.map(item => <li key={item}>{item}</li>)}</ul></>}
      {preview.pending.length > 0 && <><strong>{t("core.package.pending")}</strong><ul>{preview.pending.map(item => <li key={item}>{item}</li>)}</ul></>}
      {preview.restart_required && <p>{t("core.package.restart")}</p>}
    </div>}
    {error && <p role="alert" style={{ overflowWrap: "anywhere" }}>{error}</p>}
    {message && <p role="status">{message}</p>}
  </details>;
}
