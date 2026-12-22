import React, { useState } from "react";
import { createRoot } from "react-dom/client";
import type { PipelineOperatorPanel } from "@toposync/plugin-api";
import { InteractivePipelineEditor } from "../../../frontend/src/ui/screens/pipelines/InteractivePipelineEditor";
import { i18n } from "../../../frontend/src/util/i18n";
import { activate } from "../../../extensions/home_assistant/ui/src/activate";

i18n.setLocale("en");
const panels: Record<string, PipelineOperatorPanel> = {};
function registerPipelineOperatorPanel(panel: PipelineOperatorPanel) {
  panels[panel.operatorId] = panel;
}
activate({ i18n, registerPipelineOperatorPanel, registerSettingsPanel() {}, registerEditorTool() {}, registerElementType() {} } as any);
let retained: (() => void) | undefined;
let broken = false;
registerPipelineOperatorPanel({
  id: "example", operatorId: "external.analyze",
  renderSummary: config => <span>Threshold {String(config.limit)}</span>,
  render: ({ insertStepAfter, openTelemetry, config, updateConfig }) => {
    if (broken) throw new Error("test panel");
    return <>
      <button disabled={!insertStepAfter} onClick={() => insertStepAfter?.("external.next", { color: "blue" })}>Insert next</button>
      <button onClick={() => { retained = () => insertStepAfter?.("external.next"); }}>Remember</button>
      <button onClick={() => updateConfig({ limit: 4 })}>Edit value</button>
      <button onClick={() => openTelemetry?.({ configKey: "limit", metricId: "external.score",
        label: "Score", value: Number(config.limit) })}>Score history</button>
    </>;
  },
});
registerPipelineOperatorPanel({ id: "after", operatorId: "external.after", placement: "after",
  render: () => <span>Additional information</span> });
const operators = Object.fromEntries([...Object.keys(panels), "external.next"].map(id => [id, {
  id, capabilities: [], inputs: [], outputs: [], defaults: { kept: 5 }, config_schema: {},
}]));
function step(operatorId: string, nodeId: string, config = {}) {
  return { operatorId, uid: "uid_" + nodeId, nodeId, configText: JSON.stringify(config), collapsed: false, showAdvanced: false };
}

function Editor() {
  const [steps, setSteps] = useState([
    step("external.analyze", "first", { limit: 3, opaque: { keep: 1 } }),
    step("external.after", "last", { label: "Original" }),
  ]);
  const [readonly, setReadonly] = useState(false);
  const [metric, setMetric] = useState<unknown>();
  const [enabled, setEnabled] = useState(true);
  return <>
    <button onClick={() => setReadonly(value => !value)}>Toggle lock</button>
    <button onClick={() => setEnabled(value => !value)}>Toggle extension</button>
    <button onClick={() => { broken = true; setSteps([...steps]); }}>Break panel</button>
    <button onClick={() => { broken = false; }}>Repair panel</button>
    <button onClick={() => { setSteps(prev => prev.slice(1)); retained?.(); }}>Remove and insert</button>
    <button onClick={() => retained?.()}>Use retained</button>
    <button onClick={() => setSteps([step("home_assistant.notify", "notify"), step("home_assistant.boolean_state", "state")])}>Actions</button>
    <pre id="steps">{JSON.stringify(steps.map(item => ({ id: item.operatorId, config: JSON.parse(item.configText) })))}</pre>
    <pre id="metric">{JSON.stringify(metric)}</pre>
    <InteractivePipelineEditor operatorsById={operators} camerasIndex={{ cameras: [] }}
      interactiveSteps={steps} setInteractiveSteps={setSteps} interactiveWarning={null} setInteractiveWarning={() => {}}
      interactiveGraph={{ graph: null, error: null }} pipelineName={null} processingServerId="local"
      stepOutputsByNodeId={null} operatorPanels={enabled ? panels : {}} readOnly={readonly} onOpenTelemetryField={setMetric} />
  </>;
}
createRoot(document.getElementById("root")!).render(<Editor />);
