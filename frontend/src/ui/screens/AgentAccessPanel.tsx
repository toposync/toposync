import React, { useEffect, useRef, useState } from "react";
import {
  agentBaseUrl, agentKitFilename, agentReferences, validAgentAddress, type AgentAccess, type AgentMode,
} from "../../util/agentAccess";
import { i18n } from "../../util/i18n";
import { Modal } from "../Modal";
import { agentSession, useAgentRecovery } from "./agentRecovery";

export { agentSession, clearAgentSession, hasPendingAgent, hasVolatileAgent } from "./agentRecovery";

type Props = { authMode: string; ownerId: string; active?: boolean };

function Unavailable({ signIn = false }: { signIn?: boolean }) {
  const { t } = i18n.useI18n();
  return (
    <div className="settingsContent">
      <section className="card" tabIndex={-1} role="status" id="agentBlocked">
        <h2 className="settingsHeaderTitle">{t("core.ui.access.agents.direct")}</h2>
        <p className="cardBody">{t(signIn ? "core.ui.access.agents.signin" : "core.ui.access.agents.unavailable")}</p>
      </section>
    </div>
  );
}

export function AgentAccessPanel({ authMode, ownerId, active = true }: Props) {
  const baseUrl = agentBaseUrl(authMode);
  if (!baseUrl) return active ? <Unavailable /> : null;
  const scope = agentSession(authMode, ownerId) ?? "";
  return <AgentManager key={scope} scope={scope} initialAddress={baseUrl} active={active} />;
}

function RevokeDialog({ agent, createdAt, onClose, onConfirm }: {
  agent: AgentAccess; createdAt: string; onClose: () => void; onConfirm: () => void;
}) {
  const { t } = i18n.useI18n();
  const cancel = useRef<HTMLButtonElement>(null);
  // Let the shared modal stack remember the opener before moving focus.
  useEffect(() => { cancel.current?.focus(); }, []);
  return (
    <Modal open title={t("core.ui.access.agents.confirm_revoke")} onClose={onClose}
      panelClassName="agentDialog" bodyClassName="agentDialogBody">
      <div><strong>{agent.label}</strong> <code className="agentReference">#{agent.id}</code></div>
      <p>{[
        t("core.ui.access.agents.created", { date: createdAt }), t(agent.mode ? `core.ui.access.agents.mode_${agent.mode}` : "core.ui.access.agents.read"),
        agent.images && t("core.ui.access.agents.images"), agent.sensitive && t("core.ui.access.agents.sensitive"),
      ].filter(Boolean).join(" · ")}</p>
      <p>{t(agent.expires_at * 1000 <= Date.now() ? "core.ui.access.agents.remove_expired" : "core.ui.access.agents.impact")}
        {agent.sensitive && " " + t("core.ui.access.agents.impact_sensitive")}</p>
      <div className="formActions">
        <button className="chipButton" type="button" onClick={onClose} ref={cancel}>{t("core.actions.cancel")}</button>
        <button className="dangerButton" type="button" onClick={onConfirm}>{t("core.ui.access.agents.confirm")}</button>
      </div>
    </Modal>
  );
}

