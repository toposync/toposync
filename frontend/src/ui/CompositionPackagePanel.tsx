import React, { useRef, useState } from "react";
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
    "core.package.exportFailure": "Could not download the package. Check your connection and try again.",
    "core.package.previewFailure": "Could not verify the preview. Check the package and preview it again.",
    "core.package.uncertain": "Could not confirm the import. Check the composition list and preview the package again before retrying.",
    "core.package.refreshFailure": "Imported. The composition list could not be refreshed.",
    "core.package.refresh": "Refresh composition list",
    "core.package.sourcesFailure": "Could not load camera sources. Preview the package again.",
    "core.package.noSources": "Add a camera source or ask for access, then preview the package again.",
    "core.package.review": "Preview the package again to check the selected sources.",
    "core.package.changed": "The package or destination changed. Preview the package again before importing.",
    "core.package.blocked": "The configuration is unavailable. Restore it and preview the package again.",
    "core.package.storage": "Check free space and access to storage, then try again. Before importing, generate a new preview.",
    "core.package.writeFailed": "Could not save the configuration. Check storage and preview the package again.",
    "core.package.denied": "Check your access to this composition and its files, cameras and pipelines.",
    "core.package.incomplete": "A required file is missing. Import it again at the origin and export a new package.",
    "core.package.resources": "Could not verify the files. Import the file again at the origin and export a new package.",
    "core.package.invalid": "This package cannot be used. Export a new package from the original installation.",
    "core.package.optional": "A preview image or an optional image is missing. You can import without it.",
    "core.package.missing": "A file was missing at the origin. Check the composition before continuing.",
    "core.package.provider": "Enable or update the extension for this element, then try again.",
    "core.package.extension": "Install and enable the required extension, then try again.",
    "core.package.cameras": "Enable the Cameras extension and preview the package again.",
    "core.package.mapping": "Choose a destination for each source. Keep sources from one camera together.",
    "core.package.calibration": "Check the destination camera calibration before using this map.",
    "core.package.panorama": "Finish the panorama capture before exporting.",
    "core.package.pipeline": "Check the pipeline names and exclude Python pipelines before downloading.",
    "core.package.bindings": "Review imported pipeline connections before enabling them.",
    "core.package.collision": "The destination has different content with the same identifier. Resolve the duplicate before importing.",
    "core.package.large": "The package exceeds the size or file limit. Export a smaller selection.",
    "core.package.warning": "Review the original composition and its files before importing.",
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
    "core.package.exportFailure": "Não foi possível baixar o pacote. Verifique a conexão e tente novamente.",
    "core.package.previewFailure": "Não foi possível verificar a prévia. Confira o pacote e visualize a importação novamente.",
    "core.package.uncertain": "Não foi possível confirmar a importação. Confira a lista de composições e gere outra prévia antes de tentar novamente.",
    "core.package.refreshFailure": "Importação concluída. Não foi possível atualizar a lista de composições.",
    "core.package.refresh": "Atualizar lista de composições",
    "core.package.sourcesFailure": "Não foi possível carregar as fontes das câmeras. Gere outra prévia.",
    "core.package.noSources": "Adicione uma fonte de câmera ou solicite acesso e gere outra prévia.",
    "core.package.review": "Gere outra prévia para conferir as fontes selecionadas.",
    "core.package.changed": "O pacote ou o destino mudou. Gere outra prévia antes de importar.",
    "core.package.blocked": "A configuração está indisponível. Restaure a configuração e gere outra prévia.",
    "core.package.storage": "Confira o espaço livre e as permissões de armazenamento. Tente novamente e gere outra prévia antes de importar.",
    "core.package.writeFailed": "Não foi possível salvar a configuração. Confira o armazenamento e gere outra prévia.",
    "core.package.denied": "Confira o acesso à composição, aos arquivos, às câmeras e aos pipelines.",
    "core.package.incomplete": "Falta um arquivo obrigatório. Importe o arquivo novamente na origem e exporte um novo pacote.",
    "core.package.resources": "Não foi possível verificar os arquivos. Importe o arquivo novamente na origem e exporte um novo pacote.",
    "core.package.invalid": "Este pacote não pode ser usado. Exporte um novo pacote na instalação de origem.",
    "core.package.optional": "Falta uma prévia ou imagem opcional. Você pode importar sem ela.",
    "core.package.missing": "Um arquivo estava ausente na origem. Confira a composição antes de continuar.",
    "core.package.provider": "Ative ou atualize a extensão deste elemento e tente novamente.",
    "core.package.extension": "Instale e ative a extensão necessária e tente novamente.",
    "core.package.cameras": "Ative a extensão Câmeras e gere outra prévia.",
    "core.package.mapping": "Escolha o destino de cada fonte. Mantenha juntas as fontes de uma mesma câmera.",
    "core.package.calibration": "Confira a calibração da câmera de destino antes de usar este mapa.",
    "core.package.panorama": "Conclua a captura da panorâmica antes de exportar.",
    "core.package.pipeline": "Confira os nomes dos pipelines e exclua os de Python antes de baixar.",
    "core.package.bindings": "Confira as conexões dos pipelines importados antes de ativá-los.",
    "core.package.collision": "O destino tem conteúdo diferente com o mesmo identificador. Resolva a duplicidade antes de importar.",
    "core.package.large": "O pacote excede o limite de tamanho ou de arquivos. Exporte uma seleção menor.",
    "core.package.warning": "Confira a composição original e seus arquivos antes de importar.",
    "core.package.composition": "Composição: {{id}} ({{action}})",
    "core.package.create": "criar",
    "core.package.reuse": "reutilizar",
  },
});

