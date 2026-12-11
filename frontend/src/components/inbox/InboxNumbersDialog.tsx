"use client";

/**
 * The administrator's view of the inbox's WhatsApp numbers: which are
 * connected, whose phone each one is, who else may read it, and connecting a
 * new one.
 *
 * Two ways in. "Connect with WhatsApp" opens Meta's own sign-up window, where
 * the phone's owner scans a code with the WhatsApp Business app and keeps
 * using the app as before. The manual form is for a number whose ids and token
 * the administrator already holds. Either way the token goes straight to the
 * server and is never shown again.
 */

import { useCallback, useEffect, useMemo, useRef, useState } from "react";
import { ChevronDown, ChevronRight, Loader2, Pencil, Plug, RefreshCw, Smartphone, Trash2, TriangleAlert, X } from "lucide-react";

import MultiSelect from "@/components/ui/MultiSelect";
import Select, { type SelectOption } from "@/components/ui/Select";
import { useModalFocus } from "@/components/ui/useModalFocus";
import { ApiError, listUsersAPI } from "@/lib/api";
import {
  checkInboxNumber,
  connectInboxNumber,
  disconnectReasonText,
  finishInboxSignup,
  formatWhatsAppNumber,
  givenNumberName,
  isNotLinked,
  isQuiet,
  numberName,
  removeInboxNumber,
  syncInboxNumber,
  updateInboxNumber,
  type InboxConfig,
  type InboxNumber,
} from "@/lib/inbox";
import styles from "@/screens/Inbox.module.css";

type Toast = (message: string, type?: "success" | "error" | "info") => void;

interface InboxNumbersDialogProps {
  config: InboxConfig;
  numbers: InboxNumber[];
  onClose: () => void;
  /** A number was connected, changed or removed: read the list again. */
  onChanged: () => void;
  onToast: Toast;
}

const SHARED_LINE = "__shared__";

// --------------------------------------------------------------------------- //
//  Meta's sign-up window
// --------------------------------------------------------------------------- //
interface FacebookSdk {
  init(options: { appId: string; autoLogAppEvents: boolean; xfbml: boolean; version: string }): void;
  login(
    callback: (response: { authResponse?: { code?: string } | null }) => void,
    options: Record<string, unknown>,
  ): void;
}

declare global {
  interface Window {
    FB?: FacebookSdk;
    fbAsyncInit?: () => void;
  }
}

let sdkLoading: Promise<FacebookSdk> | null = null;

function loadFacebookSdk(appId: string, version: string): Promise<FacebookSdk> {
  if (sdkLoading) return sdkLoading;
  sdkLoading = new Promise<FacebookSdk>((resolve, reject) => {
    const ready = () => {
      const sdk = window.FB;
      if (!sdk) {
        sdkLoading = null;
        reject(new Error("Meta's sign-up window did not load."));
        return;
      }
      sdk.init({ appId, autoLogAppEvents: true, xfbml: false, version });
      resolve(sdk);
    };
    if (window.FB) {
      ready();
      return;
    }
    window.fbAsyncInit = ready;
    const script = document.createElement("script");
    script.src = "https://connect.facebook.net/en_US/sdk.js";
    script.async = true;
    script.defer = true;
    script.crossOrigin = "anonymous";
    script.onerror = () => {
      sdkLoading = null;
      script.remove();
      reject(new Error("Meta's sign-up window could not be loaded. An ad blocker may be stopping it."));
    };
    document.head.appendChild(script);
  });
  return sdkLoading;
}

/** Only Meta's own pages may tell this window which account was connected. */
function fromFacebook(origin: string): boolean {
  try {
    const url = new URL(origin);
    return url.protocol === "https:" && (url.hostname === "facebook.com" || url.hostname.endsWith(".facebook.com"));
  } catch {
    return false;
  }
}

interface SignupSession {
  wabaId?: string;
  phoneNumberId?: string;
  cancelledAt?: string;
  error?: string;
}

function historyWords(number: InboxNumber): string {
  if (number.kind !== "business_app") return "";
  switch (number.history.status) {
    case "requested":
      return "Waiting for the phone to send its earlier chats";
    case "syncing":
      return `Bringing in earlier chats${typeof number.history.progress === "number" ? ` · ${number.history.progress}%` : ""}`;
    case "done":
      return "Earlier chats are in";
    case "declined":
      return "The owner chose not to share earlier chats";
    case "refused":
      return "WhatsApp did not share its earlier chats";
    case "failed":
      return "Could not ask the phone for its earlier chats";
    default:
      return "Earlier chats were not asked for";
  }
}

