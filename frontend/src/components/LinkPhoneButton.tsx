"use client";

import { useCallback, useEffect, useState } from "react";
import { createPortal } from "react-dom";
import { Smartphone, X } from "lucide-react";

import { PhoneAppDownload } from "@/components/PhoneAppQr";
import { PHONES_CHANGED_EVENT, PhonePairingView, usePhonePairing } from "@/components/PhonePairingQr";
import { useModalFocus } from "@/components/ui/useModalFocus";
import { listLinkedPhones } from "@/lib/api";

/**
 * "Link your phone", in the top bar for as long as the signed-in person has no
 * phone linked. It opens straight onto the QR (the same one as Settings), and
 * goes away once a phone is linked, here or anywhere else.
 */
export default function LinkPhoneButton({ userId, isAdmin = false }: { userId: string; isAdmin?: boolean }) {
  // null until known; also when the CRM could not say, so a failed check never nags.
  const [linked, setLinked] = useState<boolean | null>(null);
  const [open, setOpen] = useState(false);
  const pairing = usePhonePairing();
  const { show, reset, qr } = pairing;

  const check = useCallback(() => {
    listLinkedPhones().then(
      (body) => setLinked(body.items.some((phone) => phone.user_id === userId && !phone.revoked)),
      () => setLinked(null),
    );
  }, [userId]);

  // Re-checked when this tab links or signs out a phone, and on coming back to
  // the tab, in case it was linked from another one.
  useEffect(() => {
    check();
    window.addEventListener(PHONES_CHANGED_EVENT, check);
    window.addEventListener("focus", check);
    return () => {
      window.removeEventListener(PHONES_CHANGED_EVENT, check);
      window.removeEventListener("focus", check);
    };
  }, [check]);

  const close = useCallback(() => {
    setOpen(false);
    reset();
  }, [reset]);
  const dialogRef = useModalFocus<HTMLDivElement>(open, close);

  const openDialog = () => {
    setOpen(true);
    show();
  };

  return (
    <>
      {linked === false && (
        <button
          type="button"
          className="topbar-link-phone"
          onClick={openDialog}
          aria-label="Link your phone"
          title="Link PlaceDesk Calls on your work phone"
        >
          <Smartphone size={16} strokeWidth={1.7} aria-hidden="true" />
          <span>Link your phone</span>
        </button>
      )}

      {/* The top bar's backdrop-filter traps fixed descendants; portal the dialog so its overlay fills the viewport. */}
      {open && createPortal(
        <div className="modal-overlay active" onClick={close}>
          <div
            ref={dialogRef}
            className="modal-container is-narrow link-phone-dialog"
            role="dialog"
            aria-modal="true"
            aria-labelledby="link-phone-title"
            tabIndex={-1}
            onClick={(event) => event.stopPropagation()}
          >
            <div className="modal-header">
              <div>
                <h2 id="link-phone-title" className="modal-title">Link your phone</h2>
                <p className="modal-subtitle">
                  Open PlaceDesk Calls on your work phone, tap <strong>Scan QR from the CRM</strong> and point it at the code.
                </p>
              </div>
              <button type="button" className="modal-close" aria-label="Close" onClick={close}><X size={18} /></button>
            </div>
            <div className="modal-body">
              <PhonePairingView controls={pairing} />
              <p className="modal-hint">
                Your work-SIM calls then reach the CRM, and your candidates and callbacks appear on the phone.
                You can sign a phone out later in Profile &amp; settings.
              </p>
              <PhoneAppDownload isAdmin={isAdmin} />
            </div>
            <div className="modal-footer">
              <button type="button" className={qr.kind === "linked" ? "modal-submit-btn" : "modal-cancel-btn"} onClick={close}>
                {qr.kind === "linked" ? "Done" : "Not now"}
              </button>
            </div>
          </div>
        </div>,
        document.body,
      )}
    </>
  );
}
