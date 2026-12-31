import React, { useRef, useState } from "react";
import type { NotificationDetailPanel } from "@toposync/plugin-api";
import { i18n } from "../../util/i18n";
import { ActivityView } from "./ActivityView";
import { ActivityHistory } from "./AutomaticNotice";

function objectives(graph: unknown) {
  const nodes = (graph as { nodes?: unknown } | null)?.nodes;
  const result = new Map<string, string>();
  if (Array.isArray(nodes)) {
    for (const node of nodes) {
      const id = node?.config?.objective_id;
      if (node?.operator !== "core.record_occurrence" || typeof id !== "string" || !id.trim()) continue;
      result.set(id, typeof node.config.title === "string" ? node.config.title : "");
    }
  }
  return result;
}

export function PipelineActivityHistory({ graph, name, panels }: {
  graph: unknown; name: string; panels: NotificationDetailPanel[];
}) {
  const items = objectives(graph);
  return <>{Array.from(items, ([id, title]) => (
    <ObjectiveHistory key={id} objectiveId={id} title={title || (items.size > 1 ? id : name)} panels={panels} />
  ))}</>;
}

function ObjectiveHistory({ objectiveId, title, panels }: {
  objectiveId: string; title: string; panels: NotificationDetailPanel[];
}) {
  const { t } = i18n.useI18n();
  const [open, setOpen] = useState(false);
  const [selected, setSelected] = useState("");
  const previous = useRef<HTMLButtonElement | null>(null);
  return <details onToggle={event => {
    setOpen(event.currentTarget.open);
    if (!event.currentTarget.open) setSelected("");
  }}>
    <summary>{t("activity.occurrences.title")} · {title}</summary>
    {open && <div hidden={Boolean(selected)}>
      <ActivityHistory mode="occurrences" objectiveId={objectiveId} place={title}
        onOpen={(item, target) => { previous.current = target; setSelected(item.id); }} />
    </div>}
    {selected && <>
      <button type="button" className="chipButton" autoFocus onClick={() => {
        setSelected("");
        requestAnimationFrame(() => previous.current?.focus());
      }}>{t("activity.back")}</button>
      <ActivityView key={selected} occurrenceId={selected} panels={panels} />
    </>}
  </details>;
}
