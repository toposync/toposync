import React, { useEffect, useState } from "react";
import { requestJson } from "../../util/api";
import { i18n } from "../../util/i18n";

type Readiness = { enabled: boolean; running: boolean; can_start: boolean; ffmpeg_available: boolean };

function readStatus(signal?: AbortSignal) {
  return requestJson<Readiness>("/api/streams/engine/readiness", { signal }, "Streaming status unavailable");
}

export function StreamingSetupNotice(): React.ReactElement | null {
  const { t } = i18n.useI18n();
  const [status, setStatus] = useState<Readiness>();
  const [busy, setBusy] = useState(false);
  const [error, setError] = useState("");
  useEffect(() => {
    const controller = new AbortController();
    readStatus(controller.signal).then(setStatus).catch(() => {});
    return () => controller.abort();
  }, []);

  async function start() {
    setBusy(true);
    setError("");
    try {
      await requestJson("/api/streams/engine/start", { method: "POST" }, "Streaming engine startup failed");
    } catch (failure) {
      const message = failure instanceof Error ? failure.message : "";
      setError(message === "Streaming engine permission denied" ? "permission"
        : message === "Streaming engine port unavailable" ? "port" : "failed");
    } finally {
      try { setStatus(await readStatus()); } catch { /* Keep the last known state for retry. */ }
      setBusy(false);
    }
  }

  if (!status || (status.running && status.ffmpeg_available)) return null;
  return <div className="streamSetupNotice card" role="status">
    {!status.running && <>
      <span>{t(status.enabled ? "core.ui.streams.setup.stopped" : "core.ui.streams.setup.disabled")}</span>
      {status.can_start
        ? <button type="button" className="chipButton" onClick={() => void start()} disabled={busy}>
          {t(busy ? "core.ui.streams.setup.starting" : status.enabled ? "core.ui.streams.setup.retry" : "core.ui.streams.setup.start")}
        </button>
        : <span>{t("core.ui.streams.setup.ask")}</span>}
    </>}
    {!status.ffmpeg_available && <span>{t("core.ui.streams.setup.ffmpeg")}</span>}
    {error && <span role="alert">{t(`core.ui.streams.setup.${error}`)}</span>}
  </div>;
}
