import React, { useState } from "react";
import { createRoot } from "react-dom/client";
import { CaptureBrowser, type CaptureReadingState } from "../../../frontend/src/ui/activity/CaptureBrowser";
import { SpatialActivityButton, SpatialActivityProvider } from "../../../frontend/src/ui/activity/SpatialActivity";
import { LiveCaptures } from "../../../frontend/src/ui/activity/LiveCaptures";
import type { Capture } from "../../../frontend/src/util/captures";
import { i18n } from "../../../frontend/src/util/i18n";
import "../../../frontend/src/ui/styles/tokens.base.css";
import "../../../frontend/src/ui/styles/tokens.theme.topo-night.css";
import "../../../frontend/src/ui/styles.css";
import "@fortawesome/fontawesome-free/css/all.min.css";

(window as any).__TOPOSYNC_PUBLIC_BASE_PATH__ = location.pathname.split("/__fixtures__/")[0];
document.documentElement.dataset.toposyncTheme = "topo-night";
i18n.setLocale("pt-BR");

const timeRange = { createdAfter: 1000, createdBefore: 1900, timezone: "UTC" };

function Harness() {
  const [mode, setMode] = useState<"captures" | "timeline" | "metrics" | "live" | "spatial">("captures");
  const [selection, setSelection] = useState<string | null>(null);
  const [reading] = useState<CaptureReadingState>({});
  const [opened, setOpened] = useState("");
  const [revision, setRevision] = useState(0);
  const [follow, setFollow] = useState(false);
  const [focused, setFocused] = useState("");
  const focus = React.useCallback((item: Capture, expanded: boolean) => {
    setFocused(item.ts + "/" + expanded);
  }, []);
  return <div style={{ height: "100dvh", display: "flex", flexDirection: "column" }}>
    <div><button type="button" onClick={() => setMode("timeline")}>Timeline</button>
      <button type="button" onClick={() => setMode("captures")}>Gallery</button>
      <button type="button" onClick={() => setMode("live")}>Live</button>
      <button type="button" onClick={() => setMode("metrics")}>Metric bin</button>
      <button type="button" onClick={() => setSelection("n1")}>Focus A</button>
      <button type="button" onClick={() => setSelection("n2")}>Focus B</button>
      <button type="button" onClick={() => setSelection("activity")}>Activity</button>
      <button type="button" onClick={() => setSelection(null)}>Clear</button>
      <button type="button" onClick={() => setMode("spatial")}>Spatial</button>
      <button type="button" onClick={() => setRevision(previous => previous + 1)}>Refresh</button>
      <button type="button" onClick={() => setFollow(true)}>Follow link</button>
      <output data-focus={focused}>{opened}</output></div>
    {mode === "spatial" ? <SpatialActivityProvider enabled compositionId="test" elements={[]} elementTypesById={{}}
      activeNotificationId={selection} timeRange={timeRange} live={false} onOpenNotification={setOpened}>
        <SpatialActivityButton />
      </SpatialActivityProvider> : mode === "live" ? <LiveCaptures activeNotificationId={selection} timeRange={timeRange} live={false}
      cameraId="other" onOpenNotification={setOpened} />
      : <CaptureBrowser readingState={reading} mode={mode === "metrics" ? "captures" : mode}
        live={mode !== "metrics"} timeRange={timeRange} activeNotificationId={selection}
        activeNotificationHasSequence={selection === "activity"} notificationFilter={{ priorities: ["high"] }}
        pipelineNames={mode === "metrics" ? ["Entrada norte"] : undefined} embedded={mode === "metrics"}
        refreshRevision={revision} onOpenNotification={id => {
          setOpened(id);
          if (follow) setSelection(id);
        }} onCaptureFocus={focus} />}
  </div>;
}
createRoot(document.getElementById("root")!).render(<Harness />);
