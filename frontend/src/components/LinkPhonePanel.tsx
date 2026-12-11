"use client";

import { useCallback, useEffect, useState } from "react";
import { Loader2, RefreshCw, Smartphone, Unlink } from "lucide-react";

import { PhoneAppDownload } from "@/components/PhoneAppQr";
import { PhonePairingView, announcePhonesChanged, usePhonePairing } from "@/components/PhonePairingQr";
import { confirmDialog } from "@/components/ui/ConfirmDialog";
import { formatDateFull } from "@/lib/format";
import { listLinkedPhones, signOutPhone, type LinkedPhone } from "@/lib/api";

/** "Never used", "Active just now", "Last used 2 days ago". */
function lastSeen(iso: string | null): string {
  if (!iso) return "Never used";
  const seen = new Date(iso);
  if (Number.isNaN(seen.getTime())) return "Never used";
  const minutes = Math.round((Date.now() - seen.getTime()) / 60000);
  if (minutes < 1) return "Active just now";
  if (minutes < 60) return `Last used ${minutes} minute${minutes === 1 ? "" : "s"} ago`;
  const hours = Math.round(minutes / 60);
  if (hours < 24) return `Last used ${hours} hour${hours === 1 ? "" : "s"} ago`;
  const days = Math.round(hours / 24);
  if (days === 1) return "Last used yesterday";
  if (days < 30) return `Last used ${days} days ago`;
  return `Last used on ${formatDateFull(seen)}`;
}

/**
 * Links the PlaceDesk Calls app to this account with a one-time QR (see
 * `PhonePairingQr`), and lists this user's phones so a lost one can be signed
 * out from here.
 */
export default function LinkPhonePanel({ userId, isAdmin = false }: { userId: string; isAdmin?: boolean }) {
  const [phones, setPhones] = useState<LinkedPhone[] | null>(null);
  /** A failed read is not "no phone linked": it gets its own state and a retry. */
  const [loadFailed, setLoadFailed] = useState(false);
  const [busyId, setBusyId] = useState<string | null>(null);

  const loadPhones = useCallback(() => {
    listLinkedPhones().then(
      (body) => {
        setPhones(body.items.filter((phone) => phone.user_id === userId && !phone.revoked));
        setLoadFailed(false);
      },
      () => setLoadFailed(true),
    );
  }, [userId]);

  useEffect(loadPhones, [loadPhones]);

  const pairing = usePhonePairing(loadPhones);

  const signOut = async (phone: LinkedPhone) => {
    if (busyId) return;
    const confirmed = await confirmDialog({
      title: `Unlink ${phone.device_name || "this phone"}?`,
      message: "It is signed out of the CRM and stops sending calls. You can link it again with a new QR code.",
      confirmLabel: "Unlink phone",
      danger: true,
    });
    if (!confirmed) return;
    setBusyId(phone.id);
    const done = () => {
      setBusyId(null);
      loadPhones();
      announcePhonesChanged();
    };
    signOutPhone(phone.id).then(done, done);
  };

  return (
    <section className="ds-panel" aria-labelledby="settings-phone-title">
      <div className="ds-panel-head is-split">
        <div>
          <h2 id="settings-phone-title" className="ds-panel-title">Link phone</h2>
          <p className="ds-panel-sub">
            Open PlaceDesk Calls on your work phone, tap <strong>Scan QR from the CRM</strong> and point it at the code.
            Your calls then reach the CRM, and your candidates and tasks appear on the phone.
          </p>
        </div>
        <span className="settings-account-icon" aria-hidden="true"><Smartphone size={19} /></span>
      </div>

      <PhonePairingView controls={pairing} />
      <PhoneAppDownload isAdmin={isAdmin} />

      <div className="settings-account-foot settings-phone-list">
        <span>Your linked phones</span>
        {loadFailed && (phones === null || phones.length === 0) ? (
          <span className="settings-phone-error" role="alert">
            Could not load your linked phones.
            <button type="button" className="ds-ghost-btn is-sm" onClick={loadPhones}>
              <RefreshCw size={13} /> Try again
            </button>
          </span>
        ) : phones === null ? (
          <span className="ds-panel-sub">Loading…</span>
        ) : phones.length === 0 ? (
          <span className="ds-panel-sub">No phone linked yet.</span>
        ) : (
          phones.map((phone) => (
            <div key={phone.id} className="settings-phone-row">
              <Smartphone size={14} />
              <span>
                {phone.device_name || "Phone"} · {lastSeen(phone.last_seen_at)}
              </span>
              <button
                type="button"
                className="ds-ghost-btn is-sm is-danger is-quiet-danger"
                disabled={busyId !== null}
                onClick={() => void signOut(phone)}
              >
                {busyId === phone.id ? <Loader2 size={13} className="icon-spin" /> : <Unlink size={13} />}
                {busyId === phone.id ? "Unlinking…" : "Unlink phone"}
              </button>
            </div>
          ))
        )}
      </div>
    </section>
  );
}
