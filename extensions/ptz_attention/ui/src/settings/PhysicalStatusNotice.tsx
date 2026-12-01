import React from "react";
import type { HostI18n } from "@toposync/plugin-api";
import type { AttentionSession } from "../types";

export function PhysicalStatusNotice({ session, t }: {
  session: AttentionSession | null;
  t: ReturnType<HostI18n["useI18n"]>["t"];
}): React.ReactElement | null {
  const blocked = session?.state === "FAULT" || Boolean(session?.fault);
  if (session && !blocked && !session.paused) return null;
  return <div className="ptzAttentionNotice" data-tone={blocked ? "danger" : "warning"} role="status">
    <div>{t(`ext.ptz_attention.physical.${!session ? "unavailable" : blocked ? "blocked" : "paused"}`)}</div>
    {session?.fault ? <div>{t(`ext.ptz_attention.reason.${session.fault}`, {}, session.fault.replace(/_/g, " "))}</div> : null}
    <div>{t("ext.ptz_attention.physical.analysis_independent")}</div>
  </div>;
}