/** `canReceive`: whether a WhatsApp message can reach this server at all. */
function statusWords(number: InboxNumber, canReceive: boolean): string {
  if (isNotLinked(number)) return "Not linked to WhatsApp yet";
  if (number.status === "connected") return canReceive ? "Connected" : "No messages arriving";
  if (number.status === "removed") return "Removed";
  const reason = disconnectReasonText(number.disconnect_reason);
  return reason ? `Disconnected: ${reason}` : "Disconnected";
}

export default function InboxNumbersDialog({ config, numbers, onClose, onChanged, onToast }: InboxNumbersDialogProps) {
  const dialogRef = useModalFocus<HTMLDivElement>(true, onClose);

  const [people, setPeople] = useState<SelectOption[]>([]);
  const [peopleError, setPeopleError] = useState("");

  /** The number whose label and access are being edited, with the draft. */
  const [editing, setEditing] = useState<{ id: string; label: string; owner: string; staff: string[] } | null>(null);
  const [working, setWorking] = useState<string | null>(null);

  // The form for a new number. Shared by both ways of connecting.
  const [label, setLabel] = useState("");
  const [owner, setOwner] = useState(SHARED_LINE);
  const [staff, setStaff] = useState<string[]>([]);
  const [manualOpen, setManualOpen] = useState(!config.signup);
  const [phoneNumberId, setPhoneNumberId] = useState("");
  const [wabaId, setWabaId] = useState("");
  const [accessToken, setAccessToken] = useState("");
  const [connecting, setConnecting] = useState(false);
  const [formError, setFormError] = useState("");

  const [sdk, setSdk] = useState<FacebookSdk | null>(null);
  const [sdkError, setSdkError] = useState("");
  const session = useRef<SignupSession>({});

  useEffect(() => {
    let cancelled = false;
    listUsersAPI()
      .then((response) => {
        if (cancelled) return;
        setPeople(
          response.items
            .filter((person) => person.active && person.crm_access !== false)
            .map((person) => ({ value: person.id, label: person.name || person.email, hint: person.email }))
            .sort((a, b) => a.label.localeCompare(b.label)),
        );
      })
      .catch((reason: unknown) => {
        if (!cancelled) setPeopleError(reason instanceof Error ? reason.message : "Could not load the team.");
      });
    return () => {
      cancelled = true;
    };
  }, []);

  // Loaded when the dialog opens rather than on the click: a browser only
  // allows a pop-up that opens straight from a click, with no waiting between.
  const signup = config.signup;
  /** What the server still needs before it can offer the sign-up. An older server does not say. */
  const signupMissing = config.signup_missing?.length
    ? config.signup_missing
    : ["WHATSAPP_APP_ID", "WHATSAPP_APP_SECRET", "WHATSAPP_EMBEDDED_SIGNUP_CONFIG_ID"];
  useEffect(() => {
    if (!signup) return;
    let cancelled = false;
    loadFacebookSdk(signup.app_id, signup.graph_version)
      .then((loaded) => {
        if (!cancelled) setSdk(loaded);
      })
      .catch((reason: unknown) => {
        if (!cancelled) setSdkError(reason instanceof Error ? reason.message : "Meta's sign-up window could not be loaded.");
      });
    return () => {
      cancelled = true;
    };
  }, [signup]);

  // Meta posts the connected account's ids to this window while its own is open.
  useEffect(() => {
    if (!signup) return;
    const listen = (event: MessageEvent) => {
      if (!fromFacebook(event.origin) || typeof event.data !== "string") return;
      let payload: { type?: string; event?: string; data?: Record<string, unknown> };
      try {
        payload = JSON.parse(event.data);
      } catch {
        return;
      }
      if (payload?.type !== "WA_EMBEDDED_SIGNUP") return;
      const data = payload.data ?? {};
      const firstOf = (value: unknown) => (Array.isArray(value) && value.length ? String(value[0]) : undefined);
      if (payload.event === "FINISH" || payload.event === "FINISH_WHATSAPP_BUSINESS_APP_ONBOARDING" || payload.event === "FINISH_ONLY_WABA") {
        session.current = {
          // v5 names the account `messaging_account_ids`; v4 calls the same id `waba_id`.
          wabaId: (typeof data.waba_id === "string" && data.waba_id) || firstOf(data.messaging_account_ids) || firstOf(data.waba_ids),
          phoneNumberId: typeof data.phone_number_id === "string" ? data.phone_number_id : undefined,
        };
      } else if (payload.event === "CANCEL") {
        session.current = {
          cancelledAt: typeof data.current_step === "string" ? data.current_step : "",
          error: typeof data.error_message === "string" ? data.error_message : undefined,
        };
      }
    };
    window.addEventListener("message", listen);
    return () => window.removeEventListener("message", listen);
  }, [signup]);

  const access = useCallback(
    () => ({
      label: label.trim(),
      owner_user_id: owner === SHARED_LINE ? null : owner,
      staff_ids: staff.filter((id) => id !== owner),
    }),
    [label, owner, staff],
  );

  /** What the inbox calls a number: its own name, else the staff member whose phone it is. */
  const numberNameOf = useCallback((number: InboxNumber) => numberName(number, numbers), [numbers]);
  /**
   * The name a number is left with when its name box is empty. The server keeps
   * the stored name when it is sent none, so an empty box is never sent as it
   * is. A number with no name of its own keeps what it has. One whose own name
   * was cleared takes the business's name, which the inbox reads as "none" and
   * shows as the person whose phone it is.
   */
  const unnamedLabel = useCallback(
    (number: InboxNumber) => (givenNumberName(number, numbers) && number.verified_name.trim()) || number.label,
    [numbers],
  );

  const connected = useCallback(
    (number: InboxNumber) => {
      onToast(`${numberNameOf(number)} is connected.`, "success");
      setLabel("");
      setOwner(SHARED_LINE);
      setStaff([]);
      setPhoneNumberId("");
      setWabaId("");
      setAccessToken("");
      setFormError("");
      onChanged();
    },
    [numberNameOf, onChanged, onToast],
  );

  const finishSignup = useCallback(
    async (code: string) => {
      // The ids arrive by a separate message around the same moment as the code.
      const deadline = Date.now() + 5000;
      while (!session.current.wabaId && Date.now() < deadline) {
        await new Promise((resolve) => window.setTimeout(resolve, 150));
      }
      const { wabaId: account, phoneNumberId: phone } = session.current;
      if (!account) {
        setFormError("Meta finished the sign-up but did not say which WhatsApp account was connected. Please try again.");
        return;
      }
      try {
        connected(await finishInboxSignup({ ...access(), code, waba_id: account, phone_number_id: phone ?? null }));
      } catch (reason) {
        setFormError(reason instanceof Error ? reason.message : "Could not finish connecting the number.");
      }
    },
    [access, connected],
  );

  const startSignup = () => {
    if (!sdk || !signup || connecting) return;
    session.current = {};
    setFormError("");
    setConnecting(true);
    // Meta's SDK refuses an async callback, so the waiting happens in `finishSignup`.
    sdk.login(
      (response) => {
        const code = response.authResponse?.code;
        if (!code) {
          const { error, cancelledAt } = session.current;
          setFormError(
            error
              ? `Meta reported a problem: ${error}`
              : cancelledAt !== undefined
                ? "The sign-up window was closed before it finished, so nothing was connected."
                : "Nothing was connected. If the window did not open, allow pop-ups for this site and try again.",
          );
          setConnecting(false);
          return;
        }
        void finishSignup(code).finally(() => setConnecting(false));
      },
      {
        config_id: signup.config_id,
        response_type: "code",
        override_default_response_type: true,
        // v5 offers "connect my WhatsApp Business app" by default; `featureType`
        // asks for the same thing where Meta still runs the session as v4.
        extras: { setup: {}, version: "v5", featureType: "whatsapp_business_app_onboarding", sessionInfoVersion: "3" },
      },
    );
  };

  const connectManually = (event: React.FormEvent) => {
    event.preventDefault();
    if (connecting) return;
    setFormError("");
    setConnecting(true);
    connectInboxNumber({
      ...access(),
      phone_number_id: phoneNumberId.trim(),
      waba_id: wabaId.trim(),
      access_token: accessToken.trim(),
    })
      .then(connected)
      .catch((reason: unknown) => {
        setFormError(reason instanceof Error ? reason.message : "Could not connect the number.");
      })
      .finally(() => setConnecting(false));
  };

  const run = (id: string, work: () => Promise<unknown>, done: string) => {
    setWorking(id);
    work()
      .then(() => {
        onToast(done, "success");
        onChanged();
      })
      .catch((reason: unknown) => {
        onToast(reason instanceof ApiError || reason instanceof Error ? reason.message : "That did not work.", "error");
        // A refusal can still have taught the server something about the
        // number (that WhatsApp has not linked it, say), so the list is read again.
        onChanged();
      })
      .finally(() => setWorking(null));
  };

  /** Ask WhatsApp again whether a number that was not linked has been linked since. */
  const recheck = (number: InboxNumber) => {
    const name = numberNameOf(number);
    if (number.kind === "business_app") {
      run(number.id, () => syncInboxNumber(number.id), `${name} is linked now. Asked the phone for its earlier chats.`);
    } else {
      run(number.id, () => checkInboxNumber(number.id), `Asked WhatsApp about ${name} again.`);
    }
  };

  const saveEdit = () => {
    if (!editing) return;
    const draft = editing;
    const number = numbers.find((entry) => entry.id === draft.id);
    const unnamed = number ? unnamedLabel(number) : "";
    run(
      draft.id,
      () =>
        updateInboxNumber(draft.id, {
          label: draft.label.trim() || unnamed,
          owner_user_id: draft.owner === SHARED_LINE ? null : draft.owner,
          staff_ids: draft.staff.filter((id) => id !== draft.owner),
        }).then(() => setEditing(null)),
      "Saved.",
    );
  };

  const remove = (number: InboxNumber) => {
    const name = numberNameOf(number);
    const sure = window.confirm(
      `Stop using ${name} in the CRM?\n\nThe CRM stops receiving and sending on this number. The chats already here are kept, and the phone carries on working as before.`,
    );
    if (sure) run(number.id, () => removeInboxNumber(number.id, false), `${name} was removed.`);
  };

  const purge = (number: InboxNumber) => {
    const name = numberNameOf(number);
    const sure = window.confirm(
      `Delete every chat from ${name}?\n\nAll of this number's chats, messages and files are deleted from the CRM for good. Nothing is deleted from the phone.`,
    );
    if (sure) run(number.id, () => removeInboxNumber(number.id, true), `${name} and its chats were deleted.`);
  };

  const ownerOptions = useMemo<SelectOption[]>(
    () => [{ value: SHARED_LINE, label: "Nobody: a shared line", hint: "Chats start out unassigned" }, ...people],
    [people],
  );
  const nameOf = useCallback((id: string) => people.find((person) => person.value === id)?.label ?? "Someone", [people]);

  const manualReady = /^\d{5,30}$/.test(phoneNumberId.trim()) && /^\d{5,30}$/.test(wabaId.trim()) && accessToken.trim().length >= 20;

  const accessFields = (
    <>
      <label className="field-group">
        <span className="modal-label">Name shown in the inbox</span>
        <input
          className="modal-input"
          value={label}
          maxLength={60}
          placeholder="For example: Ravi's phone, or Gulf hiring line"
          onChange={(event) => setLabel(event.target.value)}
        />
        <span className="modal-hint">Optional. A staff phone without one goes by that person&apos;s name.</span>
      </label>
      <div className={styles.formPair}>
        <div className="field-group">
          <span className="modal-label" id="inbox-owner-label">Whose phone is it?</span>
          <Select ariaLabel="Whose phone is it" value={owner} options={ownerOptions} onChange={setOwner} />
          <span className="modal-hint">Their chats start out assigned to them.</span>
        </div>
        <div className="field-group">
          <span className="modal-label">Who else can read and reply?</span>
          <MultiSelect
            ariaLabel="Who else can read and reply"
            values={staff}
            options={people.filter((person) => person.value !== owner)}
            onChange={setStaff}
            placeholder="Only the owner and administrators"
          />
          <span className="modal-hint">Administrators can always read every number.</span>
        </div>
      </div>
    </>
  );

  return (
    <div className="modal-overlay active" onClick={onClose}>
      <div
        ref={dialogRef}
        className={`modal-container ${styles.dialog}`}
        role="dialog"
        aria-modal="true"
        aria-labelledby="inbox-numbers-title"
        tabIndex={-1}
        onClick={(event) => event.stopPropagation()}
      >
        <div className="modal-header">
          <div>
            <h2 id="inbox-numbers-title" className="modal-title">WhatsApp numbers</h2>
            <p className="modal-subtitle">Whose chats come into the inbox, and who can read them.</p>
          </div>
          <button type="button" className="modal-close" aria-label="Close" onClick={onClose}>
            <X size={18} />
          </button>
        </div>

        <div className="modal-body">
          {!config.webhook_ready && (
            <p className={styles.dialogWarn} role="status">
              <TriangleAlert size={16} aria-hidden="true" />
              {config.relay_known ? (
                <span>
                  <strong>No WhatsApp messages are reaching the CRM at the moment.</strong> The WhatsApp bot passes
                  them on, and it has not been in touch for some minutes. Check that the bot is running and can reach
                  the CRM. Until then every number here stays empty, whatever it shows.
                </span>
              ) : (
                <span>
                  <strong>No WhatsApp messages can reach the CRM yet</strong>, so every number here stays empty
                  whatever it shows. One of two things has to be in place. Either the WhatsApp bot passes messages on
                  to the CRM, which it is not doing. Or the server holds the Meta app&apos;s secret and a webhook
                  verify word (<code>WHATSAPP_APP_SECRET</code>, <code>WHATSAPP_WEBHOOK_VERIFY_TOKEN</code>) and the
                  Meta app&apos;s webhook points at <code>{config.webhook_path ?? "/webhooks/whatsapp"}</code> on this
                  CRM&apos;s API.
                </span>
              )}
            </p>
          )}
          {peopleError && <p className={styles.dialogWarn}><TriangleAlert size={16} aria-hidden="true" /><span>{peopleError}</span></p>}

          <section className={styles.dialogSection}>
            <h3>Connected numbers</h3>
            {numbers.length === 0 ? (
              <p className={styles.blockNote}>None yet. Connect the first one below.</p>
            ) : (
              <ul className={styles.numberList}>
                {numbers.map((number) => {
                  const busy = working === number.id;
                  const draft = editing?.id === number.id ? editing : null;
                  const sharedWith = (number.staff_ids ?? []).map(nameOf);
                  return (
                    <li key={number.id} className={styles.numberCard}>
                      <div className={styles.numberTop}>
                        <span className={styles.numberIcon}><Smartphone size={17} aria-hidden="true" /></span>
                        <span className={styles.numberText}>
                          <strong>{numberNameOf(number)}</strong>
                          <span>
                            {formatWhatsAppNumber(number.phone)} · {number.kind === "business_app" ? "WhatsApp Business app" : "API line"}
                          </span>
                        </span>
                        <span className={`${styles.state} ${number.status === "connected" && !isNotLinked(number) && config.webhook_ready ? styles.stateOn : styles.stateOff}`}>
                          {statusWords(number, config.webhook_ready)}
                        </span>
                      </div>

                      {draft ? (
                        <div className={styles.numberEdit}>
                          <label className="field-group">
                            <span className="modal-label">Name shown in the inbox</span>
                            <input
                              className="modal-input"
                              value={draft.label}
                              maxLength={60}
                              placeholder={numberName({ ...number, label: unnamedLabel(number) }, numbers)}
                              onChange={(event) => setEditing({ ...draft, label: event.target.value })}
                            />
                            <span className="modal-hint">
                              Optional. A staff phone without one goes by that person&apos;s name.
                            </span>
                          </label>
                          <div className={styles.formPair}>
                            <div className="field-group">
                              <span className="modal-label">Whose phone is it?</span>
                              <Select
                                ariaLabel="Whose phone is it"
                                value={draft.owner}
                                options={ownerOptions}
                                onChange={(value) => setEditing({ ...draft, owner: value })}
                              />
                            </div>
                            <div className="field-group">
                              <span className="modal-label">Who else can read and reply?</span>
                              <MultiSelect
                                ariaLabel="Who else can read and reply"
                                values={draft.staff}
                                options={people.filter((person) => person.value !== draft.owner)}
                                onChange={(values) => setEditing({ ...draft, staff: values })}
                                placeholder="Only the owner and administrators"
                              />
                            </div>
                          </div>
                          <div className={styles.numberActions}>
                            <button type="button" className="ds-ghost-btn is-sm" disabled={busy} onClick={() => setEditing(null)}>Cancel</button>
                            <button type="button" className="ds-primary-btn" disabled={busy} onClick={saveEdit}>
                              {busy && <Loader2 size={14} className="icon-spin" aria-hidden="true" />} Save
                            </button>
                          </div>
                        </div>
                      ) : (
                        <>
                          <p className={styles.numberFacts}>
                            {number.owner_name
                              ? `${number.owner_name}'s phone`
                              : number.staff_name
                                ? `No owner chosen (the number on ${number.staff_name}'s staff record)`
                                : givenNumberName(number, numbers)
                                  ? "Shared line"
                                  : "Whose phone? Nobody chosen, so the inbox shows only the number"}
                            {" · "}
                            {sharedWith.length ? `also open to ${sharedWith.join(", ")}` : "open to nobody else"}
                            {!isNotLinked(number) && historyWords(number) ? ` · ${historyWords(number)}` : ""}
                          </p>
                          {isNotLinked(number) && (
                            <p className={styles.dialogWarn} role="status">
                              <TriangleAlert size={15} aria-hidden="true" />
                              <span>
                                {number.kind === "business_app" ? (
                                  <>
                                    WhatsApp has this number on the Business app only, so none of its chats reach the CRM.
                                    Use <strong>Connect with WhatsApp</strong> below and enter this number; the phone then
                                    gets a message from Facebook: tap <strong>Connect</strong> in it and confirm. Ids and a
                                    token typed in by hand cannot do this step.
                                  </>
                                ) : (
                                  <>
                                    This number is not registered on WhatsApp&apos;s Cloud API yet, so it cannot send or
                                    receive there. Register it in WhatsApp Manager, then press Check again.
                                  </>
                                )}
                              </span>
                            </p>
                          )}
                          {config.webhook_ready && isQuiet(number) && (
                            <p className={styles.blockNote}>
                              Nothing has arrived from this number yet. A message sent to it or from it now should
                              appear in the inbox within a few seconds.
                            </p>
                          )}
                          {!isNotLinked(number) && number.kind === "business_app" && number.history.status === "refused" && (
                            <p className={styles.blockNote}>
                              WhatsApp hands over a phone&apos;s earlier chats once, in the first 24 hours after the
                              phone is linked to its API. This phone was linked before that, or was asked already, so
                              only new messages appear here.
                              {number.history.error ? ` WhatsApp's answer: "${number.history.error}".` : ""}
                            </p>
                          )}
                          <div className={styles.numberActions}>
                            {number.status !== "removed" && (
                              <button
                                type="button"
                                className="ds-ghost-btn is-sm"
                                disabled={busy}
                                onClick={() =>
                                  setEditing({
                                    id: number.id,
                                    // Empty unless the number has a name of its own: the
                                    // business's name is not one somebody chose for it.
                                    label: givenNumberName(number, numbers),
                                    owner: number.owner_user_id ?? SHARED_LINE,
                                    staff: number.staff_ids ?? [],
                                  })
                                }
                              >
                                <Pencil size={13} aria-hidden="true" /> Edit
                              </button>
                            )}
                            {isNotLinked(number) && (
                              <button
                                type="button"
                                className="ds-ghost-btn is-sm"
                                disabled={busy}
                                onClick={() => recheck(number)}
                              >
                                <RefreshCw size={13} aria-hidden="true" /> Check again
                              </button>
                            )}
                            {/* Offered again after a refusal: once the owner has disconnected the phone and linked
                                it again, asking is exactly what brings its earlier chats in. */}
                            {number.status === "connected" && !isNotLinked(number) && number.kind === "business_app" && !["requested", "syncing", "done"].includes(number.history.status) && (
                              <button
                                type="button"
                                className="ds-ghost-btn is-sm"
                                disabled={busy}
                                title="WhatsApp allows this once, in the first 24 hours after connecting"
                                onClick={() => run(number.id, () => syncInboxNumber(number.id), "Asked the phone for its earlier chats.")}
                              >
                                <RefreshCw size={13} aria-hidden="true" /> Bring in earlier chats
                              </button>
                            )}
                            {number.status === "removed" ? (
                              <button type="button" className="ds-ghost-btn is-sm is-danger" disabled={busy} onClick={() => purge(number)}>
                                <Trash2 size={13} aria-hidden="true" /> Delete its chats
                              </button>
                            ) : (
                              <button type="button" className="ds-ghost-btn is-sm is-danger" disabled={busy} onClick={() => remove(number)}>
                                <Trash2 size={13} aria-hidden="true" /> Remove
                              </button>
                            )}
                            {busy && <Loader2 size={14} className="icon-spin" aria-hidden="true" />}
                          </div>
                        </>
                      )}
                    </li>
                  );
                })}
              </ul>
            )}
          </section>

          <section className={styles.dialogSection}>
            <h3>Connect a number</h3>
            <p className={styles.blockNote}>
              Works for a number on the <strong>WhatsApp Business app</strong>. The owner keeps using the app on their
              phone; every chat also appears here. A number on ordinary WhatsApp has to move to the Business app first.
            </p>
            <p className={styles.blockNote}>
              <strong>Its chats so far</strong> come in too when the phone is linked with Connect with WhatsApp and
              the owner agrees on the phone to share them: the last six months, without group chats. WhatsApp hands
              them over once, in the first 24 hours after linking, so a phone that was linked before brings new
              messages only.
            </p>
            {accessFields}

            {signup ? (
              <div className={styles.connectRow}>
                <button type="button" className="ds-primary-btn" disabled={!sdk || connecting} onClick={startSignup}>
                  {connecting ? <Loader2 size={15} className="icon-spin" aria-hidden="true" /> : <Plug size={15} aria-hidden="true" />}
                  {connecting ? "Waiting for Meta…" : "Connect with WhatsApp"}
                </button>
                <span className={styles.blockNote}>
                  {sdkError || "Opens Meta's window. The phone's owner signs in and scans a code with the WhatsApp Business app."}
                </span>
              </div>
            ) : (
              <p className={styles.blockNote}>
                <strong>Connect with WhatsApp</strong> appears here once the server has{" "}
                {signupMissing.map((name, index) => (
                  <span key={name}>
                    {index > 0 && (index === signupMissing.length - 1 ? " and " : ", ")}
                    <code>{name}</code>
                  </span>
                ))}
                . Until then only a phone that is already linked can be added, with its ids and a token.
              </p>
            )}

            {signup && (
              <button
                type="button"
                className={styles.disclosure}
                aria-expanded={manualOpen}
                onClick={() => setManualOpen((open) => !open)}
              >
                {manualOpen ? <ChevronDown size={14} aria-hidden="true" /> : <ChevronRight size={14} aria-hidden="true" />}
                Connect with ids and a token instead
              </button>
            )}

            {manualOpen && (
              <form className={styles.manual} onSubmit={connectManually} autoComplete="off">
                <div className={styles.formPair}>
                  <label className="field-group">
                    <span className="modal-label">Phone number ID</span>
                    <input className="modal-input" inputMode="numeric" value={phoneNumberId} onChange={(event) => setPhoneNumberId(event.target.value)} />
                  </label>
                  <label className="field-group">
                    <span className="modal-label">WhatsApp Business account ID</span>
                    <input className="modal-input" inputMode="numeric" value={wabaId} onChange={(event) => setWabaId(event.target.value)} />
                  </label>
                </div>
                <label className="field-group">
                  <span className="modal-label">Access token</span>
                  <input
                    className="modal-input"
                    type="password"
                    autoComplete="new-password"
                    value={accessToken}
                    onChange={(event) => setAccessToken(event.target.value)}
                  />
                  <span className="modal-hint">Stored encrypted on the server and never shown again.</span>
                </label>
                <div className={styles.numberActions}>
                  <button type="submit" className={signup ? "ds-ghost-btn" : "ds-primary-btn"} disabled={!manualReady || connecting}>
                    {connecting && <Loader2 size={14} className="icon-spin" aria-hidden="true" />} Connect number
                  </button>
                </div>
              </form>
            )}

            {formError && <p className={styles.dialogWarn} role="alert"><TriangleAlert size={16} aria-hidden="true" /><span>{formError}</span></p>}
          </section>
        </div>

        <div className="modal-footer">
          <button type="button" className="modal-cancel-btn" data-dialog-initial-focus onClick={onClose}>Close</button>
        </div>
      </div>
    </div>
  );
}
