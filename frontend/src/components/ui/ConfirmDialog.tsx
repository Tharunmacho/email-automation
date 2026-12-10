"use client";

import { useCallback, useEffect, useState } from "react";
import { X } from "lucide-react";

import { useModalFocus } from "./useModalFocus";

export interface ConfirmOptions {
  title: string;
  /** What will happen, in a sentence. */
  message?: string;
  confirmLabel?: string;
  cancelLabel?: string;
  /** Styles the confirm button as destructive. */
  danger?: boolean;
}

interface Pending extends ConfirmOptions {
  resolve: (confirmed: boolean) => void;
}

let present: ((pending: Pending) => void) | null = null;

/**
 * The product's replacement for `window.confirm`.
 *
 * The browser's own box ignores the theme, names the site's address instead of
 * the thing being deleted, and cannot say "Delete" on its button. This one is
 * awaited the same way, so a call site changes by one line:
 *
 *   if (!(await confirmDialog({ title: "Delete this claim?", danger: true }))) return;
 *
 * `ConfirmHost` must be mounted once (it is, in the app shell). Without a host
 * the promise resolves false: an action that needs a yes never runs unasked.
 */
export function confirmDialog(options: ConfirmOptions): Promise<boolean> {
  return new Promise((resolve) => {
    if (!present) return resolve(false);
    present({ ...options, resolve });
  });
}

export function ConfirmHost() {
  const [pending, setPending] = useState<Pending | null>(null);

  useEffect(() => {
    present = (next) => setPending((current) => {
      // A second question while one is open cancels the first rather than stacking.
      current?.resolve(false);
      return next;
    });
    return () => {
      present = null;
    };
  }, []);

  const settle = useCallback((confirmed: boolean) => {
    setPending((current) => {
      current?.resolve(confirmed);
      return null;
    });
  }, []);
  const cancel = useCallback(() => settle(false), [settle]);
  const dialogRef = useModalFocus<HTMLDivElement>(Boolean(pending), cancel);

  if (!pending) return null;
  return (
    <div className="modal-overlay active ui-confirm-overlay" onClick={cancel}>
      <div
        ref={dialogRef}
        className="modal-container is-narrow ui-confirm"
        role="alertdialog"
        aria-modal="true"
        aria-labelledby="ui-confirm-title"
        aria-describedby={pending.message ? "ui-confirm-message" : undefined}
        tabIndex={-1}
        onClick={(event) => event.stopPropagation()}
      >
        <div className="modal-header">
          <div>
            <h2 id="ui-confirm-title" className="modal-title">{pending.title}</h2>
            {pending.message && <p id="ui-confirm-message" className="modal-subtitle">{pending.message}</p>}
          </div>
          <button type="button" className="modal-close" aria-label="Cancel" onClick={cancel}><X size={18} /></button>
        </div>
        <div className="modal-footer">
          {/* Cancel takes the first focus: Enter on a destructive question should not destroy. */}
          <button type="button" className="modal-cancel-btn" data-dialog-initial-focus onClick={cancel}>
            {pending.cancelLabel ?? "Cancel"}
          </button>
          <button type="button" className={`modal-submit-btn ${pending.danger ? "is-danger" : ""}`} onClick={() => settle(true)}>
            {pending.confirmLabel ?? "Confirm"}
          </button>
        </div>
      </div>
    </div>
  );
}
