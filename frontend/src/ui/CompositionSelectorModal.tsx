import React, { useEffect, useLayoutEffect, useMemo, useRef, useState } from "react";

import type { Composition, CompositionSummary } from "../util/api";
import { i18n } from "../util/i18n";
import { compositionErrorKey } from "./compositionSession";
import { Modal } from "./Modal";
import { useCompositionPositions } from "./geographic/useCompositionPositions";
import { Icon } from "./Icon";
import { CompositionPackagePanel } from "./CompositionPackagePanel";

type Props = {
  canManage?: boolean;
  open: boolean;
  compositions: CompositionSummary[];
  activeCompositionId: string;
  onClose: () => void;
  requirePosition?: boolean;
  onPosition?: (id: string) => Promise<void>;
  onActivate: (compositionId: string) => Promise<Composition>;
  onCreate: (name: string) => Promise<Composition>;
  onRename: (compositionId: string, name: string) => Promise<Composition>;
  onDelete: (compositionId: string) => Promise<void>;
  onImported: () => Promise<void>;
};

export function CompositionSelectorModal({
  canManage = true,
  open,
  compositions,
  activeCompositionId,
  onClose,
  onActivate,
  onCreate,
  onRename,
  onDelete,
  onImported,
  onPosition,
  requirePosition = false,
}: Props): React.ReactElement | null {
  const { t } = i18n.useI18n();
  const [newName, setNewName] = useState("");
  const [editingId, setEditingId] = useState<string | null>(null);
  const [editingName, setEditingName] = useState("");
  const [confirmDeleteId, setConfirmDeleteId] = useState<string | null>(null);
  const [busy, setBusy] = useState(false);
  const [error, setError] = useState<string | null>(null);

  const actionFocus = useRef<HTMLElement | null>(null);
  const startAction = (trigger: HTMLElement) => {
    // A pointer click in WebKit can leave focus on the dialog instead of the button.
    actionFocus.current = trigger;
    setBusy(true);
    setError(null);
  };
  useLayoutEffect(() => {
    if (!open || busy) return;
    if (error && actionFocus.current?.isConnected) actionFocus.current.focus({ preventScroll: true });
    actionFocus.current = null;
  }, [open, busy, error]);

  const positions = useCompositionPositions(open);
  const canDelete = compositions.length > 1;

  const sorted = useMemo(
    () => [...compositions].sort((a, b) => a.name.localeCompare(b.name)),
    [compositions],
  );

  useEffect(() => {
    if (!open) return;
    setError(null);
    setConfirmDeleteId(null);
    setEditingId(null);
    setEditingName("");
  }, [open]);

  async function handleCreate(trigger: HTMLElement) {
    const name = newName.trim();
    if (!name || busy) return;
    startAction(trigger);
    try {
      await onCreate(name);
      setNewName("");
      onClose();
    } catch (err) {
      setError(t(compositionErrorKey(err, "core.compositions.error.create")));
    } finally {
      setBusy(false);
    }
  }

  async function handleActivate(compositionId: string, trigger: HTMLElement) {
    if (busy) return;
    if (requirePosition && positions?.[compositionId] === false) {
      setError(t("core.map.selection_unpositioned", { name: compositions.find(item => item.id === compositionId)?.name ?? "" }));
      return;
    }
    if (compositionId === activeCompositionId) {
      onClose();
      return;
    }
    startAction(trigger);
    try {
      await onActivate(compositionId);
      onClose();
    } catch (err) {
      setError(t(compositionErrorKey(err, "core.compositions.error.activate")));
    } finally {
      setBusy(false);
    }
  }

  async function handlePosition(id: string, trigger: HTMLElement) {
    if (busy || !onPosition) return;
    startAction(trigger);
    try {
      await onPosition(id);
      onClose();
    } catch (error) {
      setError(t(compositionErrorKey(error, "core.map.activation_failed")));
    } finally {
      setBusy(false);
    }
  }

  async function handleRename(compositionId: string, trigger: HTMLElement) {
    const name = editingName.trim();
    if (!name || busy) return;
    startAction(trigger);
    try {
      await onRename(compositionId, name);
      setEditingId(null);
      setEditingName("");
    } catch (err) {
      setError(t(compositionErrorKey(err, "core.compositions.error.rename")));
    } finally {
      setBusy(false);
    }
  }

  async function handleDelete(compositionId: string, trigger: HTMLElement) {
    if (busy) return;
    startAction(trigger);
    try {
      await onDelete(compositionId);
      setConfirmDeleteId(null);
      setEditingId(null);
      setEditingName("");
    } catch (err) {
      setError(t(compositionErrorKey(err, "core.compositions.error.delete")));
    } finally {
      setBusy(false);
    }
  }

  if (!open) return null;

  return (
    <Modal open={open} title={t("core.compositions.modal.title")} onClose={onClose}>
      {canManage && <>
        <div className="modalSectionTitle">{t("core.compositions.section.new")}</div>
        <div className="compositionCreateRow">
          <input
            className="input"
            aria-label={t("core.compositions.section.new")}
            value={newName}
            placeholder={t("core.compositions.new.placeholder")}
            onChange={(e) => setNewName(e.target.value)}
            onKeyDown={(e) => {
              if (e.key === "Enter") void handleCreate(e.currentTarget);
            }}
            disabled={busy}
          />
          <button
            className="iconButton iconButtonPrimary"
            type="button"
            onClick={(e) => void handleCreate(e.currentTarget)}
            aria-label={t("core.compositions.aria.create")}
            disabled={busy || !newName.trim()}
          >
            <Icon name="plus" />
          </button>
        </div>

        <div className="sectionDivider" />

        <CompositionPackagePanel compositionId={activeCompositionId} onImported={onImported} />
        <div className="sectionDivider" />
      </>}

      <div className="modalSectionTitle">{t("core.compositions.section.list")}</div>
      <div className="compositionList">
        {sorted.map((c) => {
          const isActive = c.id === activeCompositionId;
          const isEditing = editingId === c.id;
          const isConfirmingDelete = confirmDeleteId === c.id;

          if (isEditing) {
            return (
              <div className="compositionRow" key={c.id}>
                <div className="compositionMain">
                  <input
                    className="input"
                    value={editingName}
                    onChange={(e) => setEditingName(e.target.value)}
                    onKeyDown={(e) => {
                      if (e.key === "Enter") void handleRename(c.id, e.currentTarget);
                      if (e.key === "Escape") {
                        setEditingId(null);
                        setEditingName("");
                      }
                    }}
                    disabled={busy}
                    autoFocus
                  />
                </div>
                <div className="compositionActions">
                  <button
                    className="iconButton iconButtonPrimary"
                    type="button"
                    onClick={(e) => void handleRename(c.id, e.currentTarget)}
                    aria-label={t("core.compositions.aria.save_name")}
                    disabled={busy || !editingName.trim()}
                  >
                    <Icon name="check" />
                  </button>
                  <button
                    className="iconButton"
                    type="button"
                    onClick={() => {
                      setEditingId(null);
                      setEditingName("");
                    }}
                    aria-label={t("core.compositions.aria.cancel")}
                    disabled={busy}
                  >
                    <Icon name="xmark" />
                  </button>
                </div>
              </div>
            );
          }

          const mainLabel = isConfirmingDelete ? t("core.compositions.delete_confirm", { name: c.name }) : c.name;

          return (
            <div className="compositionRow" key={c.id}>
              <button
                className={`compositionSelectButton${isActive ? " isActive" : ""}${
                  isConfirmingDelete ? " isDanger" : ""
                }`}
                type="button"
                onClick={(e) => void handleActivate(c.id, e.currentTarget)}
                disabled={busy || isConfirmingDelete || !canManage}
              >
                <span className="compositionName">{mainLabel}{!isConfirmingDelete && positions?.[c.id] !== undefined && <small className="compositionPositionStatus">{t(positions[c.id] ? "core.map.positioned" : "core.map.not_positioned")}</small>}</span>
                {isActive && !isConfirmingDelete ? (
                  <span className="compositionBadge">
                    <Icon name="check" />
                  </span>
                ) : null}
              </button>

              <div className="compositionActions">
                {onPosition && (canManage || isActive) && !isConfirmingDelete && <button type="button" className="iconButton" disabled={busy} aria-label={`${t("core.map.position")}: ${c.name}`} title={t("core.map.position")}
                  onClick={(e) => void handlePosition(c.id, e.currentTarget)}><Icon name="map-location-dot" /></button>}
                {!canManage ? null : isConfirmingDelete ? (
                  <>
                    <button
                      className="iconButton"
                      type="button"
                      onClick={() => setConfirmDeleteId(null)}
                      aria-label={t("core.compositions.aria.cancel_delete")}
                      disabled={busy}
                    >
                      <Icon name="xmark" />
                    </button>
                    <button
                      className="iconButton iconButtonDanger"
                      type="button"
                      onClick={(e) => void handleDelete(c.id, e.currentTarget)}
                      aria-label={t("core.compositions.aria.confirm_delete")}
                      disabled={busy}
                    >
                      <Icon name="trash" />
                    </button>
                  </>
                ) : (
                  <>
                    <button
                      className="iconButton"
                      type="button"
                      onClick={() => {
                        setEditingId(c.id);
                        setEditingName(c.name);
                        setConfirmDeleteId(null);
                        setError(null);
                      }}
                      aria-label={t("core.compositions.aria.rename")}
                      disabled={busy}
                    >
                      <Icon name="pen-to-square" />
                    </button>
                    <button
                      className="iconButton iconButtonDanger"
                      type="button"
                      onClick={() => {
                        if (!canDelete) return;
                        setConfirmDeleteId(c.id);
                        setEditingId(null);
                        setEditingName("");
                        setError(null);
                      }}
                      aria-label={t("core.compositions.aria.delete")}
                      disabled={busy || !canDelete}
                      title={!canDelete ? t("core.compositions.cannot_delete_last") : undefined}
                    >
                      <Icon name="trash" />
                    </button>
                  </>
                )}
              </div>
            </div>
          );
        })}
      </div>

      {error ? (
        <div className="errorText" role="alert">
          {error}
        </div>
      ) : null}
    </Modal>
  );
}
