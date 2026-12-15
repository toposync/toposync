import React, { useEffect, useRef, useState } from "react";
import { getToposyncBasePath } from "@toposync/plugin-api";
import { i18n } from "../util/i18n";
import { documentationUrl } from "../util/documentation";
import { Icon } from "./Icon";
import { navigate } from "./router";
import "./firstSteps.css";

type SpaceFormProps = {
  first?: boolean;
  name: string;
  busy: boolean;
  error: string | null;
  onChange: (value: string) => void;
  onSubmit: () => Promise<void>;
};

export function SpaceForm({ first, name, busy, error, onChange, onSubmit }: SpaceFormProps) {
  const { t } = i18n.useI18n();
  const [touched, setTouched] = useState(false);
  const input = useRef<HTMLInputElement>(null);
  const submitting = useRef(false);
  const retry = first && Boolean(error);
  return <>
    <form className={"compositionsSettingsCreate" + (first && !touched ? " highlightSpaceForm" : "")}
      aria-busy={busy} onPointerDown={() => setTouched(true)} onKeyDown={() => setTouched(true)}
      onSubmit={async event => {
        event.preventDefault();
        if (busy || submitting.current || !name.trim()) return;
        submitting.current = true;
        input.current?.focus({ preventScroll: true });
        try { await onSubmit(); } finally { submitting.current = false; }
      }}>
      <label className="field">
        <span className="label">{t("core.compositions.section.new")}</span>
        <input ref={input} className="input" required value={name} readOnly={busy}
          placeholder={t("core.compositions.new.placeholder")}
          onChange={event => { setTouched(true); onChange(event.target.value); }} />
      </label>
      <button className="primaryButton" type="submit" disabled={busy || !name.trim()}>
        <Icon name={retry ? "rotate-right" : "plus"} />
        <span>{t(retry ? "core.actions.retry" : "core.ui.settings.compositions.create")}</span>
      </button>
    </form>
    {first && <div className="firstSpaceFeedback" role="alert">{error ? t(error) : ""}</div>}
  </>;
}

export function FirstSpacePanel({ children, onLogout }: { children: React.ReactNode; onLogout?: () => void }) {
  const { t, locale, setLocale } = i18n.useI18n();
  return <main className="settingsRoot screenRoot firstSpace">
    <header className="settingsTopbar">
      <span className="settingsTopbarTitle">{t("core.ui.settings.sections.compositions")}</span>
      <select className="input" value={locale} aria-label={t("core.ui.settings.language")}
        onChange={event => setLocale(event.target.value === "pt-BR" ? "pt-BR" : "en")}>
        <option value="pt-BR">Português</option>
        <option value="en">English</option>
      </select>
      {onLogout && <button className="chipButton" type="button" onClick={onLogout}>{t("core.actions.sign_out")}</button>}
    </header>
    <section className="firstSpaceBody">
      <h1>{t("core.ui.settings.compositions.first_title")}</h1>
      {children}
      <a href={documentationUrl(locale, "firstSteps")} target="_blank" rel="noopener noreferrer">
        {t("core.ui.settings.compositions.first_help")} <Icon name="arrow-up-right-from-square" />
      </a>
    </section>
  </main>;
}

export function AccountNotice({ userId, suspended }: { userId: string; suspended?: boolean }) {
  const { locale, t } = i18n.useI18n();
  const scope = getToposyncBasePath() + ":" + userId;
  const key = "toposync.suspendedActivities:" + scope;
  const [dismissed, setDismissed] = useState(() => {
    try { return localStorage.getItem(key) === "1"; } catch { return false; }
  });
  useEffect(() => {
    try { sessionStorage.removeItem("toposync.firstSteps:" + scope); } catch { /* storage unavailable */ }
  }, [scope]);
  function dismiss() {
    setDismissed(true);
    try { localStorage.setItem(key, "1"); } catch { /* keep dismissed until reload */ }
  }
  if (!suspended || dismissed) return null;
  return <aside className="accountNotice card">
    <div role="status">{locale === "pt-BR"
      ? "As atividades anteriores foram pausadas e deixaram de enviar avisos. Crie um fluxo para voltar a receber detecções."
      : "Previous activities are paused and no longer send notifications. Create a flow to receive detections again."}</div>
    <div className="toolbarActions">
      <button className="chipButton" type="button" onClick={() => {
        dismiss();
        navigate("/settings/pipelines");
      }}>{t("core.ui.pipelines.title")}</button>
      <button className="chipButton" type="button" onClick={dismiss}>{locale === "pt-BR" ? "Dispensar" : "Dismiss"}</button>
    </div>
  </aside>;
}
