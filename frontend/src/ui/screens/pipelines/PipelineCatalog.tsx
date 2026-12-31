import React, { useLayoutEffect, useRef, useState } from "react";

import { i18n } from "../../../util/i18n";
import "./pipelineCatalog.css";

export type PipelineRow = {
  name: string;
  label: string;
  enabled: boolean;
  system: boolean;
  cameras: string[];
  server: string;
};

type Props = {
  rows: PipelineRow[];
  create: React.ReactNode;
  onOpen: (name: string) => void;
  onOpenMetrics?: (name?: string) => void;
};

function searchable(value: string): string {
  return value.normalize("NFD").replace(/[\u0300-\u036f]/g, "").toLowerCase();
}

export function PipelineCatalog({ rows, create, onOpen, onOpenMetrics }: Props): React.ReactElement {
  const { t } = i18n.useI18n();
  const list = useRef<HTMLDivElement>(null);
  const searchInput = useRef<HTMLInputElement>(null);
  const [saved] = useState(() => typeof window !== "undefined" && window.history.state?.pipelineCatalog);
  const [search, setSearch] = useState<string>(typeof saved?.search === "string" ? saved.search : "");
  const [status, setStatus] = useState<string>(saved?.status === "enabled" || saved?.status === "disabled" ? saved.status : "all");
  const [expanded, setExpanded] = useState<boolean>(saved?.expanded === true);
  const terms = searchable(search.trim()).split(/\s+/);
  const filtering = Boolean(search.trim()) || status !== "all";
  const results = rows.filter(row => {
    if (status !== "all" && row.enabled !== (status === "enabled")) return false;
    const text = searchable([row.name, row.label, row.server, ...row.cameras].join(" "));
    return terms.every(term => text.includes(term));
  });
  const editable = results.filter(row => !row.system);
  const system = results.filter(row => row.system);
  const showSystem = expanded || filtering;

  const filter = (query: string, nextStatus: string) => {
    setSearch(query);
    setStatus(nextStatus);
    if (list.current) list.current.scrollTop = 0;
  };

  // Keep the camera search and scroll with this history entry, off the URL.
  const remember = (target: string) => {
    window.history.replaceState({
      ...window.history.state,
      pipelineCatalog: { search, status, expanded, target, top: list.current?.scrollTop },
    }, "");
  };
  useLayoutEffect(() => {
    if (!list.current || !saved) return;
    if (Number.isFinite(saved.top)) list.current.scrollTop = saved.top;
    // WebKit can return to this history entry while the save lock still makes the editor inert.
    const screen = list.current.closest(".pipelinesRoot");
    const restore = () => {
      if (screen?.hasAttribute("inert")) {
        observer.observe(screen, { attributeFilter: ["inert"] });
        return;
      }
      observer.disconnect();
      const target = Array.from(document.querySelectorAll<HTMLElement>(".pipelineCatalog [data-flow-action]"))
        .find(button => button.dataset.flowAction === saved.target);
      (target ?? searchInput.current)?.focus({ preventScroll: true });
    };
    const observer = new MutationObserver(restore);
    const frame = requestAnimationFrame(restore);
    return () => {
      observer.disconnect();
      cancelAnimationFrame(frame);
    };
  }, [saved]);

  const renderRow = (row: PipelineRow) => {
    const cameraNames = row.cameras.join(", ") || t("core.ui.pipelines.catalog.no_camera");
    const statusLabel = t(row.enabled ? "core.ui.pipelines.catalog.enabled" : "core.ui.pipelines.catalog.disabled");
    const metricsLabel = t("core.ui.pipelines.catalog.metrics", { name: row.label });
    const openLabel = t("core.ui.pipelines.catalog.open", { name: row.label });
    return (
      <li key={row.name} className="pipelineCatalogRow">
        <button
          type="button"
          className="pipelineCatalogOpen"
          data-flow-action={`open:${row.name}`}
          aria-label={`${openLabel} · ${cameraNames} · ${row.server} · ${statusLabel}${row.system ? " · " + t("core.ui.pipelines.status.read_only") : ""}`}
          onClick={() => { remember(`open:${row.name}`); onOpen(row.name); }}
        >
          <span className="pipelineCatalogName">
            {row.label}
            {row.system && <small>{t("core.ui.pipelines.read_only.badge")}</small>}
          </span>
          <span className="pipelineCatalogCamera">{cameraNames}</span>
          <span className="pipelineCatalogServer">{row.server}</span>
          <span className={`pipelineCatalogStatus${row.enabled ? " isEnabled" : ""}`}>
            <i className={`fa-solid ${row.enabled ? "fa-circle-check" : "fa-circle-pause"}`} aria-hidden="true" />
            {statusLabel}
          </span>
          <i className="fa-solid fa-chevron-right" aria-hidden="true" />
        </button>
        {onOpenMetrics && (
          <button type="button" className="iconButton" title={metricsLabel} aria-label={metricsLabel}
            data-flow-action={`metrics:${row.name}`}
            onClick={() => { remember(`metrics:${row.name}`); onOpenMetrics(row.name); }}>
            <i className="fa-solid fa-chart-line" aria-hidden="true" />
          </button>
        )}
      </li>
    );
  };

  return (
    <section className="pipelineCatalog" onSubmitCapture={() => remember("create")}>
      <div className="pipelineCatalogTools">
        <label className="pipelineCatalogSearch">
          <i className="fa-solid fa-magnifying-glass" aria-hidden="true" />
          <input ref={searchInput} type="search" value={search} className="pipelinesInput" maxLength={200}
            aria-label={t("core.ui.pipelines.catalog.search")} placeholder={t("core.ui.pipelines.catalog.search")}
            onChange={event => filter(event.target.value, status)} />
        </label>
        <select className="pipelinesSelect" aria-label={t("core.ui.pipelines.catalog.status")} title={t("core.ui.pipelines.catalog.status")} value={status}
          onChange={event => filter(search, event.target.value)}>
          <option value="all">{t("core.ui.pipelines.catalog.all")}</option>
          <option value="enabled">{t("core.ui.pipelines.catalog.enabled")}</option>
          <option value="disabled">{t("core.ui.pipelines.catalog.disabled")}</option>
        </select>
        {create}
      </div>
      <div ref={list} className="pipelineCatalogScroll">
        <div className="pipelineCatalogHeading">
          <strong role="status">{t("core.ui.pipelines.catalog.count", { count: editable.length + (showSystem ? system.length : 0) })}</strong>
          <span>{t("core.ui.pipelines.catalog.camera")}</span>
          <span>{t("core.ui.pipelines.catalog.server")}</span>
          <span>{t("core.ui.pipelines.catalog.status")}</span>
          {onOpenMetrics && <button className="pillButton" type="button" data-testid="pipelines-metrics" data-flow-action="all"
            onClick={() => { remember("all"); onOpenMetrics(); }}>
            <i className="fa-solid fa-chart-line" aria-hidden="true" />{t("core.metrics.title")}
          </button>}
        </div>
        <ul>{editable.map(renderRow)}</ul>
        {system.length > 0 && (
          <>
            {filtering ? <h2 className="pipelinesListSeparator">{t("core.ui.pipelines.generated.separator")}</h2> : (
              <button className="pipelinesListSeparator pipelinesListDisclosure" type="button" onClick={() => setExpanded(!expanded)}
                aria-expanded={showSystem} aria-controls="pipelines-generated-list">
                {t("core.ui.pipelines.generated.separator")} ({system.length})
                <i className={`fa-solid ${showSystem ? "fa-chevron-up" : "fa-chevron-down"}`} aria-hidden="true" />
              </button>
            )}
            <ul id="pipelines-generated-list" hidden={!showSystem}>{system.map(renderRow)}</ul>
          </>
        )}
        {!results.length && (
          <div className="pipelineCatalogEmpty" role="status">
            {filtering ? t("core.ui.pipelines.catalog.no_match") : t("core.ui.pipelines.catalog.none")}
            {filtering && <button type="button" className="pillButton" onClick={() => { filter("", "all"); searchInput.current?.focus(); }}>
              {t("core.ui.pipelines.catalog.clear")}
            </button>}
          </div>
        )}
      </div>
    </section>
  );
}