function AgentManager({ scope, initialAddress, active }: { scope: string; initialAddress: string; active: boolean }) {
  const { t, locale } = i18n.useI18n();
  const [label, setLabel] = useState("");
  const [address, setAddress] = useState(initialAddress);
  const [days, setDays] = useState("30");
  const [mode, setMode] = useState<AgentMode>("operate");
  const [images, setImages] = useState(false);
  const [sensitive, setSensitive] = useState(false);
  const [validate, setValidate] = useState(false);
  const [selected, setSelected] = useState<AgentAccess | null>(null);
  const state = useAgentRecovery(scope, active, () => {
    setLabel("");
    setMode("operate");
    setImages(false);
    setSensitive(false);
    setValidate(false);
  });
  if (!active) return null;
  if (state.blocked) return <Unavailable signIn={state.blocked === "signin"} />;

  const { agents, task, receipt, removal, revoking, issueError, listFailed } = state;
  const references = agentReferences([...(agents ?? []), ...(receipt ? [receipt] : []), ...(removal ? [removal] : [])]);
  const reference = (id: string) => "#" + references.get(id);
  const issued = agents?.find(agent => agent.id === receipt?.id);
  const rowError = removal?.kind === "failed" || removal?.kind === "unknown";
  const busy = task !== null;
  const locked = state.opening || busy || !agents || removal?.kind === "unknown";
  const cannotCreate = locked || state.pendingIssue || listFailed;
  const nameValid = label.trim().length > 0 && Array.from(label.trim()).length <= 80;
  const daysValid = Number.isInteger(Number(days)) && Number(days) >= 1 && Number(days) <= 365;
  const showNameError = validate && !nameValid;
  const showDaysError = validate && !daysValid;
  const validAddress = validAgentAddress(address.trim());
  const local = /^https?:\/\/(?:localhost|127\.\d+\.\d+\.\d+|\[::1\])(?:[/:]|$)/i.test(address.trim());
  const plain = /^http:\/\//i.test(address.trim());
  const date = (seconds: number, withTime = true) => new Date(seconds * 1000).toLocaleString(locale,
    { dateStyle: "medium", timeStyle: withTime ? "medium" : undefined });

  function create(event: React.FormEvent) {
    event.preventDefault();
    if (cannotCreate) return;
    setValidate(true);
    const invalid = !nameValid ? "label" : !daysValid ? "ttl_days" : !validAddress ? "base_url" : null;
    if (invalid) {
      document.getElementById("agent-" + invalid)?.focus();
      return;
    }
    void state.issue({ label: label.trim(), base_url: address.trim(), ttl_days: Number(days), mode, images, sensitive });
  }

  const check = (
    <button type="button" className="chipButton" disabled={busy} onClick={() => void state.refresh()}>
      {t("core.ui.access.agents.check")}
    </button>
  );

  return (
    <div className="accessLayout agentLayout">
      <form className="card agentForm" onSubmit={create} onChange={state.clearError} noValidate autoComplete="off"
        aria-busy={task === "issue" || task === "check"}>
        <header>
          <h2>{t("core.ui.access.agents.create")}</h2>
          <p>{t("core.ui.access.agents.intro")}</p>
        </header>
        <fieldset disabled={busy || state.pendingIssue} className="agentInputs">
          <div className="agentFields">
            <div className="field">
              <label htmlFor="agent-label">{t("core.ui.access.agents.name")}</label>
              <input className="input" id="agent-label" required maxLength={80} placeholder={t("core.ui.access.agents.placeholder")}
                value={label} onChange={event => setLabel(event.target.value)}
                aria-invalid={showNameError || issueError === "label"}
                aria-describedby={issueError === "label" ? "agentFormError" : showNameError ? "agentNameHint" : undefined} />
              {showNameError && <small className="agentInvalid" id="agentNameHint">{t("core.ui.access.agents.invalid_name")}</small>}
            </div>
            <div className="field">
              <label htmlFor="agent-ttl_days">{t("core.ui.access.agents.days")}</label>
              <input className="input" id="agent-ttl_days" type="number" required min={1} max={365} value={days}
                onChange={event => setDays(event.target.value)} aria-invalid={showDaysError || issueError === "ttl_days"}
                aria-describedby={issueError === "ttl_days" ? "agentFormError" : showDaysError ? "agentDaysHint" : undefined} />
              {showDaysError && <small className="agentInvalid" id="agentDaysHint">{t("core.ui.access.agents.invalid_days")}</small>}
            </div>
          </div>
          <div className="field">
            <label htmlFor="agent-base_url">{t("core.ui.access.agents.address")}</label>
            <input className="input" id="agent-base_url" type="url" value={address} maxLength={1024} required spellCheck={false}
              aria-invalid={!validAddress || issueError === "base_url"}
              aria-describedby={issueError === "base_url" ? "agentFormError" : "agentAddressHint"}
              onChange={event => setAddress(event.target.value)} />
            <small id="agentAddressHint" className={validAddress ? "" : "agentInvalid"}>
              {t(!validAddress ? "core.ui.access.agents.invalid_address"
                : local ? "core.ui.access.agents.localhost" : "core.ui.access.agents.address_hint")}
            </small>
          </div>
          {validAddress && plain && <div className="agentMessage agentWarning">{t("core.ui.access.agents.http_warning")}</div>}
          <div className="agentDivider">
            <fieldset className="agentPermissions">
              <legend>{t("core.ui.access.agents.permissions")}</legend>
              <div className="field">
                <select className="input" id="agent-mode" value={mode} aria-label={t("core.ui.access.agents.permissions")}
                  aria-describedby="agentModeHint" onChange={event => {
                    const next = event.target.value as AgentMode;
                    if (next === "full") { setImages(true); setSensitive(true); }
                    setMode(next);
                  }}>
                  <option value="read">{t("core.ui.access.agents.mode_read")}</option>
                  <option value="operate">{t("core.ui.access.agents.mode_operate")}</option>
                  <option value="full">{t("core.ui.access.agents.mode_full")}</option>
                </select>
                <small id="agentModeHint" className={mode === "full" ? "agentWarning" : ""}>
                  {t(mode === "read" ? "core.ui.access.agents.read_included" : mode === "operate"
                    ? "core.ui.access.agents.operate_hint" : "core.ui.access.agents.full_hint")}
                </small>
              </div>
              <label className="agentChoice">
                <input type="checkbox" checked={images} onChange={event => { if (mode === "full") setMode("operate"); setImages(event.target.checked); }}
                  aria-label={t("core.ui.access.agents.images")} aria-describedby="agentImagesHint" />
                <span>{t("core.ui.access.agents.images")}<small id="agentImagesHint">{t("core.ui.access.agents.images_hint")}</small></span>
              </label>
              <label className="agentChoice">
                <input type="checkbox" checked={sensitive} onChange={event => { if (mode === "full") setMode("operate"); setSensitive(event.target.checked); }}
                  aria-label={t("core.ui.access.agents.sensitive")} aria-describedby="agentSensitiveHint" />
                <span>{t("core.ui.access.agents.sensitive")}<small id="agentSensitiveHint">{t("core.ui.access.agents.sensitive_hint")}</small></span>
              </label>
              {sensitive && <div className="agentMessage agentWarning" role="alert">{t("core.ui.access.agents.sensitive_warning")}</div>}
            </fieldset>
          </div>
          {issueError && <div role="alert" className="agentMessage agentBad" id="agentFormError" tabIndex={-1}>
            {t(issueError === "random" ? "core.ui.access.agents.no_random" : "core.ui.access.agents.invalid_request")}
          </div>}
          <button className="primaryButton" type="submit" disabled={cannotCreate}>
            <i className="fa-solid fa-file-arrow-down" aria-hidden="true" />
            {t(task === "issue" ? "core.ui.access.agents.issuing" :
              task === "check" && !revoking ? "core.ui.access.agents.checking" : "core.ui.access.agents.download")}
          </button>
        </fieldset>
        <p className="agentNote"><i className="fa-solid fa-lock" aria-hidden="true" />{t("core.ui.access.agents.secret")}</p>
        {state.volatile && <div role="alert" className="agentMessage agentWarning">{t("core.ui.access.agents.leave")}</div>}
        {receipt && (
          <div className="agentOutcome">
            <div id="agentReceipt" tabIndex={-1} role="status"
              className={`agentMessage ${receipt.kind === "downloaded" ? "agentGood" : "agentWarning"}`}>
              <h3>{t(`core.ui.access.agents.receipt.${receipt.kind}`, { reference: reference(receipt.id) })}</h3>
              <p>{t(`core.ui.access.agents.next.${receipt.kind}`, { file: agentKitFilename(receipt.id) })}</p>
            </div>
            {receipt.kind === "downloaded" && <p>{t("core.ui.access.agents.handoff")}</p>}
            {issued && (receipt.kind === "present" || receipt.kind === "downloaded") && (
              <button type="button" className="chipButton agentRevoke" disabled={locked} onClick={() => setSelected(issued)}
                aria-label={t("core.ui.access.agents.recover_agent", { reference: reference(issued.id) })}>
                {t("core.ui.access.agents.recover")}
              </button>
            )}
            {receipt.kind === "retry" && <button className="chipButton" type="button" disabled={locked}
              onClick={() => void state.issue()}>{t("core.ui.access.agents.retry_same")}</button>}
            {(receipt.kind === "unknown" || receipt.kind === "check" || (receipt.kind === "downloaded" && !issued)) && check}
          </div>
        )}
      </form>

      <section className="card agentList" aria-labelledby="agentListTitle">
        <header>
          <h2 id="agentListTitle">{t("core.ui.access.agents.list")}
            {agents && <span className="agentCount">{agents.length}</span>}
          </h2>
          <button type="button" className="chipButton" disabled={busy} onClick={() => void state.refresh()}>
            <i className="fa-solid fa-rotate" aria-hidden="true" />
            {t(task === "refresh" ? "core.ui.access.agents.refreshing" : "core.actions.refresh")}
          </button>
        </header>
        {busy && task !== "issue" && task !== "revoke" && (
          <p role="status">{t(agents ? "core.ui.access.agents.stale" : "core.ui.loading")}</p>
        )}
        {listFailed && <div role="alert" tabIndex={-1} id="agentListError" className="agentMessage agentBad">
          {t(agents ? "core.ui.access.agents.list_stale" : "core.ui.access.agents.list_failed")}
          {removal?.kind === "unknown" && !agents?.some(agent => agent.id === removal.id) &&
            <div>{t("core.ui.access.agents.revoke_unknown", { reference: reference(removal.id) })} {check}</div>}
        </div>}
        {((removal && !rowError) || state.updated) && <div role="status" tabIndex={-1} id="agentNotice" className="agentMessage agentGood">
          {removal ? t(removal.kind === "revoked" ? "core.ui.access.agents.revoked" : "core.ui.access.agents.absent",
            { reference: reference(removal.id) }) : t("core.ui.access.agents.updated")}
        </div>}
        {agents?.length === 0 && !listFailed && !busy && <div className="agentEmpty">
          <i className="fa-solid fa-key" aria-hidden="true" />
          <h3>{t("core.ui.access.agents.empty")}</h3>
          <p>{t("core.ui.access.agents.empty_hint")}</p>
        </div>}
        {agents?.map(agent => {
          const expired = agent.expires_at * 1000 <= Date.now();
          const ref = reference(agent.id);
          return (
            <article className="agentRow" key={agent.id}>
              <div className="agentDetails">
                <div className="agentIdentity"><h3>{agent.label}</h3><code className="agentReference">{ref}</code></div>
                <div className="agentScopes">
                  <span>{t(agent.mode ? `core.ui.access.agents.mode_${agent.mode}` : "core.ui.access.agents.read")}</span>
                  {agent.images && <span><i className="fa-solid fa-camera" aria-hidden="true" /> {t("core.ui.access.agents.photos")}</span>}
                  {agent.sensitive && <span className="agentWarning"><i className="fa-solid fa-key" aria-hidden="true" /> {t("core.ui.access.agents.credentials")}</span>}
                </div>
                <div className="agentMeta">
                  <span className={expired ? "agentWarning" : ""}>
                    {t(expired ? "core.ui.access.agents.expired" : "core.ui.access.agents.expires", {date: date(agent.expires_at, false)})}
                  </span>
                  <span>{agent.last_used_at === null ? t("core.ui.access.agents.unused")
                    : t("core.ui.access.agents.used", {date: date(agent.last_used_at)})}</span>
                </div>
                <small>{t("core.ui.access.agents.created", { date: date(agent.created_at) })}</small>
              </div>
              <button type="button" className="chipButton agentRevoke" disabled={locked}
                aria-label={t("core.ui.access.agents.revoke_agent", { name: agent.label, reference: ref })}
                onClick={() => setSelected(agent)}>
                {t(revoking === agent.id ? "core.ui.access.agents.revoking" : "core.ui.access.agents.revoke")}
              </button>
              {rowError && removal.id === agent.id && (
                <div className="agentMessage agentBad" id="agentRowError" tabIndex={-1} role="alert">
                  {removal.kind === "unknown"
                    ? <>{t("core.ui.access.agents.revoke_unknown", { reference: ref })} {check}</>
                    : t("core.ui.access.agents.revoke_failed", { reference: ref })}
                </div>
              )}
            </article>
          );
        })}
      </section>
      {selected && <RevokeDialog agent={selected} createdAt={date(selected.created_at)}
        onClose={() => setSelected(null)}
        onConfirm={() => { setSelected(null); void state.revoke(selected.id); }} />}
    </div>
  );
}
