import { useEffect, useState } from "react";

import { i18n } from "../../util/i18n";
import { Icon } from "../Icon";
import "./fileDropNotice.css";

const FILE_DROP_EVENT = "toposync:file-drop";
type Failure = "failed" | "interrupted" | "unlinked";
export type FileDropStatus = "processing" | "finished" | Failure;

// Keep only the outcome across screens. Files and composition data stay in the editor.
export function reportFileDrop(status: FileDropStatus): void {
  window.dispatchEvent(new CustomEvent(FILE_DROP_EVENT, { detail: status }));
}

export function FileDropNotice() {
  const { t } = i18n.useI18n();
  const [pending, setPending] = useState(0);
  const [failure, setFailure] = useState<Failure | null>(null);

  useEffect(() => {
    function update(event: Event) {
      const status = (event as CustomEvent<FileDropStatus>).detail;
      if (status === "processing") {
        setPending(count => count + 1);
        setFailure(null);
      } else if (status === "finished") {
        setPending(count => Math.max(0, count - 1));
      } else if (status === "failed" || status === "unlinked" || status === "interrupted") {
        setFailure(status);
      }
    }
    window.addEventListener(FILE_DROP_EVENT, update);
    return () => window.removeEventListener(FILE_DROP_EVENT, update);
  }, []);

  if (!failure && !pending) return null;
  return (
    <div className="fileDropNotice card">
      {failure && <div role="alert">{t(`core.ui.file_drop.${failure}`)}</div>}
      {pending > 0 && <div role="status" aria-live="polite">{t("core.ui.file_drop.processing")}</div>}
      {failure && <button type="button" className="iconButton" aria-label={t("core.actions.close")}
        onClick={() => setFailure(null)}><Icon name="xmark" /></button>}
    </div>
  );
}
