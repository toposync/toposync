import React from "react";
import { createRoot } from "react-dom/client";
import { AutomaticScreen } from "../../../frontend/src/ui/automatic/AutomaticScreen";
import "../../../frontend/src/ui/styles/tokens.base.css";
import "../../../frontend/src/ui/styles/tokens.theme.topo-night.css";
import "../../../frontend/src/ui/styles.css";

document.documentElement.dataset.toposyncTheme = "topo-night";
const ignore = () => {};
createRoot(document.getElementById("root")!).render(
  <AutomaticScreen onOpenPanel={ignore} onOpenFlows={ignore} onOpenProcessingServers={ignore}
    onOpenNotices={ignore} onDirtyChange={ignore} operatorPanels={{}} />
);
