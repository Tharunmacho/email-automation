"use client";

import { useCallback, useEffect, useRef, useState } from "react";
import { ChevronDown, Download, Loader2, RefreshCw, Smartphone, Upload } from "lucide-react";

import { formatDateFull } from "@/lib/format";
import { getPhoneAppInfo, uploadPhoneApp, type PhoneAppInfo } from "@/lib/api";

/**
 * The PlaceDesk Calls app itself, handed out by the CRM.
 *
 * Everyone signed in can show a QR that a phone's camera opens: an install page
 * on this CRM whose button downloads the APK (no sign-in, as the phone has no
 * session yet; the app only signs in with the "Link phone" QR). An administrator
 * uploads each new release in Settings, and the same QR serves it at once.
 */

type Load =
  | { kind: "loading" }
  | { kind: "ready"; info: PhoneAppInfo }
  | { kind: "error"; message: string };

function usePhoneApp() {
  const [load, setLoad] = useState<Load>({ kind: "loading" });
  const fetchInfo = useCallback(() => {
    getPhoneAppInfo().then(
      (info) => setLoad({ kind: "ready", info }),
      (error: unknown) => setLoad({ kind: "error", message: error instanceof Error ? error.message : "Could not reach the CRM." }),
    );
  }, []);
  useEffect(fetchInfo, [fetchInfo]);
  const reload = useCallback(() => {
    setLoad({ kind: "loading" });
    fetchInfo();
  }, [fetchInfo]);
  return { load, setLoad, reload };
}

function megabytes(size: number | undefined): string {
  return size ? `${(size / 1_000_000).toFixed(1)} MB` : "";
}

function uploadedOn(iso: string | undefined): string {
  const date = iso ? new Date(iso) : null;
  return date && !Number.isNaN(date.getTime()) ? formatDateFull(date) : "";
}

/** "Don't have the app yet?", opening onto the QR that downloads it. */
export function PhoneAppDownload({ isAdmin = false }: { isAdmin?: boolean }) {
  const [open, setOpen] = useState(false);

  return (
    <div className="phone-app-download">
      <button
        type="button"
        className="ds-ghost-btn is-sm phone-app-toggle"
        aria-expanded={open}
        onClick={() => setOpen((value) => !value)}
      >
        <Download size={13} /> {open ? "Hide the download QR" : "No app on the phone yet? Get it here"}
        <ChevronDown size={13} className={open ? "is-flipped" : undefined} aria-hidden="true" />
      </button>
      {open && <PhoneAppQr isAdmin={isAdmin} />}
    </div>
  );
}

function PhoneAppQr({ isAdmin }: { isAdmin: boolean }) {
  const { load, reload } = usePhoneApp();

  if (load.kind === "loading") {
    return <p className="ds-panel-sub phone-app-body">Loading…</p>;
  }
  if (load.kind === "error") {
    return (
      <p className="phone-pairing-error phone-app-body" role="alert">
        Could not load the app&apos;s QR: {load.message}{" "}
        <button type="button" className="ds-ghost-btn is-sm" onClick={reload}><RefreshCw size={13} /> Try again</button>
      </p>
    );
  }
  const { info } = load;
  if (!info.available) {
    return (
      <p className="ds-panel-sub phone-app-body">
        The app isn&apos;t on the CRM yet.{" "}
        {isAdmin ? "Upload it under PlaceDesk Calls app in Profile & settings." : "Ask your administrator to upload it."}
      </p>
    );
  }
  return (
    <div className="phone-pairing phone-app-body">
      {info.qr_svg && (
        /* eslint-disable-next-line @next/next/no-img-element -- a data URI from the API, nothing to optimise */
        <img
          className="phone-pairing-code"
          src={info.qr_svg}
          alt="QR code that opens the PlaceDesk Calls download page"
          width={180}
          height={180}
        />
      )}
      <div className="phone-app-steps">
        <p className="phone-pairing-timer">PlaceDesk Calls {info.version}</p>
        <p className="ds-panel-sub">
          Scan this with the phone&apos;s <strong>camera</strong>, tap <strong>Download for Android</strong> and install it.
          Then open the app and link it with the QR above.
        </p>
        {info.page_url && (
          <p className="ds-panel-sub">
            Or open <a href={info.page_url} target="_blank" rel="noreferrer">{info.page_url.replace(/^https?:\/\//, "")}</a> on the phone.
          </p>
        )}
      </div>
    </div>
  );
}

/** Settings, administrators only: the version phones get, and the upload of a new one. */
export function PhoneAppReleasePanel() {
  const { load, setLoad, reload } = usePhoneApp();
  const [busy, setBusy] = useState(false);
  const [notice, setNotice] = useState<{ ok: boolean; text: string } | null>(null);
  const input = useRef<HTMLInputElement>(null);

  const send = (file: File) => {
    setBusy(true);
    setNotice(null);
    uploadPhoneApp(file).then(
      (info) => {
        setLoad({ kind: "ready", info });
        setNotice({ ok: true, text: `Version ${info.version} is now what phones download from the QR.` });
      },
      (error: unknown) => setNotice({ ok: false, text: error instanceof Error ? error.message : "The upload failed." }),
    ).finally(() => {
      setBusy(false);
      if (input.current) input.current.value = "";
    });
  };

  const info = load.kind === "ready" ? load.info : null;

  return (
    <section className="ds-panel" aria-labelledby="settings-phone-app-title">
      <div className="ds-panel-head is-split">
        <div>
          <h2 id="settings-phone-app-title" className="ds-panel-title">PlaceDesk Calls app</h2>
          <p className="ds-panel-sub">
            The Android app staff install from the download QR in <strong>Link phone</strong>. Upload each new signed
            release (the <code>.apk</code> file) here: phones get it from the same QR straight away, and install it over
            the old one without signing in again.
          </p>
        </div>
        <span className="db-pill is-info">Admin only</span>
      </div>

      <div className="settings-account-foot phone-app-release">
        {load.kind === "loading" ? (
          <span className="ds-panel-sub">Loading…</span>
        ) : load.kind === "error" ? (
          <span className="settings-phone-error" role="alert">
            Could not load the app&apos;s details.
            <button type="button" className="ds-ghost-btn is-sm" onClick={reload}><RefreshCw size={13} /> Try again</button>
          </span>
        ) : info?.available ? (
          <span className="phone-app-current">
            <Smartphone size={14} aria-hidden="true" />
            <span>
              <strong>Version {info.version}</strong> · {megabytes(info.size)} · uploaded {uploadedOn(info.uploaded_at)}
              {info.uploaded_by ? ` by ${info.uploaded_by}` : ""}
            </span>
          </span>
        ) : (
          <span className="ds-panel-sub">Not uploaded yet: the download QR says so until you do.</span>
        )}

        <input
          ref={input}
          type="file"
          accept=".apk,application/vnd.android.package-archive"
          hidden
          onChange={(event) => {
            const file = event.target.files?.[0];
            if (file) send(file);
          }}
        />
        <button type="button" className="db-btn" disabled={busy} onClick={() => input.current?.click()}>
          {busy ? <Loader2 size={14} className="icon-spin" /> : <Upload size={14} />}{" "}
          {busy ? "Uploading…" : info?.available ? "Upload a new version" : "Upload the app"}
        </button>
      </div>
      {notice && (
        <p className={notice.ok ? "phone-pairing-linked phone-app-notice" : "phone-pairing-error phone-app-notice"} role={notice.ok ? "status" : "alert"}>
          {notice.text}
        </p>
      )}
    </section>
  );
}
