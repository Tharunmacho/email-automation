"use client";

/**
 * The right-hand pane of the inbox: who this chat is with, which candidate
 * they are, who is handling it, and which number it came in on.
 */

import { useMemo, useState } from "react";
import { Archive, ArchiveRestore, ExternalLink, Link2, Search, Smartphone, Unlink, X } from "lucide-react";

import Select from "@/components/ui/Select";
import { candidateNameOf } from "@/lib/format";
import {
  disconnectReasonText,
  formatWhatsAppNumber,
  type InboxChat,
  type InboxNumber,
} from "@/lib/inbox";
import styles from "@/screens/Inbox.module.css";
import type { CandidateRecord } from "@/types";

interface InboxDetailsProps {
  chat: InboxChat;
  number: InboxNumber | undefined;
  /** What the inbox calls that number: its own name, or the staff member whose phone it is. */
  numberLabel: string;
  /** The candidates this account can read, for linking. Empty when it cannot read any. */
  candidates: CandidateRecord[];
  /** A change to this chat is on its way to the server. */
  busy: boolean;
  onAssign: (userId: string | null) => void;
  onStatus: (status: "open" | "closed") => void;
  onLink: (candidateId: string | null) => void;
  onOpenCandidate?: (candidateId: string) => void;
  onClose: () => void;
}

const NOBODY = "__nobody__";

function digitsOf(value: string | null | undefined): string {
  return String(value ?? "").replace(/\D/g, "");
}

function CandidateRow({
  candidate,
  disabled,
  onLink,
}: {
  candidate: CandidateRecord;
  disabled: boolean;
  onLink: (candidateId: string) => void;
}) {
  const phone = candidate.profile?.phone_e164 || candidate.profile?.phone || "";
  return (
    <li className={styles.candidateRow}>
      <span className={styles.candidateText}>
        <strong>{candidateNameOf(candidate)}</strong>
        <span>{[candidate.candidate_code, phone].filter(Boolean).join(" · ")}</span>
      </span>
      <button type="button" className="ds-ghost-btn is-sm" disabled={disabled} onClick={() => onLink(candidate.id)}>
        <Link2 size={13} aria-hidden="true" /> Link
      </button>
    </li>
  );
}

