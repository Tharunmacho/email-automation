"use client";

import { useEffect, useMemo, useState } from "react";
import { AlertTriangle, AtSign, LogOut, Mail, Phone, RefreshCw, ScanText, ShieldCheck, UserRound } from "lucide-react";

import {
  fetchIngestRules,
  listUsersAPI,
  type AuthUser,
  type IngestRules,
  type ManagedUser,
} from "@/lib/api";
import LinkPhonePanel from "@/components/LinkPhonePanel";
import { PhoneAppReleasePanel } from "@/components/PhoneAppQr";
import { roleLabel } from "@/lib/roles";

interface SettingsScreenProps {
  user: AuthUser;
  onSignOut: () => void;
}

interface AdminConfiguration {
  rules: IngestRules;
  users: ManagedUser[];
}

type AdminProbe =
  | { state: "loading" }
  | { state: "ready"; value: AdminConfiguration }
  | { state: "error"; message: string };

/**
 * Settings is deliberately small: everybody can confirm their own account,
 * while configuration visibility is restricted to an administrator. Secrets
 * never reach this screen; the API reports addresses, phone numbers and
 * whether the Veris key exists, never passwords or keys themselves.
 */
export default function SettingsScreen({ user, onSignOut }: SettingsScreenProps) {
  const isAdmin = user.role === "admin";
  const [adminConfig, setAdminConfig] = useState<AdminProbe>({ state: "loading" });
  const [configNonce, setConfigNonce] = useState(0);

  useEffect(() => {
    if (!isAdmin) return;
    let active = true;
    Promise.all([fetchIngestRules(), listUsersAPI()]).then(
      ([rules, users]) => {
        if (active) setAdminConfig({ state: "ready", value: { rules, users: users.items ?? [] } });
      },
      (error: unknown) => {
        if (active) {
          setAdminConfig({
            state: "error",
            message: error instanceof Error ? error.message : "Could not load configuration.",
          });
        }
      },
    );
    return () => {
      active = false;
    };
  }, [isAdmin, configNonce]);

  const configuredEmails = useMemo(() => {
    if (adminConfig.state !== "ready") return [];
    const mailboxes = adminConfig.value.rules.mailbox.accounts;
    if (mailboxes?.length) {
      return mailboxes.map((mailbox) => ({
        id: `mailbox-${mailbox.address.toLowerCase()}`,
        label: "Email automation inbox",
        value: mailbox.address,
        active: mailbox.configured,
      }));
    }

    // Older API deployments report one mailbox. Keep that deployment-safe
    // fallback, but never mix user-management email addresses into it.
    const mailbox = adminConfig.value.rules.mailbox.account?.trim();
    return mailbox ? [{
      id: `mailbox-${mailbox.toLowerCase()}`,
      label: "Email automation inbox",
      value: mailbox,
      active: adminConfig.value.rules.mailbox.configured,
    }] : [];
  }, [adminConfig]);

  const configuredMobiles = useMemo(() => {
    if (adminConfig.state !== "ready") return [];
    return adminConfig.value.users
      .filter((account) => Boolean(account.phone?.trim()))
      .map((account) => ({
        id: account.id,
        label: account.name || account.email,
        value: account.phone!.trim(),
        active: account.active,
      }));
  }, [adminConfig]);

  return (
    <div className="settings-simple">
      <section className="ds-panel settings-account" aria-labelledby="settings-account-title">
        <div className="ds-panel-head is-split">
          <div>
            <h2 id="settings-account-title" className="ds-panel-title">Account details</h2>
            <p className="ds-panel-sub">The identity currently signed in to this workspace.</p>
          </div>
          <span className="settings-account-icon" aria-hidden="true"><UserRound size={19} /></span>
        </div>

        <dl className="settings-account-grid">
          <div>
            <dt>Name</dt>
            <dd>{user.name || "Not provided"}</dd>
          </div>
          <div>
            <dt>Email address</dt>
            <dd><AtSign size={14} /> {user.email}</dd>
          </div>
          <div>
            <dt>Mobile number</dt>
            <dd><Phone size={14} /> {user.phone || "Not configured"}</dd>
          </div>
          <div>
            <dt>Access level</dt>
            <dd><ShieldCheck size={14} /> {isAdmin ? "Administrator" : roleLabel(user.role)}</dd>
          </div>
        </dl>

        <div className="settings-account-foot">
          <span>Account details are managed by an administrator.</span>
          <button type="button" className="db-btn is-danger" onClick={onSignOut}>
            <LogOut size={14} /> Sign out
          </button>
        </div>
      </section>

      <LinkPhonePanel userId={user.id} isAdmin={isAdmin} />

      {isAdmin && <PhoneAppReleasePanel />}

      {isAdmin && (
        <section className="ds-panel settings-config" aria-labelledby="settings-config-title">
          <div className="ds-panel-head is-split">
            <div>
              <h2 id="settings-config-title" className="ds-panel-title">Configured communication</h2>
              <p className="ds-panel-sub">Read-only automation inboxes, mobile contacts, and OCR source currently in use.</p>
            </div>
            <span className="db-pill is-info">Admin only</span>
          </div>

          {adminConfig.state === "loading" ? (
            <div className="settings-config-state db-feedback is-loading" role="status" aria-live="polite">
              <span className="app-boot-spinner" aria-hidden="true" />
              <div><strong>Loading communication settings</strong><span>Checking configured accounts and OCR services…</span></div>
            </div>
          ) : adminConfig.state === "error" ? (
            <div className="settings-config-state db-feedback is-error" role="alert">
              <span className="db-feedback-icon"><AlertTriangle size={20} /></span>
              <div><strong>Communication settings are unavailable</strong><span>{adminConfig.message}</span></div>
              <button type="button" className="db-btn" onClick={() => { setAdminConfig({ state: "loading" }); setConfigNonce((value) => value + 1); }}>
                <RefreshCw size={14} /> Try again
              </button>
            </div>
          ) : (
            <div className="settings-config-grid">
              <section className="settings-config-block">
                <div className="settings-config-head"><Mail size={16} /><h3>Email automation inboxes</h3></div>
                <div className="settings-config-list">
                  {configuredEmails.length ? configuredEmails.map((entry) => (
                    <div className="settings-config-row" key={entry.id}>
                      <span><strong>{entry.value}</strong><small>{entry.label}</small></span>
                      <span className={`ds-status ${entry.active ? "is-ok" : "is-neutral"}`}>
                        <i aria-hidden="true" />{entry.active ? "Active" : "Inactive"}
                      </span>
                    </div>
                  )) : <p className="settings-empty">No email address is configured.</p>}
                </div>
              </section>

              <section className="settings-config-block">
                <div className="settings-config-head"><Phone size={16} /><h3>Configured mobile numbers</h3></div>
                <div className="settings-config-list">
                  {configuredMobiles.length ? configuredMobiles.map((entry) => (
                    <div className="settings-config-row" key={entry.id}>
                      <span><strong>{entry.value}</strong><small>{entry.label}</small></span>
                      <span className={`ds-status ${entry.active ? "is-ok" : "is-neutral"}`}>
                        <i aria-hidden="true" />{entry.active ? "Active" : "Inactive"}
                      </span>
                    </div>
                  )) : <p className="settings-empty">No mobile number is configured.</p>}
                </div>
              </section>

              <section className="settings-config-block is-ocr">
                <div className="settings-config-head"><ScanText size={16} /><h3>OCR source</h3></div>
                <div className="settings-ocr-source">
                  <span className="settings-ocr-mark"><ScanText size={20} /></span>
                  <span><strong>{adminConfig.value.rules.ocr.provider}</strong><small>Document OCR and scanned résumé extraction</small></span>
                  <span className={`db-pill ${adminConfig.value.rules.ocr.provider_configured ? "is-verified" : "is-pending"}`}>
                    {adminConfig.value.rules.ocr.provider_configured ? "Configured" : "API key required"}
                  </span>
                </div>
              </section>
            </div>
          )}
        </section>
      )}
    </div>
  );
}
