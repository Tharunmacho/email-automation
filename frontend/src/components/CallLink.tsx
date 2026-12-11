"use client";

import {
  useEffect,
  useId,
  useState,
  useSyncExternalStore,
  type MouseEvent,
  type ReactNode,
} from "react";
import { createPortal } from "react-dom";
import { Check, Copy, X } from "lucide-react";

import { useModalFocus } from "@/components/ui/useModalFocus";
import { getDialCode, type DialCode } from "@/lib/api";

/** A device that dials a tel: link itself: a phone (or tablet), not a computer. */
const DIALS_ITSELF = "(hover: none) and (pointer: coarse)";

function subscribe(onChange: () => void) {
  const query = window.matchMedia(DIALS_ITSELF);
  query.addEventListener("change", onChange);
  return () => query.removeEventListener("change", onChange);
}

function useDialsItself(): boolean {
  return useSyncExternalStore(subscribe, () => window.matchMedia(DIALS_ITSELF).matches, () => false);
}

/** The tel: link a number dials: its digits, with a leading + kept. */
export function telHref(phone: string): string {
  const written = phone.trim();
  return `tel:${written.startsWith("+") ? "+" : ""}${written.replace(/\D/g, "")}`;
}

type Props = {
  phone: string;
  /** Who is being called, for the dialog's title. The number when not given. */
  name?: string | null;
  className?: string;
  title?: string;
  "aria-label"?: string;
  onClick?: (event: MouseEvent<HTMLAnchorElement>) => void;
  children: ReactNode;
};

/**
 * A Call link that works wherever it is pressed.
 *
 * On a phone it dials, as any tel: link does. A computer has nothing to ring
 * anyone with, and that is where the CRM is used (an administrator is never
 * anywhere else), so there it opens a code the phone on the desk reads with its
 * camera to dial the number, the number to copy, and, for a computer that has
 * a calling app (Phone Link, Teams), the plain link as well.
 */
export default function CallLink({ phone, name, className, title, onClick, children, ...rest }: Props) {
  const dialsItself = useDialsItself();
  const [open, setOpen] = useState(false);
  const href = telHref(phone);

  const press = (event: MouseEvent<HTMLAnchorElement>) => {
    onClick?.(event);
    if (dialsItself || event.defaultPrevented) return;
    event.preventDefault();
    setOpen(true);
  };

  return (
    <>
      <a
        className={className}
        href={href}
        title={title}
        aria-label={rest["aria-label"]}
        aria-haspopup={dialsItself ? undefined : "dialog"}
        onClick={press}
      >
        {children}
      </a>
      {open && <CallDialog phone={phone} name={name} href={href} onClose={() => setOpen(false)} />}
    </>
  );
}

function CallDialog({ phone, name, href, onClose }: {
  phone: string;
  name?: string | null;
  href: string;
  onClose: () => void;
}) {
  const number = phone.trim();
  const who = name?.trim() || number;
  const titleId = useId();
  const dialogRef = useModalFocus<HTMLDivElement>(true, onClose);
  const [code, setCode] = useState<DialCode | null>(null);
  const [failed, setFailed] = useState(false);
  const [copied, setCopied] = useState(false);
  const canCopy = typeof navigator !== "undefined" && Boolean(navigator.clipboard);

  useEffect(() => {
    let current = true;
    getDialCode(number).then(
      (found) => { if (current) setCode(found); },
      () => { if (current) setFailed(true); },
    );
    return () => { current = false; };
  }, [number]);

  const copy = () => {
    navigator.clipboard.writeText(number).then(
      () => {
        setCopied(true);
        window.setTimeout(() => setCopied(false), 2000);
      },
      () => undefined,
    );
  };

  const noCode = failed || (code !== null && !code.qr_svg);

  // In a portal, so it covers the screen wherever the link sits. React still
  // passes a click in it up to the link's parents (a table row that opens a
  // drawer), so it stops here. Keys go on: Escape is the dialog's own.
  return createPortal(
    <div
      className="modal-overlay active"
      onClick={(event) => {
        event.stopPropagation();
        onClose();
      }}
    >
      <div
        ref={dialogRef}
        className="modal-container is-narrow call-dialog"
        role="dialog"
        aria-modal="true"
        aria-labelledby={titleId}
        tabIndex={-1}
        onClick={(event) => event.stopPropagation()}
      >
        <div className="modal-header">
          <div>
            <h2 id={titleId} className="modal-title">Call {who}</h2>
            <p className="modal-subtitle">
              This computer can&apos;t ring anyone. Point your phone&apos;s <strong>camera</strong> at the code
              and tap the number it shows: the phone dials it.
            </p>
          </div>
          <button type="button" className="modal-close" aria-label="Close" onClick={onClose}><X size={18} /></button>
        </div>
        <div className="modal-body">
          <div className="phone-pairing">
            {code?.qr_svg ? (
              /* eslint-disable-next-line @next/next/no-img-element -- a data URI from the API, nothing to optimise */
              <img
                className="phone-pairing-code"
                src={code.qr_svg}
                alt={`QR code that dials ${number}`}
                width={180}
                height={180}
              />
            ) : !noCode ? (
              <div className="call-dialog-code is-loading" aria-hidden="true" />
            ) : null}
            <div className="call-dialog-number-block">
              <p className="call-dialog-number">{number}</p>
              {canCopy && (
                <button type="button" className="db-btn" onClick={copy}>
                  {copied ? <Check size={14} aria-hidden="true" /> : <Copy size={14} aria-hidden="true" />}
                  {copied ? "Copied" : "Copy number"}
                </button>
              )}
              <span className="call-dialog-sr-only" role="status">{copied ? "Number copied" : ""}</span>
            </div>
          </div>
          {noCode && <p className="modal-hint">The code could not be made just now: type the number into your phone.</p>}
          <p className="modal-hint">
            Dialled on the work SIM of a phone with PlaceDesk Calls linked, the call is logged in the CRM by itself.
          </p>
        </div>
        <div className="modal-footer">
          <a
            className="modal-cancel-btn call-dialog-here"
            href={href}
            title="Only works when this computer has a calling app, such as Phone Link"
          >
            Call from this computer
          </a>
          <button type="button" className="modal-submit-btn" onClick={onClose}>Done</button>
        </div>
      </div>
    </div>,
    document.body,
  );
}
