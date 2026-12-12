import React, { useState } from "react";
import { LoadStatus, PassageCategories, PlaceSelect, usePassageResource,
  type Barrier, type NamedPlace, type PanelProps, type Translate } from "./PassagePanelFields";

export function barrierLabel(barrier: Barrier, catalog: Barrier[], t: Translate): string {
  const type = t(barrier.type === "com.toposync.structural.wall" ? "ext.cameras.passage.wall" : "ext.cameras.passage.boundary");
  const name = barrier.name.trim();
  if (!name) return `${type} · ${barrier.id}`;
  const duplicate = catalog.some(other => other.id !== barrier.id && other.name.trim() === name);
  return duplicate ? `${name} · ${type} · ${barrier.id}` : name;
}

export function LineCrossingPanel({ config, updateConfig, i18n, operatorId }: PanelProps) {
  const { t } = i18n.useI18n();
  const label = (key: string) => t(`ext.cameras.passage.${key}`);
  const exposure = operatorId === "camera.passage_exposure";
  const savedComposition = String(config.composition_id || "");
  const savedIds = Array.isArray(config.element_ids) ? config.element_ids.filter((id): id is string => typeof id === "string") : [];
  const [draft, setDraft] = useState<{ base: string; composition: string; choosingSpecific: boolean } | null>(null);
  const editing = draft?.base === savedComposition ? draft : null;
  const composition = editing?.composition ?? savedComposition;
  const switching = composition !== savedComposition;
  const selected = switching ? [] : savedIds;
  const mode = editing?.choosingSpecific || selected.length ? "specific" : switching ? "" : "all";
  const compositions = usePassageResource<{ compositions: NamedPlace[] }>("/api/compositions");
  const barriers = usePassageResource<{ elements: Barrier[] }>(composition ? `/api/cameras/passage-barriers?composition_id=${encodeURIComponent(composition)}` : "");
  const elements = barriers.data?.elements;
  const missing = selected.filter(id => !elements?.some(item => item.id === id));
  const denied = barriers.status === "denied" || compositions.status === "denied";
  const apply = (ids: string[]) => {
    updateConfig({ composition_id: composition, element_ids: ids });
    setDraft(null);
  };
  function chooseMode(value: string) {
    if (value === "all") apply([]);
    else if (value === "specific") setDraft({ base: savedComposition, composition, choosingSpecific: true });
  }
  return <div className="pipelinesOperatorConfigCard">
    <PlaceSelect t={t} value={composition} choices={compositions.data?.compositions} label={label("composition")}
      placeholder={label("chooseComposition")} select={next => setDraft(next === savedComposition ? null : { base: savedComposition, composition: next, choosingSpecific: false })} />
    <label className="pipelinesLabel"><span>{label("scope")}</span>
      <select className="pipelinesSelect" aria-label={label("scope")} value={composition ? mode : ""} disabled={!composition || !elements || denied}
        onChange={event => chooseMode(event.target.value)}>
        <option value="" disabled>{label("selectScope")}</option>
        <option value="all">{label("automatic")}</option>
        <option value="specific">{label("specific")}</option>
      </select>
    </label>
    {composition && mode === "specific" && <fieldset className="formSection" disabled={denied || !elements}>
      <legend>{label("specific")}</legend>
      <div style={{ height: "9rem", overflowY: "auto", overflowWrap: "anywhere" }}>
        {elements?.map(item => {
          const checked = selected.includes(item.id);
          return <label key={item.id} className="formChoice"><input type="checkbox" checked={checked}
            disabled={checked ? selected.length === 1 : !item.available || selected.length >= (exposure ? 1024 : 512)}
            onChange={() => apply(checked ? selected.filter(id => id !== item.id) : [...selected, item.id])} />
            {barrierLabel(item, elements, t)}{!item.available && ` · ${label("geometryUnavailable")}`}{!item.automatic && ` · ${label("manual")}`}
          </label>;
        })}
        {missing.map(id => <label key={id} className="formChoice"><input type="checkbox" checked disabled={!elements || selected.length === 1}
          onChange={() => apply(selected.filter(item => item !== id))} />
          {elements ? `${label("absent")} · ${id}` : id}
        </label>)}
      </div>
      <p className="pipelinesStepHint">{selected.length === 0 ? label("chooseFirst") : selected.length === 1 ? label("lastSelected") : null}</p>
    </fieldset>}
    <PassageCategories config={config} update={updateConfig} t={t} maximum={exposure ? 64 : 128} />
    <p className="pipelinesStepHint">{exposure ? label("exposure") : <>{label("outputs")} {label("trackingHint")}</>}</p>
    {switching && mode === "" && <p role="status" className="pipelinesStepHint">{label("chooseScope")}</p>}
    {elements && !elements.length ? <p role="status">{label("empty")}</p> :
      mode === "all" && elements && !elements.some(element => element.automatic) && <p role="status">{label("emptyAutomatic")}</p>}
    <LoadStatus t={t} resource={compositions.status === "ready" && composition ? barriers : compositions} />
  </div>;
}