type Preview = {
  composition_id: string;
  composition_action: "create" | "reuse";
  package_sha256: string;
  destination_revision: string;
  sources: Array<{ camera_id: string; source_id: string }>;
  create_files: string[];
  reuse_files: string[];
  conflicts: string[];
  pending: string[];
  restart_required: boolean;
  applied?: boolean;
};
type Choice = { id: string; name: string };
type Operation = "export" | "preview" | "import" | "refresh";

function record(value: unknown): value is Record<string, unknown> {
  return value !== null && typeof value === "object" && !Array.isArray(value);
}

function nonempty(value: unknown): value is string {
  return typeof value === "string" && value.trim().length > 0;
}

function isPreview(value: unknown): value is Preview {
  return record(value) && nonempty(value.composition_id)
    && (value.composition_action === "create" || value.composition_action === "reuse")
    && [value.package_sha256, value.destination_revision].every(item => nonempty(item) && /^[a-f0-9]{64}$/.test(item))
    && [value.create_files, value.reuse_files, value.conflicts, value.pending].every(items =>
      Array.isArray(items) && items.every(nonempty))
    && typeof value.restart_required === "boolean"
    && Array.isArray(value.sources) && value.sources.every(item =>
      record(item) && nonempty(item.camera_id) && nonempty(item.source_id));
}

// Only element and extension identifiers are useful here. File paths and exception text stay private.
function guidance(issue: string, fallback: string): string {
  const [code, id] = issue.split(":", 2);
  const label = id && /^[a-zA-Z0-9._-]{1,128}$/.test(id) ? `${id} · ` : "";
  const { t } = i18n;
  switch (code) {
    case "required_file_missing": return label + t("core.package.incomplete");
    case "invalid_element_resources": return label + t("core.package.resources");
    case "optional_file_missing": return label + t("core.package.optional");
    case "missing_source_file": return t("core.package.missing");
    case "element_provider_required": return label + t("core.package.provider");
    case "extension_required": return label + t("core.package.extension");
    case "cameras_extension_required": return t("core.package.cameras");
    case "explicit_source_mapping_required":
    case "invalid_source_mapping":
    case "source_mapping_camera_mismatch": return t("core.package.mapping");
    case "source_calibration_already_divergent":
    case "calibration_identity_review": return t("core.package.calibration");
    case "panorama_capture_must_finish_before_export": return t("core.package.panorama");
    case "unknown_pipeline":
    case "python_pipelines_require_private_backup": return t("core.package.pipeline");
    case "disabled_pipeline_bindings_require_review": return t("core.package.bindings");
    case "composition_collision":
    case "pipeline_collision":
    case "file_collision":
    case "package_file_collision":
    case "panorama_pointer_collision": return t("core.package.collision");
    case "package_preview_changed":
    case "package_destination_changed":
    case "config_revision_conflict": return t("core.package.changed");
    case "config_unavailable": return t("core.package.blocked");
    case "package_storage_unavailable": return t("core.package.storage");
    case "config_write_failed": return t("core.package.writeFailed");
    case "package_too_large":
    case "package_limits_exceeded": return t("core.package.large");
    case "undeclared_package_file":
    case "invalid_package_path":
    case "unsupported_package_path":
    case "symbolic_link_not_allowed":
    case "unsupported_archive_entry":
    case "invalid_camera_dependencies":
    case "invalid_panorama_record":
    case "unreferenced_panorama_record":
    case "invalid_panorama_pointer":
    case "unsupported_panorama_file":
    case "package_pipeline_must_be_disabled_json":
    case "invalid_composition_package":
    case "package_file_inventory_mismatch":
    case "unsupported_package_version":
    case "package_file_integrity_failure":
    case "package_contains_credentials":
    case "package_camera_dependency_missing":
    case "package_panorama_file_missing":
    case "package_panorama_record_missing": return t("core.package.invalid");
    default: return t(fallback);
  }
}

