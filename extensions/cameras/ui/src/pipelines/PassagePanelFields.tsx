import React, { useEffect, useId, useState } from "react";
import { requestJson, type HostI18n, type PipelineOperatorPanel } from "@toposync/plugin-api";

export type PanelProps = Parameters<PipelineOperatorPanel["render"]>[0];
export type Translate = HostI18n["t"];
export type NamedPlace = { id: string; name: string };
export type Barrier = NamedPlace & { type: string; automatic: boolean; available: boolean; openings?: NamedPlace[] };

type Resource<T> = { url: string; data?: T; status: "loading" | "ready" | "failed" | "denied" };

export function usePassageResource<T>(url: string) {
  const [resource, setResource] = useState<Resource<T>>({ url: "", status: "loading" });
  const [revision, setRevision] = useState(0);
  useEffect(() => {
    if (!url) return;
    let controller: AbortController | undefined;
    function refresh() {
      controller?.abort();
      const current = new AbortController();
      controller = current;
      // Preserve the last usable options during an ordinary refresh of this scope.
      setResource(previous => ({ url, data: previous.url === url ? previous.data : undefined, status: "loading" }));
      requestJson<T>(url, { signal: current.signal, cache: "no-store" }).then(data => {
        if (!current.signal.aborted) setResource({ url, data, status: "ready" });
      }).catch(error => {
        if (current.signal.aborted) return;
        const status = error.status as number | undefined;
        const denied = status === 401 || status === 403;
        setResource(previous => ({
          url, status: denied ? "denied" : "failed",
          data: denied || status === 404 || previous.url !== url ? undefined : previous.data,
        }));
      });
    }
    refresh();
    window.addEventListener("focus", refresh);
    return () => {
      controller?.abort();
      window.removeEventListener("focus", refresh);
    };
  }, [url, revision]);
  const current = resource.url === url ? resource : { url, status: "loading" as const };
  return {
    ...current,
    refresh: () => setRevision(value => value + 1),
    invalidate: () => {
      setResource({ url, status: "loading" });
      setRevision(value => value + 1);
    },
  };
}

export function LoadStatus({ resource, t }: { resource: ReturnType<typeof usePassageResource>; t: Translate }) {
  return <div role="status" style={{ minHeight: "1.6em" }} className="pipelinesStepHint">
    {resource.url && resource.status !== "ready" && <>
      {t(`ext.cameras.passage.${resource.status === "loading" ? "pending" : resource.status === "denied" ? "accessDenied" : "failed"}`)}
      {resource.status !== "loading" && <> <button type="button" className="chipButton" onClick={resource.refresh}>{t("ext.cameras.passage.retry")}</button></>}
    </>}
  </div>;
}

export function PlaceSelect({ value, choices, select, label, placeholder, t }: {
  value: string; choices?: NamedPlace[]; select: (id: string) => void; label: string; placeholder: string; t: Translate;
}) {
  return <label className="pipelinesLabel"><span>{label}</span>
    <select className="pipelinesSelect" aria-label={label} value={value} onChange={event => select(event.target.value)}>
      <option value="" disabled={Boolean(value)}>{placeholder}</option>
      {value && !choices?.some(choice => choice.id === value) &&
        <option value={value}>{choices ? `${t("ext.cameras.passage.missing")} · ${value}` : value}</option>}
      {choices?.map(choice => <option key={choice.id} value={choice.id}>{choice.name || choice.id}</option>)}
    </select>
  </label>;
}

const categories = ["person", "cat", "dog", "car", "truck", "motorcycle", "bicycle", "bus"];

export function PassageCategories({ config, update, t, inherit = false, maximum = 128 }: {
  config: Record<string, unknown>; update: PanelProps["updateConfig"]; t: Translate; inherit?: boolean; maximum?: number;
}) {
  const selected = Array.isArray(config.categories) ? config.categories.filter((item): item is string => typeof item === "string")
    : inherit ? [] : ["person"];
  const [extra, setExtra] = useState("");
  const id = useId();
  const all = [...new Set([...categories, ...selected])];
  const custom = extra.trim();
  const canAdd = custom.length > 0 && custom.length <= 128 && !selected.includes(custom) && selected.length < maximum;
  function add() {
    if (!canAdd) return;
    update({ categories: [...selected, custom] });
    setExtra("");
  }
  return <fieldset className="formSection">
    <legend>{t("ext.cameras.passage.categories")}</legend>
    <div className="formChoices">{all.map(category => {
      const checked = selected.includes(category);
      const key = ["person", "cat", "dog"].includes(category) ? "ext.cameras.area.category." : "ext.cameras.passage.";
      return <label key={category} className="formChoice"><input type="checkbox" checked={checked}
        disabled={checked ? !inherit && selected.length === 1 : selected.length >= maximum}
        onChange={() => update({ categories: checked ? selected.filter(item => item !== category) : [...selected, category] })} />
        {categories.includes(category) ? t(key + category) : category}
      </label>;
    })}</div>
    <label htmlFor={id} className="pipelinesLabel">{t("ext.cameras.passage.addCategory")}</label>
    <div style={{ display: "flex", gap: "0.5em", flexWrap: "wrap" }}>
      <input id={id} className="pipelinesInput" maxLength={128} value={extra} onChange={event => setExtra(event.target.value)}
        onKeyDown={event => { if (event.key === "Enter") { event.preventDefault(); add(); } }} />
      <button type="button" className="chipButton" disabled={!canAdd} onClick={add}>{t("ext.cameras.passage.add")}</button>
    </div>
    {inherit && <p className="pipelinesStepHint">{t("ext.cameras.passage.inherited")}</p>}
  </fieldset>;
}
