import React, { useEffect, useRef, useState } from "react";
import type { EditorTool, EditorToolPreparation, EditorToolResource } from "@toposync/plugin-api";
import { i18n, resolveLocalizedString } from "../../util/i18n";
import { Icon } from "../Icon";
import { Modal } from "../Modal";

type Props = {
  tool: EditorTool;
  preferredId?: string;
  requireChoice?: boolean;
  canConfigure?: (panelId: string) => boolean;
  onConfigure?: (panelId: string, params: Record<string, string>) => Promise<void>;
  onChoose: (resource: EditorToolResource, hasAlternatives: boolean) => void;
  onCancel: () => void;
};

export function EditorToolPicker({ tool, preferredId, requireChoice, canConfigure, onConfigure, onChoose, onCancel }: Props) {
  const { t } = i18n.useI18n();
  const [preparation, setPreparation] = useState<EditorToolPreparation>();
  const [status, setStatus] = useState<"loading" | "ready" | "denied" | "failed" | "saving" | "saveFailed">("loading");
  const [showProgress, setShowProgress] = useState(false);
  const [attempt, setAttempt] = useState(0);
  const choose = useRef(onChoose);
  React.useLayoutEffect(() => { choose.current = onChoose; });
  const load = tool.prepare;

  useEffect(() => {
    if (!load) return;
    const controller = new AbortController();
    const { signal } = controller;
    // Fast, unambiguous selections should go directly to placement without flashing a dialog.
    const timer = window.setTimeout(() => setShowProgress(true), 180);
    setStatus("loading");
    void load(signal).then(result => {
      if (signal.aborted) return;
      const ready = preferredId ? result.resources.find(resource => resource.id === preferredId)
        : result.resources.length === 1 ? result.resources[0] : undefined;
      if (ready && !requireChoice) {
        choose.current(ready, result.resources.length > 1);
        return;
      }
      setPreparation(result);
      setStatus("ready");
    }, (error: unknown) => {
      if (signal.aborted) return;
      const code = (error as { status?: number })?.status;
      setStatus(code === 401 || code === 403 ? "denied" : "failed");
    }).finally(() => window.clearTimeout(timer));
    return () => { window.clearTimeout(timer); controller.abort(); };
  }, [attempt, load, preferredId, requireChoice]);

  const settings = preparation?.settings;
  const canOpen = settings && onConfigure && canConfigure?.(settings.panelId);
  const saving = status === "saving";
  const missing = preferredId && !preparation?.resources.some(item => item.id === preferredId);
  async function configure() {
    if (!settings || !onConfigure || !canOpen || saving) return;
    setStatus("saving");
    try {
      await onConfigure(settings.panelId, settings.params ?? {});
      onCancel();
    } catch { setStatus("saveFailed"); }
  }

  const loading = status === "loading";
  const failed = status === "failed";
  const denied = status === "denied" || (preparation?.resources.length === 0 && settings && !canOpen);
  const reason = loading ? t("core.ui.loading") : failed ? t("core.ui.tools.failed")
    : denied ? t("core.ui.tools.denied") : status === "saveFailed" ? t("core.compositions.save.failed")
    : missing && preparation?.resources.length ? t("core.ui.tools.unavailable") : preparation?.message;
  return (
    <Modal open={!loading || showProgress} title={resolveLocalizedString(tool.name)}
      onClose={() => { if (!saving) onCancel(); }} panelStyle={{ width: "min(440px, calc(100vw - 32px))" }}>
      <div className="editorResourcePicker">
        <div role={failed || denied || status === "saveFailed" ? "alert" : "status"}>{reason}</div>
        {Boolean(preparation?.resources.length) && (
          <div className="choiceList">
            {preparation?.resources.map(resource => (
              <button type="button" key={resource.id} className="choiceItem"
                onClick={() => onChoose(resource, preparation.resources.length > 1)}>
                <span className="choiceTitle">{resource.label}</span>
              </button>
            ))}
          </div>
        )}
        <div className="rowWrap">
          {failed && <button type="button" className="primaryButton" onClick={() => setAttempt(prev => prev + 1)}>
            {t("core.actions.retry")}
          </button>}
          {canOpen && !preparation?.resources.length && (
            <button type="button" className="primaryButton" disabled={saving} onClick={() => void configure()}>
              <Icon name="gear" />{settings.label}
            </button>
          )}
          <button type="button" className="chipButton" disabled={saving} onClick={onCancel}>
            {t("core.actions.cancel")}
          </button>
        </div>
      </div>
    </Modal>
  );
}