export default function InboxDetails({
  chat,
  number,
  numberLabel,
  candidates,
  busy,
  onAssign,
  onStatus,
  onLink,
  onOpenCandidate,
  onClose,
}: InboxDetailsProps) {
  const [needle, setNeedle] = useState("");

  /** Candidates whose number ends in the same ten digits: usually the answer. */
  const sameNumber = useMemo(() => {
    const tail = digitsOf(chat.phone).slice(-10);
    if (tail.length < 10) return [];
    return candidates
      .filter((candidate) => {
        const phone = digitsOf(candidate.profile?.phone_e164 || candidate.profile?.phone);
        return phone.length >= 10 && phone.endsWith(tail);
      })
      .slice(0, 5);
  }, [candidates, chat.phone]);

  const found = useMemo(() => {
    const text = needle.trim().toLowerCase();
    if (text.length < 2) return [];
    const number = digitsOf(text);
    return candidates
      .filter((candidate) => {
        const name = (candidate.profile?.full_name ?? "").toLowerCase();
        const code = (candidate.candidate_code ?? "").toLowerCase();
        const phone = digitsOf(candidate.profile?.phone_e164 || candidate.profile?.phone);
        return name.includes(text) || code.includes(text) || (number.length >= 4 && phone.includes(number));
      })
      .slice(0, 6);
  }, [candidates, needle]);

  const people = number?.people ?? [];
  const assignOptions = [
    { value: NOBODY, label: "Nobody yet" },
    ...people.map((person) => ({ value: person.id, label: person.name })),
    // Whoever holds it now stays choosable even after losing access to the number.
    ...(chat.assigned_to && !people.some((person) => person.id === chat.assigned_to)
      ? [{ value: chat.assigned_to, label: chat.assigned_name || "Former member", disabled: true }]
      : []),
  ];

  const numberWords =
    number?.kind === "business_app"
      ? `${number.owner_name || number.staff_name ? `${number.owner_name || number.staff_name}'s phone` : "A staff phone"} on the WhatsApp Business app`
      : "A WhatsApp API line";

  return (
    <aside className={styles.details} aria-label="Chat details">
      <header className={styles.detailsHead}>
        <h2>Details</h2>
        <button type="button" className={styles.iconBtn} aria-label="Close details" onClick={onClose}>
          <X size={16} />
        </button>
      </header>

      <section className={styles.block}>
        <h3>Contact</h3>
        <dl className={styles.facts}>
          <div>
            <dt>Name</dt>
            <dd>{chat.name}</dd>
          </div>
          <div>
            <dt>WhatsApp number</dt>
            <dd>{chat.phone ? formatWhatsAppNumber(chat.phone) : "Hidden by WhatsApp"}</dd>
          </div>
          {chat.contact_name && chat.contact_name !== chat.name && (
            <div>
              <dt>Saved on the phone as</dt>
              <dd>{chat.contact_name}</dd>
            </div>
          )}
          {chat.profile_name && chat.profile_name !== chat.name && (
            <div>
              <dt>WhatsApp profile name</dt>
              <dd>{chat.profile_name}</dd>
            </div>
          )}
        </dl>
      </section>

      <section className={styles.block}>
        <h3>Candidate</h3>
        {chat.candidate ? (
          <div className={styles.linked}>
            <span className={styles.candidateText}>
              <strong>{chat.candidate.name}</strong>
              <span>
                {[chat.candidate.code, chat.candidate.status.replaceAll("_", " "), chat.candidate.assigned_staff_name && `with ${chat.candidate.assigned_staff_name}`]
                  .filter(Boolean)
                  .join(" · ")}
              </span>
            </span>
            <span className={styles.linkedActions}>
              {onOpenCandidate && (
                <button type="button" className="ds-ghost-btn is-sm" onClick={() => onOpenCandidate(chat.candidate!.id)}>
                  <ExternalLink size={13} aria-hidden="true" /> Open profile
                </button>
              )}
              <button type="button" className="ds-ghost-btn is-sm" disabled={busy} onClick={() => onLink(null)}>
                <Unlink size={13} aria-hidden="true" /> Unlink
              </button>
            </span>
          </div>
        ) : (
          <>
            <p className={styles.blockNote}>
              {sameNumber.length > 1
                ? "More than one candidate has this number. Choose the right one."
                : sameNumber.length === 1
                  ? "A candidate with this number, not linked yet."
                  : "This number is not on any candidate yet."}
            </p>
            {sameNumber.length > 0 && (
              <ul className={styles.candidateList}>
                {sameNumber.map((candidate) => (
                  <CandidateRow key={candidate.id} candidate={candidate} disabled={busy} onLink={onLink} />
                ))}
              </ul>
            )}
            {candidates.length > 0 && (
              <>
                <label className={styles.search}>
                  <Search size={14} aria-hidden="true" />
                  <input
                    type="search"
                    value={needle}
                    placeholder="Find a candidate by name, code or number"
                    aria-label="Find a candidate to link"
                    onChange={(event) => setNeedle(event.target.value)}
                  />
                </label>
                {needle.trim().length >= 2 && (
                  found.length ? (
                    <ul className={styles.candidateList}>
                      {found.map((candidate) => (
                        <CandidateRow key={candidate.id} candidate={candidate} disabled={busy} onLink={onLink} />
                      ))}
                    </ul>
                  ) : (
                    <p className={styles.blockNote}>No candidate matches that.</p>
                  )
                )}
              </>
            )}
          </>
        )}
      </section>

      <section className={styles.block}>
        <h3>Handled by</h3>
        <Select
          size="sm"
          ariaLabel="Who is handling this chat"
          value={chat.assigned_to ?? NOBODY}
          options={assignOptions}
          disabled={busy}
          onChange={(value) => onAssign(value === NOBODY ? null : value)}
        />
        <p className={styles.blockNote}>Everyone with access to this number can still read and reply.</p>
        <button
          type="button"
          className="ds-ghost-btn is-sm"
          disabled={busy}
          onClick={() => onStatus(chat.status === "closed" ? "open" : "closed")}
        >
          {chat.status === "closed" ? <ArchiveRestore size={13} aria-hidden="true" /> : <Archive size={13} aria-hidden="true" />}
          {chat.status === "closed" ? "Reopen chat" : "Close chat"}
        </button>
        {chat.status !== "closed" && (
          <p className={styles.blockNote}>A closed chat leaves the list and comes back by itself when they write again.</p>
        )}
      </section>

      <section className={styles.block}>
        <h3>Came in on</h3>
        <p className={styles.numberLine}>
          <Smartphone size={15} aria-hidden="true" />
          <span>
            <strong>{numberLabel || chat.number_label || formatWhatsAppNumber(number?.phone)}</strong>
            <span>{formatWhatsAppNumber(number?.phone)}</span>
          </span>
        </p>
        <p className={styles.blockNote}>{numberWords}.</p>
        {number && number.status !== "connected" && (
          <p className={styles.blockWarn}>
            {number.status === "removed" ? "Removed from the CRM" : "Disconnected from the CRM"}
            {number.disconnect_reason && number.status !== "removed" ? `: ${disconnectReasonText(number.disconnect_reason)}.` : "."}
          </p>
        )}
      </section>
    </aside>
  );
}
