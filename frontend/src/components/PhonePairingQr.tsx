"use client";

import { useCallback, useEffect, useRef, useState } from "react";
import { QrCode, RefreshCw } from "lucide-react";

import { createPhonePairing, getPhonePairing, type PhonePairing } from "@/lib/api";

/**
 * The "Link phone" QR, shared by the Settings panel and the top bar's
 * "Link your phone" dialog so the two cannot drift apart.
 *
 * The QR holds a one-time code (two minutes, single use) that PlaceDesk Calls
 * trades for its own device token, so nobody types a password on the phone.
 * While a code is showing, the CRM asks every two seconds whether the phone
 * has scanned it.
 */

export type PhonePairingState =
  | { kind: "idle" }
  | { kind: "loading" }
  | { kind: "showing"; pairing: PhonePairing }
  | { kind: "linked"; deviceName: string }
  | { kind: "expired" }
  | { kind: "error"; message: string };

const POLL_MS = 2000;

/** Fired on `window` when a phone is linked or signed out, so every control that shows phone state re-checks. */
export const PHONES_CHANGED_EVENT = "placedesk:phones-changed";

export function announcePhonesChanged() {
  window.dispatchEvent(new Event(PHONES_CHANGED_EVENT));
}

function secondsUntil(iso: string, now: number): number {
  return Math.max(0, Math.round((new Date(iso).getTime() - now) / 1000));
}

export interface PhonePairingControls {
  qr: PhonePairingState;
  /** Seconds the showing code has left; 0 when none is showing. */
  left: number;
  /** Ask the CRM for a fresh code, retiring any earlier one. */
  show: () => void;
  /** Stop showing and polling, e.g. when a dialog closes. */
  reset: () => void;
}

export function usePhonePairing(onLinked?: (deviceName: string) => void): PhonePairingControls {
  const [qr, setQr] = useState<PhonePairingState>({ kind: "idle" });
  const [now, setNow] = useState(() => Date.now());
  // Only the newest request may update the screen: a slow earlier one must not
  // put back a code the CRM has already retired.
  const attempt = useRef(0);
  const linkedRef = useRef(onLinked);

  useEffect(() => {
    linkedRef.current = onLinked;
  }, [onLinked]);

  const show = useCallback(() => {
    const mine = ++attempt.current;
    setQr({ kind: "loading" });
    createPhonePairing().then(
      (pairing) => {
        if (attempt.current !== mine) return;
        setNow(Date.now());
        setQr({ kind: "showing", pairing });
      },
      (error: unknown) => {
        if (attempt.current !== mine) return;
        setQr({ kind: "error", message: error instanceof Error ? error.message : "Could not make a QR code." });
      },
    );
  }, []);

  const reset = useCallback(() => {
    attempt.current += 1;
    setQr({ kind: "idle" });
  }, []);

  // While the QR is up: tick the countdown and ask whether the phone has scanned it.
  const pairingId = qr.kind === "showing" ? qr.pairing.pairing_id : null;
  useEffect(() => {
    if (!pairingId) return;
    const tick = window.setInterval(() => setNow(Date.now()), 1000);
    const poll = window.setInterval(() => {
      getPhonePairing(pairingId).then(
        (status) => {
          if (status.status === "linked") {
            setQr({ kind: "linked", deviceName: status.device_name });
            announcePhonesChanged();
            linkedRef.current?.(status.device_name);
          } else if (status.status === "expired") {
            setQr({ kind: "expired" });
          }
        },
        () => undefined, // A missed poll is retried on the next tick.
      );
    }, POLL_MS);
    return () => {
      window.clearInterval(tick);
      window.clearInterval(poll);
    };
  }, [pairingId]);

  const left = qr.kind === "showing" ? secondsUntil(qr.pairing.expires_at, now) : 0;
  return { qr, left, show, reset };
}

/** The code with its countdown, or the button and message that lead to one. */
export function PhonePairingView({ controls }: { controls: PhonePairingControls }) {
  const { qr, left, show } = controls;

  if (qr.kind === "showing" && left > 0) {
    return (
      <div className="phone-pairing">
        {/* eslint-disable-next-line @next/next/no-img-element -- a data URI from the API, nothing to optimise */}
        <img
          className="phone-pairing-code"
          src={qr.pairing.qr_svg}
          alt="QR code that links PlaceDesk Calls to your account"
          width={220}
          height={220}
        />
        <div>
          <p className="phone-pairing-timer">
            Scan within {Math.floor(left / 60)}:{String(left % 60).padStart(2, "0")}
          </p>
          <p className="ds-panel-sub">Works once. Waiting for your phone…</p>
        </div>
      </div>
    );
  }

  return (
    <div className="phone-pairing">
      <div>
        {qr.kind === "linked" && (
          <p className="phone-pairing-linked" role="status">Linked: {qr.deviceName || "your phone"}. You can close this.</p>
        )}
        {(qr.kind === "expired" || (qr.kind === "showing" && left === 0)) && (
          <p className="ds-panel-sub phone-pairing-note">That code expired. Show a new one when the phone is ready.</p>
        )}
        {qr.kind === "error" && <p className="phone-pairing-error" role="alert">{qr.message}</p>}
        <button type="button" className="db-btn" onClick={show} disabled={qr.kind === "loading"}>
          {qr.kind === "idle" || qr.kind === "loading" ? <QrCode size={14} /> : <RefreshCw size={14} />}{" "}
          {qr.kind === "loading" ? "Making a code…" : qr.kind === "idle" ? "Show QR code" : "Show a new QR code"}
        </button>
      </div>
    </div>
  );
}
