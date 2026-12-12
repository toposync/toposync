import { requestJson } from "@toposync/plugin-api";
import { useCallback, useEffect, useRef, useState } from "react";

import { i18n } from "../util/i18n";
import { CONFIGURATION_DIAGNOSTICS_PATH, CONFIGURATION_UNAVAILABLE_EVENT } from "../util/runtimeBasePath";
import "./configurationNotice.css";

type ConfigurationDiagnostics = {
  state: "ok" | "degraded";
  can_manage: boolean;
  last_confirmed_at: string | null;
};

const CHECK_TIMEOUT_MS = 10_000;

type CheckStatus = "idle" | "checking" | "failed" | "recovered";

export function ConfigurationNotice() {
  const { locale, t } = i18n.useI18n();
  const [notice, setNotice] = useState<ConfigurationDiagnostics | null>(null);
  const [status, setStatus] = useState<CheckStatus>("idle");
  const banner = useRef<HTMLDivElement>(null);
  const pending = useRef<{ controller: AbortController; blocked: boolean } | null>(null);

  const check = useCallback(async (blocked = false) => {
    // A blocked write supersedes a check started before the failure. Coalesce simultaneous failures.
    if (pending.current && (!blocked || pending.current.blocked)) return;
    pending.current?.controller.abort();
    const controller = new AbortController();
    pending.current = { controller, blocked };
    const timeout = window.setTimeout(() => controller.abort(), CHECK_TIMEOUT_MS);
    setStatus("checking");
    try {
      const result = await requestJson<ConfigurationDiagnostics>(CONFIGURATION_DIAGNOSTICS_PATH, {
        signal: controller.signal, cache: "no-store",
      });
      if (pending.current?.controller !== controller) return;
      if (result.state === "degraded") {
        setNotice(result);
        setStatus("idle");
      } else if (result.state === "ok") {
        if (banner.current?.contains(document.activeElement)) {
          document.querySelector<HTMLElement>(".appShell")?.focus({ preventScroll: true });
        }
        setStatus(banner.current ? "recovered" : "idle");
        setNotice(null);
      } else {
        throw new Error("Invalid configuration diagnostics");
      }
    } catch (error) {
      if (pending.current?.controller !== controller) return;
      const statusCode = (error as { status?: number })?.status;
      if (statusCode === 401 || statusCode === 403) {
        setNotice(null);
      } else if (blocked) {
        setNotice(previous => previous ?? { state: "degraded", can_manage: false, last_confirmed_at: null });
      }
      setStatus("failed");
    } finally {
      window.clearTimeout(timeout);
      if (pending.current?.controller === controller) pending.current = null;
    }
  }, []);

  useEffect(() => {
    let active = true;
    queueMicrotask(() => { if (active) void check(); });
    const whenVisible = () => { if (!document.hidden) void check(); };
    const whenBlocked = () => {
      if (!banner.current || pending.current) void check(true);
    };
    window.addEventListener(CONFIGURATION_UNAVAILABLE_EVENT, whenBlocked);
    document.addEventListener("visibilitychange", whenVisible);
    return () => {
      active = false;
      pending.current?.controller.abort();
      pending.current = null;
      window.removeEventListener(CONFIGURATION_UNAVAILABLE_EVENT, whenBlocked);
      document.removeEventListener("visibilitychange", whenVisible);
    };
  }, [check]);

  const confirmed = notice?.can_manage === true && notice.last_confirmed_at ? Date.parse(notice.last_confirmed_at) : NaN;
  return (
    <>
      {notice && <div className="configurationNotice" ref={banner}>
        <div>
          <div role="alert">{t(notice.can_manage === true ? "core.ui.configuration.degraded" : "core.ui.configuration.unavailable")}</div>
          {Number.isFinite(confirmed) && <small>{t("core.ui.configuration.confirmed", {
            time: new Date(confirmed).toLocaleString(locale),
          })}</small>}
        </div>
        <button type="button" className="chipButton" aria-disabled={status === "checking"} onClick={() => void check()}>
          {t("core.ui.configuration.check")}
        </button>
      </div>}
      <div className={notice ? "configurationCheck" : "srOnly"} role="status" aria-live="polite">
        {notice && status === "checking" && t("core.ui.configuration.checking")}
        {notice && status === "failed" && t("core.ui.configuration.failed")}
        {!notice && status === "recovered" && t("core.ui.configuration.recovered")}
      </div>
    </>
  );
}
