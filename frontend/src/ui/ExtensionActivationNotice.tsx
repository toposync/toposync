import { useRef, useEffect } from "react";

import { i18n } from "../util/i18n";
import type { useExtensionActivation } from "./useExtensionActivation";

type Notice = ReturnType<typeof useExtensionActivation>["notice"];

export function ExtensionActivationNotice({ issues, retrying, recovered, canRetry, retry, dismiss }: Notice) {
  const { t } = i18n.useI18n();
  const close = useRef<HTMLButtonElement>(null);
  useEffect(() => {
    if (recovered) close.current?.focus();
  }, [recovered]);

  if (!issues.length && !recovered && !retrying) return null;
  return (
    <div className="extensionActivationNotice">
      {retrying || recovered ? (
        <span role="status" aria-live="polite">{t(retrying ? "core.extensions.retrying" : "core.extensions.recovered")}</span>
      ) : (
        <div role="alert">
          {issues.map((issue, index) => (
            <div key={index}>
              {issue.name && <strong>{issue.name} — </strong>}
              {t("core.extensions." + issue.kind)}
            </div>
          ))}
        </div>
      )}
      {(canRetry || retrying) && (
        <button type="button" className="chipButton" aria-disabled={retrying} onClick={retry}>
          {t("core.actions.retry")}
        </button>
      )}
      {recovered && (
        <button ref={close} type="button" className="chipButton" onClick={dismiss}>{t("core.actions.close")}</button>
      )}
    </div>
  );
}