class PackageError extends Error {}

async function packageRequest(path: string, fallback: string, init?: RequestInit) {
  const response = await fetch(resolveToposyncUrl(path), { credentials: "same-origin", ...init });
  if (response.ok) return response;
  if (response.status === 401 || response.status === 403) throw new PackageError(i18n.t("core.package.denied"));
  const body: unknown = await response.json().catch(() => null);
  const detail = record(body) ? body.detail : null;
  const code = record(detail)
    ? (Array.isArray(detail.conflicts) ? detail.conflicts[0] : detail.error)
    : detail;
  throw new PackageError(guidance(typeof code === "string" ? code : "", fallback));
}

export function CompositionPackagePanel({ compositionId, onImported }: {
  compositionId: string; onImported: () => Promise<void>;
}): React.ReactElement {
  const { t } = i18n.useI18n();
  const [file, setFile] = useState<File | null>(null);
  const [pipelines, setPipelines] = useState("");
  const [mapping, setMapping] = useState<Record<string, string>>({});
  const [sources, setSources] = useState<string[]>([]);
  const [choices, setChoices] = useState<Choice[]>([]);
  const [preview, setPreview] = useState<Preview | null>(null);
  const [refreshFailed, setRefreshFailed] = useState(false);
  const [busy, setBusy] = useState(false);
  const [error, setError] = useState("");
  const inFlight = useRef(false);

  const canApply = preview && !preview.applied && !preview.conflicts.length
    && sources.every(id => choices.some(choice => choice.id === mapping[id]));

  async function refreshList() {
    try {
      await onImported();
      setRefreshFailed(false);
    } catch {
      setRefreshFailed(true);
    }
  }

  async function download() {
    const response = await packageRequest(
      `/api/compositions/${encodeURIComponent(compositionId)}/package?pipelines=${encodeURIComponent(pipelines)}`,
      "core.package.exportFailure",
    );
    const archive = await response.blob();
    if (!archive.size || archive.type.split(";")[0] !== "application/zip") {
      throw new PackageError(t("core.package.exportFailure"));
    }
    const url = URL.createObjectURL(archive);
    const link = document.createElement("a");
    link.href = url;
    link.download = "composition.zip";
    link.click();
    setTimeout(() => URL.revokeObjectURL(url), 1000);
  }

  async function perform(operation: Operation) {
    if (inFlight.current || (operation === "import" && !canApply)) return;
    inFlight.current = true;
    setBusy(true);
    setError("");
    let fallback = "core.package.exportFailure";
    try {
      if (operation === "export") return await download();
      if (operation === "refresh") return await refreshList();
      if (!file) return;

      // A new review or any import attempt consumes the previous approval, even on failure.
      setPreview(null);
      setRefreshFailed(false);
      // HTTP header values must remain ASCII, including when camera identifiers contain accents.
      const encodedMapping = JSON.stringify(mapping).replace(/[^ -~]/g, character =>
        "\\u" + character.charCodeAt(0).toString(16).padStart(4, "0"));
      const headers: Record<string, string> = {
        "Content-Type": "application/zip", "X-Composition-Mapping": encodedMapping,
      };
      fallback = operation === "import" ? "core.package.uncertain" : "core.package.previewFailure";
      if (operation === "import" && preview) {
        headers["X-Package-Sha256"] = preview.package_sha256;
        headers["X-Destination-Revision"] = preview.destination_revision;
      }
      const response = await packageRequest(`/api/compositions/package/${operation}`, fallback, {
        method: "POST", headers, body: file,
      });
      const result: unknown = await response.json();
      if (!isPreview(result)) throw new PackageError(t(fallback));
      if (operation === "import") {
        if (result.applied !== true || result.conflicts.length || result.composition_id !== preview?.composition_id
            || result.package_sha256 !== preview.package_sha256 || result.destination_revision !== preview.destination_revision) {
          throw new PackageError(t(fallback));
        }
        setPreview(result);
        await refreshList();
        return;
      }
      if (result.applied !== undefined) throw new PackageError(t(fallback));
      const ids = result.sources.map(source => `${source.camera_id}/${source.source_id}`);
      if (new Set(ids).size !== ids.length) throw new PackageError(t(fallback));
      setSources(ids);
      if (ids.length) {
        fallback = "core.package.sourcesFailure";
        const available = await packageRequest("/api/compositions/package/sources", fallback);
        const options: unknown = await available.json();
        if (!Array.isArray(options) || !options.every(item => record(item) && nonempty(item.id) && nonempty(item.name))) {
          throw new PackageError(t(fallback));
        }
        setChoices(options);
      }
      setPreview(result);
    } catch (failure) {
      setError(failure instanceof PackageError ? failure.message : t(fallback));
    } finally {
      inFlight.current = false;
      setBusy(false);
    }
  }

  function issueList(items: string[], title: string, fallback: string) {
    const messages = [...new Set(items.map(issue => guidance(issue, fallback)))];
    return messages.length > 0 && <><strong>{t(title)}</strong><ul>{messages.map(message => <li key={message}>{message}</li>)}</ul></>;
  }

  return <details>
    <summary>{t("core.package.title")}</summary>
    <p className="hint">{t("core.package.policy")}</p>
    <label className="field">
      <span>{t("core.package.pipelines")}</span>
      <input className="input" value={pipelines} disabled={busy} onChange={event => setPipelines(event.target.value)} />
    </label>
    <button type="button" className="chipButton" disabled={busy} onClick={() => void perform("export")}>{t("core.package.export")}</button>
    <label className="field">
      <span>{t("core.package.file")}</span>
      <input type="file" accept=".zip,application/zip" disabled={busy} style={{ maxWidth: "100%" }}
        onChange={event => {
          setFile(event.target.files?.[0] ?? null);
          setPreview(null);
          setMapping({});
          setSources([]);
          setChoices([]);
          setError("");
        }} />
    </label>
    {sources.map(id => <label className="field" key={id}>
      <span style={{ overflowWrap: "anywhere" }}>{id}</span>
      <select className="input" value={mapping[id] ?? ""} disabled={busy || preview?.applied}
        onChange={event => {
          setMapping({ ...mapping, [id]: event.target.value });
          setPreview(null);
          setError("");
        }}>
        <option value="">{t("core.package.choose")}</option>
        {choices.map(choice => <option key={choice.id} value={choice.id}>{choice.name} ({choice.id})</option>)}
      </select>
    </label>)}
    {sources.length > 0 && !busy && !error && !preview?.applied &&
      (!choices.length ? <p>{t("core.package.noSources")}</p> : !preview && <p>{t("core.package.review")}</p>)}
    <div className="rowWrap">
      <button type="button" className="chipButton" disabled={busy || !file} onClick={() => void perform("preview")}>{t("core.package.preview")}</button>
      <button type="button" className="primaryButton" disabled={busy || !canApply}
        onClick={() => void perform("import")}>{t("core.package.apply")}</button>
    </div>
    {preview && <div aria-live="polite" style={{ overflowWrap: "anywhere" }}>
      <p>{t("core.package.composition", { id: preview.composition_id, action: t(`core.package.${preview.composition_action}`) })}</p>
      <p>{t("core.package.files", { created: preview.create_files.length, reused: preview.reuse_files.length })}</p>
      {issueList(preview.conflicts, "core.package.conflicts", "core.package.invalid")}
      {issueList(preview.pending, "core.package.pending", "core.package.warning")}
      {preview.restart_required && <p>{t("core.package.restart")}</p>}
    </div>}
    {error && <p role="alert" style={{ overflowWrap: "anywhere" }}>{error}</p>}
    {preview?.applied && <>
      <p role="status">{t(refreshFailed ? "core.package.refreshFailure" : "core.package.done")}</p>
      {refreshFailed && <button type="button" className="chipButton" disabled={busy}
        onClick={() => void perform("refresh")}>{t("core.package.refresh")}</button>}
    </>}
  </details>;
}
