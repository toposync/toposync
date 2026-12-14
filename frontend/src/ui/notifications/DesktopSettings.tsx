import React, { useEffect, useState } from "react";
import { desktopRequest, Preferences, readPreferences } from "../../util/desktopNotifications";

export function DesktopSettings({ locale }: { locale: string }) {
  const text = (en: string, pt: string) => locale === "pt-BR" ? pt : en;
  const [prefs, setPrefs] = useState<Preferences>();
  const [busy, setBusy] = useState(false);
  const [status, setStatus] = useState("");

  async function request(action: "load" | "save" | "test", next?: Preferences) {
    if (busy) return;
    setBusy(true);
    setStatus("");
    try {
      if (action === "test") {
        await desktopRequest("POST", "/test");
        setStatus(text("Request sent to the system.", "Pedido enviado ao sistema."));
      } else {
        setPrefs(await (action === "save" ? desktopRequest<Preferences>("PUT", "", next) : readPreferences()));
        if (action === "save") setStatus(text("Saved", "Salvo"));
      }
    } catch (error) {
      const code = (error as Error).message;
      setStatus(code === "403" ? text("Reopen Toposync from the desktop icon.", "Reabra o Toposync pelo ícone do aplicativo.")
        : code === "409" ? text("Settings changed. Reload to review them.", "As configurações mudaram. Recarregue para conferir.")
        : code === "429" ? text("Wait five seconds before testing again.", "Aguarde cinco segundos antes de testar novamente.")
        : text("Request failed. Try again.", "Não foi possível concluir. Tente novamente."));
    } finally { setBusy(false); }
  }
  useEffect(() => { void request("load"); }, []);

  return <fieldset className="formSection" aria-disabled={busy} aria-busy={busy}>
    <legend>{text("On this computer", "Neste computador")}</legend>
    <p>{text("Keep Toposync Desktop running. You can close the browser. System permissions and Do Not Disturb apply.",
      "Mantenha o Toposync Desktop ligado. Você pode fechar o navegador. O sistema respeita suas permissões e o modo Não Perturbe.")}</p>
    <label className="formChoice"><input type="checkbox" checked={!!prefs?.enabled} disabled={!prefs}
      onChange={e => prefs && void request("save", { ...prefs, enabled: e.target.checked })} />
      {text("Show notifications on this computer", "Mostrar avisos neste computador")}</label>
    <label className="field"><span>{text("Notifications to receive", "Quais avisos receber")}</span>
      <select className="input" value={prefs?.minimum_priority ?? "high"} disabled={!prefs?.enabled}
        onChange={e => prefs && void request("save", { ...prefs, minimum_priority: e.target.value as Preferences["minimum_priority"] })}>
        <option value="high">{text("High priority only", "Somente alta prioridade")}</option>
        <option value="medium">{text("High and medium", "Alta e média")}</option>
        <option value="low">{text("All except silent", "Todos, exceto silenciosos")}</option>
      </select></label>
    <div className="rowWrap">
      <button type="button" className="chipButton" disabled={!prefs?.enabled} onClick={() => void request("test")}>
        {text("Send test notification", "Enviar aviso de teste")}</button>
      <button type="button" className="chipButton" onClick={() => void request("load")}>{text("Reload", "Recarregar")}</button>
    </div>
    <p role="status" style={{ minHeight: "3lh" }}>{busy ? text("Please wait…", "Aguarde…") : status ||
      text("System permissions are unknown. Send a test to check.", "Não sabemos se o sistema permite avisos. Envie um teste para conferir.")}</p>
  </fieldset>;
}
