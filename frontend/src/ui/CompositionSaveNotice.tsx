import { i18n } from "../util/i18n";
import type { CompositionSession } from "./compositionSession";
import "./compositionSaveNotice.css";

export function CompositionSaveNotice({ session }: { session: CompositionSession }) {
  const { t } = i18n.useI18n();
  const { saveState, transitionPending } = session.getSnapshot();
  if (saveState === "saved" || saveState === "dirty" || saveState === "saving") {
    return <div className="srOnly" role="status">
      {transitionPending || saveState === "saving" ? t("core.ui.settings.saving") :
        saveState === "dirty" ? t("core.ui.settings.unsaved_changes") : t("core.ui.settings.changes_saved")}
    </div>;
  }
  const uncertain = saveState === "uncertain";
  return <div className="compositionSaveNotice">
    <div role="alert">{t("core.compositions.save." + saveState)}</div>
    <button type="button" className="chipButton" onClick={() => {
      const target = document.querySelector<HTMLElement>("canvas.viewportCanvas") ?? document.querySelector<HTMLElement>(".appShell");
      target?.focus({ preventScroll: true });
      if (uncertain) session.checkActive();
      else session.retrySave();
    }}>
      {t(uncertain ? "core.ui.configuration.check" : "core.compositions.save.retry")}
    </button>
  </div>;
}
